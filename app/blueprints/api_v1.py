"""Public REST API, version 1 (Stage 20). Mounted at ``/api/v1``.

Authentication is a bearer API key (``Authorization: Bearer hrm_live_…``), never a session cookie, so CSRF does
not apply. Every request runs inside the key's organization (tenant isolation is enforced by the ORM exactly as
in the web app) and is limited to the key's scopes. Responses are JSON; errors use
``{"error": {"code", "message", "field"}}``. Lists use cursor pagination (``limit``, ``cursor`` →
``next_cursor``). POST requests accept an ``Idempotency-Key`` header: a retry with the same key and body returns
the first response instead of creating a duplicate.
"""
import base64
import binascii
import hashlib
import json
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Blueprint, g, jsonify, make_response, request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api import serializers as s
from app.extensions import csrf, db
from app.models import (ApiIdempotency, AttendanceRecord, Department, Employee, LeaveRequest, LeaveType, PayrollLine,
                        PayrollRun, Position, utcnow)
from app.models.employee import CURRENT_STATUSES, EMPLOYMENT_STATUSES, EMPLOYMENT_TYPES, GENDERS, MARITAL_STATUSES
from app.services import integrations
from app.tenancy import set_tenant

bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")
csrf.exempt(bp)

MAX_LIMIT = 100
MAX_BODY = 1024 * 1024
PUBLIC_ENDPOINTS = ("api_v1.openapi",)


class ApiError(Exception):
    def __init__(self, status, code, message, field=None):
        super().__init__(message)
        self.status, self.code, self.message, self.field = status, code, message, field


def error_response(status, code, message, field=None):
    body = {"error": {"code": code, "message": message}}
    if field:
        body["error"]["field"] = field
    return make_response(jsonify(body), status)


@bp.errorhandler(ApiError)
def _api_error(e):
    db.session.rollback()
    return error_response(e.status, e.code, e.message, e.field)


@bp.errorhandler(404)
def _not_found(e):
    return error_response(404, "not_found", "No such resource.")


@bp.errorhandler(405)
def _method(e):
    return error_response(405, "method_not_allowed", "This method is not allowed here.")


@bp.errorhandler(500)
def _server(e):  # pragma: no cover
    db.session.rollback()
    return error_response(500, "server_error", "Something went wrong on our side. Try again later.")


# ---------------------------------------------------------------- auth, rate limit, headers
@bp.before_request
def _authenticate():
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    auth = request.headers.get("Authorization", "")
    if request.endpoint == "api_v1.attendance_punches" and auth[:7].lower() == "bearer " \
            and not auth[7:].strip().startswith(("hrm_live_", "hrm_test_")):
        from app.blueprints.devices_api import api_punches as device_token_punches
        return device_token_punches()   # Stage 6 time-clock token (format documented on the Time clocks page)
    if (request.content_length or 0) > MAX_BODY:
        return error_response(413, "payload_too_large", "The request body is larger than 1 MB.")
    try:
        key, org, actor = integrations.authenticate(auth, request.remote_addr)
    except integrations.AuthFailure as e:
        db.session.rollback()
        resp = error_response(e.status, e.code, e.message)
        if e.status == 401:
            resp.headers["WWW-Authenticate"] = 'Bearer realm="HRMaster+ API"'
        return resp
    set_tenant(org.id)
    g.api_key, g.api_org, g.api_actor = key, org, actor
    allowed, limit, remaining, reset = integrations.hit(key, request.remote_addr)
    db.session.commit()
    g.api_rate = (limit, remaining, reset)
    if not allowed:
        resp = error_response(429, "rate_limited", f"Too many requests: {limit} per minute per key.")
        resp.headers["Retry-After"] = str(max(1, reset - int(datetime.now().timestamp())))
        return resp
    return None


@bp.after_request
def _headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["HRMaster-Api-Version"] = "v1"
    rate = g.get("api_rate")
    if rate:
        resp.headers["X-RateLimit-Limit"], resp.headers["X-RateLimit-Remaining"] = str(rate[0]), str(rate[1])
        resp.headers["X-RateLimit-Reset"] = str(rate[2])
    return resp


def scope(*needed):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            have = set(g.api_key.scopes or [])
            missing = [n for n in needed if n not in have]
            if missing:
                raise ApiError(403, "insufficient_scope", f"This key needs the “{missing[0]}” permission.")
            return fn(*a, **kw)
        return wrapper
    return deco


def has_scope(name):
    return name in (g.api_key.scopes or [])


def idempotent(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        idem = (request.headers.get("Idempotency-Key") or "").strip()
        if not idem:
            return fn(*a, **kw)
        if len(idem) > 100:
            raise ApiError(400, "invalid_idempotency_key", "Idempotency-Key is at most 100 characters.")
        digest = hashlib.sha256(f"{request.method} {request.path}\n".encode() + request.get_data()).hexdigest()
        prior = db.session.scalar(select(ApiIdempotency).where(ApiIdempotency.api_key_id == g.api_key.id,
                                                               ApiIdempotency.idem_key == idem))
        if prior is not None and prior.created_at and _aware(prior.created_at) > utcnow() - timedelta(hours=24):
            if prior.request_hash != digest:
                raise ApiError(422, "idempotency_mismatch",
                               "This Idempotency-Key was already used with a different request.")
            resp = make_response(jsonify(prior.response), prior.status_code)
            resp.headers["Idempotent-Replayed"] = "true"
            return resp
        if prior is not None:
            db.session.delete(prior)
            db.session.flush()
        resp = make_response(fn(*a, **kw))
        if resp.status_code < 500 and resp.is_json:
            db.session.add(ApiIdempotency(organization_id=g.api_org.id, api_key_id=g.api_key.id, idem_key=idem,
                                          request_hash=digest, status_code=resp.status_code,
                                          response=resp.get_json()))
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
        return resp
    return wrapper


def _aware(dt):
    from datetime import timezone
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- parsing helpers
def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_json", "Send a JSON object with “Content-Type: application/json”.")
    return data


def parse_date(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ApiError(422, "validation_error", f"“{field}” is required (YYYY-MM-DD).", field)
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ApiError(422, "validation_error", f"“{field}” must be a date like 2026-11-29.", field) from None


def parse_int(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ApiError(422, "validation_error", f"“{field}” is required.", field)
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(422, "validation_error", f"“{field}” must be a whole number.", field) from None


def choice(value, field, options):
    if value in (None, ""):
        return None
    keys = [k for k, _ in options]
    if value not in keys:
        raise ApiError(422, "validation_error", f"“{field}” must be one of: {', '.join(keys)}.", field)
    return value


def page_args():
    limit = request.args.get("limit", "50")
    try:
        limit = max(1, min(MAX_LIMIT, int(limit)))
    except ValueError:
        raise ApiError(400, "invalid_parameter", "“limit” must be a number from 1 to 100.", "limit") from None
    cursor = request.args.get("cursor")
    after = 0
    if cursor:
        try:
            after = int(base64.urlsafe_b64decode(cursor.encode() + b"==").decode())
        except (ValueError, binascii.Error, UnicodeDecodeError):
            raise ApiError(400, "invalid_cursor", "The cursor is not valid.", "cursor") from None
    return limit, after


def paginate(stmt, model, fmt):
    limit, after = page_args()
    rows = list(db.session.scalars(stmt.where(model.id > after).order_by(model.id).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = base64.urlsafe_b64encode(str(rows[-1].id).encode()).decode().rstrip("=") if more and rows else None
    return jsonify({"data": [fmt(r) for r in rows], "has_more": more, "next_cursor": nxt})


def get_or_404(model, obj_id):
    obj = db.session.get(model, obj_id)
    if obj is None:
        raise ApiError(404, "not_found", f"No {model.__name__.lower()} with id {obj_id}.")
    return obj


def service_error(e):
    return ApiError(422, "validation_error", str(e), getattr(e, "field", None))


# ---------------------------------------------------------------- root
@bp.get("/")
def root():
    org = g.api_org
    return jsonify({"data": {"api_version": "v1", "organization": {"id": org.id, "name": org.name,
                                                                    "country": org.country_code,
                                                                    "currency": org.currency,
                                                                    "timezone": org.timezone},
                             "key": integrations.describe(g.api_key)}})


@bp.get("/openapi.json")
def openapi():
    from app.api.spec import openapi_document
    resp = jsonify(openapi_document(request.url_root.rstrip("/")))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# ---------------------------------------------------------------- structure
@bp.get("/departments")
@scope("employees:read")
def departments():
    stmt = select(Department)
    if request.args.get("status") in ("active", "closed"):
        stmt = stmt.where(Department.status == request.args["status"])
    return paginate(stmt, Department, s.department)


@bp.get("/positions")
@scope("employees:read")
def positions():
    stmt = select(Position)
    dept = parse_int(request.args.get("department_id"), "department_id")
    if dept:
        stmt = stmt.where(Position.department_id == dept)
    return paginate(stmt, Position, s.position)


# ---------------------------------------------------------------- employees
@bp.get("/employees")
@scope("employees:read")
def employees():
    stmt = select(Employee)
    status = request.args.get("status", "current")
    if status == "current":
        stmt = stmt.where(Employee.employment_status.in_(CURRENT_STATUSES))
    elif status != "all":
        choice(status, "status", EMPLOYMENT_STATUSES)
        stmt = stmt.where(Employee.employment_status == status)
    dept = parse_int(request.args.get("department_id"), "department_id")
    if dept:
        stmt = stmt.where(Employee.department_id == dept)
    if request.args.get("employee_number"):
        stmt = stmt.where(Employee.employee_number == request.args["employee_number"].strip().upper())
    if request.args.get("updated_since"):
        try:
            since = datetime.fromisoformat(request.args["updated_since"].replace("Z", "+00:00"))
        except ValueError:
            raise ApiError(400, "invalid_parameter", "“updated_since” must be an ISO 8601 date-time.",
                           "updated_since") from None
        stmt = stmt.where(Employee.updated_at >= since)
    sensitive = has_scope("employees:sensitive")
    return paginate(stmt, Employee, lambda e: s.employee(e, sensitive=sensitive))


@bp.get("/employees/<int:emp_id>")
@scope("employees:read")
def employee(emp_id):
    emp = get_or_404(Employee, emp_id)
    return jsonify({"data": s.employee(emp, sensitive=has_scope("employees:sensitive"))})


WRITABLE = ("title", "first_name", "middle_name", "last_name", "gender", "date_of_birth", "marital_status",
            "nationality", "email", "phone", "alt_phone", "residential_address", "digital_address",
            "emergency_contact_name", "emergency_contact_relationship", "emergency_contact_phone",
            "department_id", "position_id", "supervisor_id", "employment_type", "hire_date", "probation_end_date",
            "biometric_id")
DATE_FIELDS = ("date_of_birth", "hire_date", "probation_end_date")
ID_FIELDS = ("department_id", "position_id", "supervisor_id")


def _employee_values(data, creating):
    unknown = sorted(set(data) - set(WRITABLE) - {"employee_number", "sensitive"})
    if unknown:
        raise ApiError(422, "unknown_field", f"Unknown or read-only field: “{unknown[0]}”.", unknown[0])
    values = {}
    for k in WRITABLE:
        if k not in data:
            continue
        v = data[k]
        if k in DATE_FIELDS:
            v = parse_date(v, k)
        elif k in ID_FIELDS:
            v = parse_int(v, k)
        elif v is not None and not isinstance(v, str):
            raise ApiError(422, "validation_error", f"“{k}” must be a string.", k)
        elif isinstance(v, str) and len(v) > 500:
            raise ApiError(422, "validation_error", f"“{k}” is too long.", k)
        values[k] = v
    choice(values.get("gender"), "gender", GENDERS)
    choice(values.get("marital_status"), "marital_status", MARITAL_STATUSES)
    if "employment_type" in values:
        values["employment_type"] = choice(values["employment_type"], "employment_type", EMPLOYMENT_TYPES) \
            or "permanent"
    if creating:
        for req in ("first_name", "last_name", "hire_date"):
            if not values.get(req):
                raise ApiError(422, "validation_error", f"“{req}” is required.", req)
        values.setdefault("employment_type", "permanent")
    else:
        for req in ("first_name", "last_name", "hire_date"):
            if req in values and not values[req]:
                raise ApiError(422, "validation_error", f"“{req}” cannot be empty.", req)
    sensitive = None
    if data.get("sensitive") is not None:
        if not has_scope("employees:sensitive"):
            raise ApiError(403, "insufficient_scope", "Writing sensitive fields needs “employees:sensitive”.")
        if not isinstance(data["sensitive"], dict):
            raise ApiError(422, "validation_error", "“sensitive” must be an object.", "sensitive")
        bad = sorted(set(data["sensitive"]) - set(s.SENSITIVE_FIELDS))
        if bad:
            raise ApiError(422, "unknown_field", f"Unknown sensitive field: “{bad[0]}”.", bad[0])
        sensitive = {k: (str(v) if v is not None else None) for k, v in data["sensitive"].items()}
    return values, sensitive


@bp.post("/employees")
@scope("employees:write")
@idempotent
def create_employee():
    from app.services.employees import EmployeeError, create_employee as create
    data = body()
    values, sensitive = _employee_values(data, creating=True)
    try:
        emp = create(g.api_actor, values, sensitive=sensitive, employee_number=data.get("employee_number"))
    except EmployeeError as e:
        raise service_error(e) from None
    emp = db.session.get(Employee, emp.id)
    return make_response(jsonify({"data": s.employee(emp, sensitive=has_scope("employees:sensitive"))}), 201)


@bp.patch("/employees/<int:emp_id>")
@scope("employees:write")
def update_employee(emp_id):
    from app.services.employees import EmployeeError, update_employee as update
    emp = get_or_404(Employee, emp_id)
    data = body()
    if "employee_number" in data:
        raise ApiError(422, "unknown_field", "“employee_number” cannot be changed.", "employee_number")
    values, sensitive = _employee_values(data, creating=False)
    try:
        changed = update(g.api_actor, emp, values, sensitive=sensitive)
    except EmployeeError as e:
        raise service_error(e) from None
    emp = db.session.get(Employee, emp_id)
    resp = jsonify({"data": s.employee(emp, sensitive=has_scope("employees:sensitive")), "changed": bool(changed)})
    return resp


# ---------------------------------------------------------------- leave
@bp.get("/leave/types")
@scope("leave:read")
def leave_types():
    stmt = select(LeaveType)
    if request.args.get("status", "active") != "all":
        stmt = stmt.where(LeaveType.status == "active")
    return paginate(stmt, LeaveType, s.leave_type)


@bp.get("/leave/requests")
@scope("leave:read")
def leave_requests():
    stmt = select(LeaveRequest)
    st = request.args.get("status")
    if st:
        if st not in ("pending", "approved", "rejected", "cancelled"):
            raise ApiError(400, "invalid_parameter", "“status” must be pending, approved, rejected or cancelled.",
                           "status")
        stmt = stmt.where(LeaveRequest.status == st)
    emp = parse_int(request.args.get("employee_id"), "employee_id")
    if emp:
        stmt = stmt.where(LeaveRequest.employee_id == emp)
    start, end = parse_date(request.args.get("from"), "from"), parse_date(request.args.get("to"), "to")
    if start:
        stmt = stmt.where(LeaveRequest.end_date >= start)
    if end:
        stmt = stmt.where(LeaveRequest.start_date <= end)
    return paginate(stmt, LeaveRequest, s.leave_request)


@bp.get("/leave/requests/<int:req_id>")
@scope("leave:read")
def leave_request(req_id):
    return jsonify({"data": s.leave_request(get_or_404(LeaveRequest, req_id))})


@bp.post("/leave/requests")
@scope("leave:write")
@idempotent
def submit_leave():
    from app.services import leave as leave_svc
    data = body()
    emp = get_or_404(Employee, parse_int(data.get("employee_id"), "employee_id", required=True))
    if emp.employment_status not in CURRENT_STATUSES:
        raise ApiError(422, "validation_error", "This employee is no longer employed.", "employee_id")
    lt = None
    if data.get("leave_type_id") is not None:
        lt = db.session.get(LeaveType, parse_int(data.get("leave_type_id"), "leave_type_id"))
    elif data.get("leave_type_code"):
        lt = db.session.scalar(select(LeaveType).where(LeaveType.code == str(data["leave_type_code"]).upper()))
    if lt is None or lt.status != "active":
        raise ApiError(422, "validation_error", "Give a valid “leave_type_id” or “leave_type_code”.", "leave_type_id")
    start = parse_date(data.get("start_date"), "start_date", required=True)
    end = parse_date(data.get("end_date"), "end_date", required=True)
    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ApiError(422, "validation_error", "“reason” must be a string.", "reason")
    try:
        req = leave_svc.submit(g.api_actor, emp, lt, start, end, g.api_org, reason=reason)
    except leave_svc.LeaveError as e:
        raise service_error(e) from None
    return make_response(jsonify({"data": s.leave_request(db.session.get(LeaveRequest, req.id))}), 201)


@bp.get("/leave/balances")
@scope("leave:read")
def leave_balances():
    from app.services import leave as leave_svc
    emp = get_or_404(Employee, parse_int(request.args.get("employee_id"), "employee_id", required=True))
    year = parse_int(request.args.get("year"), "year") or date.today().year
    rows = [{"leave_type": {"id": b.leave_type.id, "code": b.leave_type.code, "name": b.leave_type.name},
             "year": b.year, "entitled": str(b.entitled), "adjustments": str(b.adjustments), "taken": str(b.taken),
             "pending": str(b.pending), "available": str(b.available)} for b in leave_svc.balances(emp, year)]
    return jsonify({"data": rows, "employee_id": emp.id, "year": year})


# ---------------------------------------------------------------- attendance
@bp.get("/attendance/records")
@scope("attendance:read")
def attendance_records():
    start = parse_date(request.args.get("from"), "from", required=True)
    end = parse_date(request.args.get("to"), "to", required=True)
    if end < start or (end - start).days > 92:
        raise ApiError(400, "invalid_parameter", "“to” must be on or after “from”, at most 93 days later.", "to")
    stmt = select(AttendanceRecord).where(AttendanceRecord.work_date >= start, AttendanceRecord.work_date <= end)
    emp = parse_int(request.args.get("employee_id"), "employee_id")
    if emp:
        stmt = stmt.where(AttendanceRecord.employee_id == emp)
    return paginate(stmt, AttendanceRecord, s.attendance_record)


@bp.post("/attendance/punches")
@scope("attendance:write")
@idempotent
def attendance_punches():
    from app.services.attendance import ingest_punches, org_tz
    data = body()
    items = data.get("punches")
    if not isinstance(items, list) or not items:
        raise ApiError(422, "validation_error", "Send “punches”: a list of punch objects.", "punches")
    if len(items) > 500:
        raise ApiError(422, "validation_error", "Send at most 500 punches per request.", "punches")
    org, tz, now = g.api_org, org_tz(g.api_org), utcnow()
    extra, parsed = {}, []
    by_number = {}
    for i, p in enumerate(items):
        where = f"punches[{i}]"
        if not isinstance(p, dict):
            raise ApiError(422, "validation_error", f"{where} must be an object.", where)
        bio = p.get("biometric_id")
        if p.get("employee_id") is not None:
            emp = db.session.get(Employee, parse_int(p.get("employee_id"), f"{where}.employee_id"))
            if emp is None:
                raise ApiError(422, "validation_error", f"{where}: no employee with that id.", f"{where}.employee_id")
            bio = f"emp:{emp.id}"
            extra[bio] = emp
        elif p.get("employee_number"):
            num = str(p["employee_number"]).strip().upper()
            emp = by_number.get(num) or db.session.scalar(select(Employee).where(Employee.employee_number == num))
            if emp is None:
                raise ApiError(422, "validation_error", f"{where}: no employee with that number.",
                               f"{where}.employee_number")
            by_number[num] = emp
            bio = f"emp:{emp.id}"
            extra[bio] = emp
        if not bio or not isinstance(bio, (str, int)):
            raise ApiError(422, "validation_error", f"{where}: give employee_id, employee_number or biometric_id.",
                           where)
        try:
            ts = datetime.fromisoformat(str(p.get("timestamp", "")).replace("Z", "+00:00"))
        except ValueError:
            raise ApiError(422, "validation_error", f"{where}.timestamp must be ISO 8601, e.g. "
                           "2026-11-30T07:58:00+00:00.", f"{where}.timestamp") from None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=tz)
        if ts > now + timedelta(minutes=5) or ts < now - timedelta(days=60):
            raise ApiError(422, "validation_error", f"{where}.timestamp must be within the last 60 days.",
                           f"{where}.timestamp")
        direction = p.get("direction")
        if direction not in (None, "in", "out"):
            raise ApiError(422, "validation_error", f"{where}.direction must be “in”, “out” or null.",
                           f"{where}.direction")
        parsed.append((str(bio)[:40], ts, direction, json.dumps(p, default=str)[:255]))
    stats = ingest_punches(org, parsed, source="api", batch=f"api:{g.api_key.prefix}:{now:%Y%m%d%H%M}",
                           extra_ids=extra)
    db.session.commit()
    return make_response(jsonify({"data": stats}), 202 if stats.get("unmatched") else 201)


# ---------------------------------------------------------------- payroll
VISIBLE_RUNS = ("approved", "reversed")


def _run(run_id):
    run = get_or_404(PayrollRun, run_id)
    if run.status not in VISIBLE_RUNS:
        raise ApiError(404, "not_found", f"No approved payroll run with id {run_id}.")
    return run


@bp.get("/payroll/runs")
@scope("payroll:read")
def payroll_runs():
    stmt = select(PayrollRun).where(PayrollRun.status.in_(VISIBLE_RUNS))
    year = parse_int(request.args.get("year"), "year")
    if year:
        stmt = stmt.where(PayrollRun.year == year)
    return paginate(stmt, PayrollRun, s.payroll_run)


@bp.get("/payroll/runs/<int:run_id>")
@scope("payroll:read")
def payroll_run(run_id):
    return jsonify({"data": s.payroll_run(_run(run_id))})


@bp.get("/payroll/runs/<int:run_id>/payslips")
@scope("payroll:read")
def payroll_payslips(run_id):
    run = _run(run_id)
    sensitive = has_scope("employees:sensitive")
    stmt = select(PayrollLine).where(PayrollLine.run_id == run.id, PayrollLine.status != "error")
    return paginate(stmt, PayrollLine, lambda ln: s.payroll_line(ln, sensitive=sensitive))


@bp.get("/payroll/runs/<int:run_id>/journal")
@scope("payroll:read")
def payroll_journal(run_id):
    from app.services import accounting
    run = _run(run_id)
    if run.status != "approved":
        raise ApiError(409, "run_reversed", "This payroll run was reversed; there is no journal to post.")
    try:
        j = accounting.journal_json(run, accounting.settings_for(g.api_org))
    except accounting.AccountingError as e:
        raise ApiError(409, "journal_unavailable", str(e)) from None
    db.session.commit()
    return jsonify({"data": j})
