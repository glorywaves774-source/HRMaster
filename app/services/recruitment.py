"""Recruitment (Stage 10): vacancies, public applications, pipeline, interviews and scoring,
offers with an online acceptance link, and conversion of the hired candidate into an employee.

Data protection (Ghana Data Protection Act, 2012, Act 843): applicants consent when applying,
only what is needed is collected (no Ghana Card, date of birth or salary history at application
stage), and a candidate can be anonymised on request.
"""
import hashlib
import hmac
import re
import secrets
import unicodedata
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (Application, ApplicationEvent, Candidate, Employee, Interview, InterviewScore, Offer, User,
                        Vacancy, utcnow)
from app.models.employee import EMPLOYMENT_TYPES
from app.models.recruitment import ACTIVE_STAGES, RECOMMENDATIONS, REJECTION_REASONS, STAGE_LABELS
from app.services import audit
from app.services.notifications import notify
from app.storage import UploadError, delete_file, read_file, save_file, sniff_document

RECRUITMENT_PLANS = ("business", "enterprise")
CV_TYPES = ("pdf", "docx")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
PHONE_RE = re.compile(r"^[0-9+()\-\s]{7,20}$")
APPLY_LIMIT_PER_HOUR = 10


class RecruitmentError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def plan_allows(org):
    return org is not None and org.plan in RECRUITMENT_PLANS


def recruiters(org, exclude_user_id=None):
    users = db.session.scalars(select(User).where(User.organization_id == org.id, User.active.is_(True)))
    return [u for u in users if u.has_permission("recruitment.manage") and u.id != exclude_user_id]


def _event(app, kind, actor=None, note=None, from_stage=None, to_stage=None):
    db.session.add(ApplicationEvent(application_id=app.id, kind=kind, note=note, from_stage=from_stage,
                                    to_stage=to_stage, actor_id=getattr(actor, "id", None),
                                    organization_id=app.organization_id))


def money(value, field="basic_salary", allow_none=False):
    if value in (None, "") and allow_none:
        return None
    try:
        v = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, AttributeError):
        raise RecruitmentError("Enter a valid amount.", field)
    if not v.is_finite() or v <= 0:
        raise RecruitmentError("Enter an amount greater than zero.", field)
    return v.quantize(Decimal("0.01"))


# ================================================================ vacancies
def slugify(text):
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return (s or "job")[:80]


def _unique_slug(title, exclude_id=None):
    base = slugify(title)
    slug, n = base, 2
    while db.session.scalar(select(Vacancy.id).where(Vacancy.slug == slug, Vacancy.id != (exclude_id or 0))):
        slug, n = f"{base}-{n}", n + 1
    return slug


def _next_reference(prefix, model, year):
    p = f"{prefix}/{year}/"
    count = db.session.scalar(select(func.count(model.id)).where(model.reference.like(p + "%")))
    return f"{p}{count + 1:04d}"


def save_vacancy(actor, v, *, new):
    if v.salary_min is not None and v.salary_max is not None and v.salary_min > v.salary_max:
        raise RecruitmentError("The minimum salary is higher than the maximum.", "salary_min")
    if v.employment_type not in dict(EMPLOYMENT_TYPES):
        raise RecruitmentError("Choose an employment type.", "employment_type")
    if v.position is not None and v.department_id is None:
        v.department_id = v.position.department_id
    if new:
        v.created_by_id = actor.id
        v.status = "draft"
        v.reference = _next_reference("VAC", Vacancy, date.today().year)
        v.slug = _unique_slug(v.title)
        db.session.add(v)
    db.session.flush()
    audit.record("recruitment.vacancy_saved", target=v, target_label=f"{v.reference} {v.title}",
                 details={"new": new})
    db.session.commit()
    return v


def establishment_note(v):
    """Warn (don't block) when a vacancy would take a position above its approved establishment."""
    if v.position is None or v.position.establishment is None:
        return None
    from app.services.structure import holders_by_position
    held = holders_by_position().get(v.position_id, 0)
    free = v.position.establishment - held
    if free <= 0:
        return (f"{v.position.title} is at its approved establishment ({held} of {v.position.establishment} "
                f"posts filled). Hiring will put it over establishment.")
    if v.openings > free:
        return f"Only {free} of the {v.openings} openings fit within the approved establishment."
    return None


def set_status(actor, v, status):
    allowed = {"open": ("draft", "closed"), "closed": ("open",), "cancelled": ("draft", "open", "closed")}
    if status not in allowed or v.status not in allowed[status]:
        raise RecruitmentError("That change isn't possible for this vacancy.")
    if status == "open":
        if v.closing_date and v.closing_date < date.today():
            raise RecruitmentError("The closing date is in the past. Change it first.", "closing_date")
        v.published_at = v.published_at or utcnow()
    v.status = status
    audit.record(f"recruitment.vacancy_{status}", target=v, target_label=f"{v.reference} {v.title}")
    db.session.commit()


def stage_counts(vacancy_ids=None):
    stmt = select(Application.vacancy_id, Application.stage, func.count(Application.id)).group_by(
        Application.vacancy_id, Application.stage)
    if vacancy_ids is not None:
        stmt = stmt.where(Application.vacancy_id.in_(vacancy_ids or [0]))
    out = {}
    for vid, stage, n in db.session.execute(stmt):
        out.setdefault(vid, {})[stage] = n
    return out


def public_vacancies(today=None):
    today = today or date.today()
    return list(db.session.scalars(select(Vacancy).where(
        Vacancy.status == "open", Vacancy.is_public.is_(True),
        or_(Vacancy.closing_date.is_(None), Vacancy.closing_date >= today))
        .order_by(Vacancy.published_at.desc())))


# ================================================================ applications
def _clean_person(data):
    first = (data.get("first_name") or "").strip()
    last = (data.get("last_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    phone = (data.get("phone") or "").strip() or None
    if not first:
        raise RecruitmentError("Enter your first name.", "first_name")
    if not last:
        raise RecruitmentError("Enter your last name.", "last_name")
    if not EMAIL_RE.match(email) or len(email) > 255:
        raise RecruitmentError("Enter a valid email address.", "email")
    if phone and not PHONE_RE.match(phone):
        raise RecruitmentError("Enter a valid phone number.", "phone")
    return first[:80], last[:80], email, phone, (data.get("location") or "").strip()[:160] or None


def _save_cv(org_id, upload, actor=None):
    if upload is None or not getattr(upload, "filename", ""):
        return None
    data = upload.read()
    try:
        ctype, ext = sniff_document(data, upload.filename, current_app.config["DOCUMENT_MAX_BYTES"])
    except UploadError as e:
        raise RecruitmentError(str(e), "cv")
    if ext not in CV_TYPES:
        raise RecruitmentError("Upload your CV as a PDF or Word (.docx) file.", "cv")
    return save_file(organization_id=org_id, category="cv", filename=upload.filename, content_type=ctype,
                     data=data, uploaded_by_id=getattr(actor, "id", None))


def _candidate_for(org_id, first, last, email, phone, location):
    cand = db.session.scalar(select(Candidate).where(Candidate.email == email))
    if cand is None:
        cand = Candidate(organization_id=org_id, first_name=first, last_name=last, email=email, phone=phone,
                         location=location)
        db.session.add(cand)
        db.session.flush()
    else:
        cand.first_name, cand.last_name = first, last
        cand.phone = phone or cand.phone
        cand.location = location or cand.location
    return cand


def ip_hash(ip):
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, (ip or "").encode(), hashlib.sha256).hexdigest()


def apply_public(org, vacancy, data, cv_upload, ip):
    """Application from the public careers page (no logged-in user)."""
    if not vacancy.accepting_applications(date.today()) or not vacancy.is_public:
        raise RecruitmentError("This vacancy is no longer accepting applications.")
    if (data.get("website") or "").strip():  # honeypot: humans never see this field
        raise RecruitmentError("Your application could not be submitted.")
    if not data.get("consent"):
        raise RecruitmentError("Please confirm you agree to how your information is used.", "consent")
    h = ip_hash(ip)
    recent = db.session.scalar(select(func.count(Application.id)).where(
        Application.ip_hash == h, Application.created_at >= utcnow() - timedelta(hours=1)))
    if recent >= APPLY_LIMIT_PER_HOUR:
        raise RecruitmentError("Too many applications from your network. Please try again in an hour.")
    first, last, email, phone, location = _clean_person(data)
    if cv_upload is None or not getattr(cv_upload, "filename", ""):
        raise RecruitmentError("Attach your CV.", "cv")
    existing = db.session.scalar(select(Application).join(Candidate).where(
        Application.vacancy_id == vacancy.id, Candidate.email == email))
    if existing is not None:
        raise RecruitmentError("You have already applied for this vacancy. We'll be in touch.", "email")
    cv = _save_cv(org.id, cv_upload)
    cand = _candidate_for(org.id, first, last, email, phone, location)
    cand.cv_file_id, cand.consent_at = cv.id, utcnow()
    app = Application(organization_id=org.id, vacancy_id=vacancy.id, candidate_id=cand.id, stage="applied",
                      source=data.get("source") if data.get("source") in dict(_SOURCES_PUBLIC) else "careers_page",
                      cover_letter=(data.get("cover_letter") or "").strip()[:8000] or None, cv_file_id=cv.id,
                      expected_salary=(data.get("expected_salary") or "").strip()[:60] or None,
                      notice_period=(data.get("notice_period") or "").strip()[:60] or None, ip_hash=h)
    db.session.add(app)
    db.session.flush()
    _event(app, "applied", note="Applied through the careers page.", to_stage="applied")
    audit.record("recruitment.application_received", target=app, target_label=f"{cand.full_name} → {vacancy.title}",
                 organization_id=org.id, details={"vacancy": vacancy.reference, "source": app.source})
    _notify_new(org, app)
    db.session.commit()
    return app


_SOURCES_PUBLIC = [("careers_page", ""), ("referral", ""), ("linkedin", ""), ("job_board", ""), ("other", "")]


def _notify_new(org, app, exclude_user_id=None):
    targets = {u.id: u for u in recruiters(org, exclude_user_id)}
    hm = app.vacancy.hiring_manager
    if hm and hm.active and hm.id != exclude_user_id:
        targets[hm.id] = hm
    for u in targets.values():
        notify(u, f"New applicant for {app.vacancy.title}", app.candidate.full_name,
               link=f"/app/recruitment/applications/{app.id}", icon="user-plus")


def add_application(actor, org, vacancy, data, cv_upload, source):
    """HR records an applicant (walk-in, referral, agency…)."""
    if vacancy.status not in ("open", "draft", "closed"):
        raise RecruitmentError("This vacancy is no longer active.")
    first, last, email, phone, location = _clean_person(data)
    if db.session.scalar(select(Application.id).join(Candidate).where(
            Application.vacancy_id == vacancy.id, Candidate.email == email)):
        raise RecruitmentError("This person has already applied for this vacancy.", "email")
    cv = _save_cv(org.id, cv_upload, actor)
    cand = _candidate_for(org.id, first, last, email, phone, location)
    if cv:
        cand.cv_file_id = cv.id
    app = Application(organization_id=org.id, vacancy_id=vacancy.id, candidate_id=cand.id, stage="applied",
                      source=source if source in dict(SOURCES_ALL) else "other", cv_file_id=cv.id if cv else None,
                      cover_letter=(data.get("cover_letter") or "").strip()[:8000] or None, created_by_id=actor.id)
    db.session.add(app)
    db.session.flush()
    _event(app, "applied", actor, note=f"Added by {actor.full_name}.", to_stage="applied")
    audit.record("recruitment.application_added", target=app, target_label=f"{cand.full_name} → {vacancy.title}",
                 details={"vacancy": vacancy.reference, "source": app.source})
    _notify_new(org, app, exclude_user_id=actor.id)
    db.session.commit()
    return app


from app.models.recruitment import SOURCES as SOURCES_ALL  # noqa: E402


def can_view_application(user, app):
    if user.has_permission("recruitment.manage"):
        return True
    if app.vacancy.hiring_manager_id == user.id:
        return True
    return any(user.id in {p.id for p in i.panel} for i in app.interviews)


def can_manage_application(user, app):
    return user.has_permission("recruitment.manage") or app.vacancy.hiring_manager_id == user.id


MANUAL_TARGETS = ("applied", "screening", "interview", "offer", "rejected", "withdrawn")


def move_stage(actor, app, to_stage, note=None, reason=None):
    if not can_manage_application(actor, app):
        raise RecruitmentError("You can't change this application.")
    if to_stage not in MANUAL_TARGETS:
        raise RecruitmentError("Choose a stage.")
    if app.stage == "hired":
        raise RecruitmentError("This candidate has already been hired.")
    if to_stage == app.stage:
        raise RecruitmentError("The application is already at that stage.")
    if to_stage == "rejected" and reason not in dict(REJECTION_REASONS):
        raise RecruitmentError("Choose a reason.", "reason")
    if app.offer is not None and app.offer.status in ("issued", "accepted") and to_stage != "offer":
        raise RecruitmentError("Withdraw the offer first.")
    old = app.stage
    app.stage, app.stage_changed_at = to_stage, utcnow()
    app.rejection_reason = reason if to_stage == "rejected" else None
    label = dict(REJECTION_REASONS).get(reason) if to_stage == "rejected" else None
    _event(app, "stage", actor, note=" — ".join(x for x in (label, (note or "").strip()) if x) or None,
           from_stage=old, to_stage=to_stage)
    audit.record("recruitment.stage_changed", target=app, target_label=app.candidate.full_name,
                 details={"from": old, "to": to_stage, "vacancy": app.vacancy.reference})
    db.session.commit()


def add_note(actor, app, note):
    note = (note or "").strip()
    if not note:
        raise RecruitmentError("Write a note.", "note")
    if not can_view_application(actor, app):
        raise RecruitmentError("You can't add notes here.")
    _event(app, "note", actor, note=note[:4000])
    db.session.commit()


# ================================================================ interviews
def schedule_interview(actor, org, app, *, title, local_dt, duration, mode, location, panel_ids):
    if not can_manage_application(actor, app):
        raise RecruitmentError("You can't schedule interviews for this application.")
    if not app.is_active:
        raise RecruitmentError("This application is closed.")
    panel = [u for u in db.session.scalars(select(User).where(User.id.in_(panel_ids or [0]), User.active.is_(True)))]
    if not panel:
        raise RecruitmentError("Choose at least one interviewer.", "panel")
    tz = ZoneInfo(org.timezone or "Africa/Accra")
    when = local_dt.replace(tzinfo=tz)
    if duration is None or not 5 <= duration <= 600:
        raise RecruitmentError("Enter a duration between 5 and 600 minutes.", "duration_minutes")
    if when < datetime.now(tz) - timedelta(days=1):
        raise RecruitmentError("Choose a date and time in the future.", "scheduled_at")
    iv = Interview(application_id=app.id, title=(title or "Interview").strip()[:120], scheduled_at=when,
                   duration_minutes=duration, mode=mode, location=(location or "").strip()[:300] or None,
                   created_by_id=actor.id, organization_id=app.organization_id)
    iv.panel = panel
    db.session.add(iv)
    if app.stage in ("applied", "screening"):
        old = app.stage
        app.stage, app.stage_changed_at = "interview", utcnow()
        _event(app, "stage", actor, from_stage=old, to_stage="interview")
    db.session.flush()
    _event(app, "interview", actor, note=f"{iv.title} scheduled for {when:%a %d %b %Y, %H:%M} "
                                         f"({iv.mode_label}) with {', '.join(u.full_name for u in panel)}.")
    audit.record("recruitment.interview_scheduled", target=app, target_label=app.candidate.full_name,
                 details={"interview_id": iv.id, "panel": [u.id for u in panel]})
    for u in panel:
        if u.id != actor.id:
            notify(u, f"Interview: {app.candidate.full_name} ({app.vacancy.title})",
                   f"{when:%a %d %b, %H:%M} · {iv.mode_label}", link=f"/app/recruitment/interviews/{iv.id}",
                   icon="calendar-check")
    db.session.commit()
    return iv


def cancel_interview(actor, iv):
    if not can_manage_application(actor, iv.application):
        raise RecruitmentError("You can't change this interview.")
    if iv.status != "scheduled":
        raise RecruitmentError("Only scheduled interviews can be cancelled.")
    iv.status = "cancelled"
    _event(iv.application, "interview", actor, note=f"{iv.title} on {iv.scheduled_at:%d %b %Y} cancelled.")
    db.session.commit()


def is_panelist(user, iv):
    return any(p.id == user.id for p in iv.panel)


def my_score(user, iv):
    return next((s for s in iv.scores if s.user_id == user.id), None)


def submit_score(user, iv, ratings, recommendation, comments):
    if not is_panelist(user, iv):
        raise RecruitmentError("Only interviewers on the panel can score this interview.")
    if iv.status == "cancelled":
        raise RecruitmentError("This interview was cancelled.")
    criteria = iv.application.vacancy.criteria or []
    clean = {}
    for c in criteria:
        try:
            v = int(ratings.get(c, 0))
        except (TypeError, ValueError):
            v = 0
        if not 1 <= v <= 5:
            raise RecruitmentError(f"Rate “{c}” from 1 to 5.", "ratings")
        clean[c] = v
    if recommendation not in dict(RECOMMENDATIONS):
        raise RecruitmentError("Choose a recommendation.", "recommendation")
    overall = (Decimal(sum(clean.values())) / len(clean)).quantize(Decimal("0.01")) if clean else Decimal("3")
    s = my_score(user, iv)
    new = s is None
    if new:
        s = InterviewScore(interview_id=iv.id, user_id=user.id, organization_id=iv.organization_id)
        db.session.add(s)
    s.ratings, s.overall, s.recommendation = clean, overall, recommendation
    s.comments = (comments or "").strip()[:4000] or None
    db.session.flush()
    scored = set(db.session.scalars(select(InterviewScore.user_id).where(InterviewScore.interview_id == iv.id)))
    if {p.id for p in iv.panel} <= scored:
        iv.status = "completed"  # everyone on the panel has scored
    if new:
        _event(iv.application, "score", user, note=f"{user.full_name} scored {iv.title}: {overall} / 5 · "
                                                   f"{dict(RECOMMENDATIONS)[recommendation]}.")
    audit.record("recruitment.interview_scored", target=iv.application, target_label=iv.application.candidate.full_name,
                 details={"interview_id": iv.id, "overall": str(overall), "updated": not new})
    creator = db.session.get(User, iv.created_by_id) if iv.created_by_id else None
    if new and creator and creator.id != user.id and creator.active:
        notify(creator, f"{user.full_name} scored {iv.application.candidate.full_name}", f"{overall} / 5",
               link=f"/app/recruitment/applications/{iv.application_id}", icon="star")
    db.session.commit()
    return s


def score_summary(app):
    scores = [s for i in app.interviews if i.status != "cancelled" for s in i.scores]
    if not scores:
        return None
    recs = {k: 0 for k in dict(RECOMMENDATIONS)}
    for s in scores:
        recs[s.recommendation] += 1
    avg = (sum((s.overall for s in scores), Decimal(0)) / len(scores)).quantize(Decimal("0.1"))
    by_criterion = {}
    for s in scores:
        for c, v in (s.ratings or {}).items():
            by_criterion.setdefault(c, []).append(v)
    return {"count": len(scores), "average": avg, "recommendations": recs,
            "criteria": {c: round(sum(v) / len(v), 1) for c, v in by_criterion.items()}}


def my_interviews(user, upcoming_only=True):
    """Interviews where the user is on the panel. ``upcoming_only``: not cancelled and still ahead."""
    stmt = select(Interview).join(Interview.panel).where(User.id == user.id)
    items = list(db.session.scalars(stmt.order_by(Interview.scheduled_at)))
    if upcoming_only:
        now = utcnow()
        items = [i for i in items if i.status != "cancelled" and aware(i.scheduled_at) > now]
    return items


def aware(dt):
    """SQLite returns timezone-aware columns as naive UTC; PostgreSQL returns aware values."""
    from datetime import timezone
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def awaiting_my_score(user):
    now = utcnow()
    return [iv for iv in my_interviews(user, upcoming_only=False)
            if iv.status != "cancelled" and aware(iv.scheduled_at) <= now and my_score(user, iv) is None]


# ================================================================ offers
def save_offer(actor, org, app, values):
    if not can_manage_application(actor, app):
        raise RecruitmentError("You can't make offers for this application.")
    if not app.is_active:
        raise RecruitmentError("This application is closed.")
    offer = app.offer
    if offer is not None and offer.status in ("withdrawn", "expired"):
        # Start a fresh draft; the old offer's history stays in the timeline and audit log.
        offer.reference = offer.letter = offer.token_hash = offer.issued_at = offer.issued_by_id = None
        offer.responded_at = offer.response_note = offer.response_channel = None
        offer.status = "draft"
    elif offer is not None and offer.status != "draft":
        raise RecruitmentError("This offer has been issued; withdraw it to make a new one.")
    start, expires = values["start_date"], values["expires_on"]
    if expires < date.today():
        raise RecruitmentError("The offer would already have expired.", "expires_on")
    if start < date.today():
        raise RecruitmentError("The start date is in the past.", "start_date")
    salary = money(values["basic_salary"])
    if offer is None:
        offer = Offer(application_id=app.id, organization_id=app.organization_id)
        db.session.add(offer)
    offer.position_id = values.get("position_id") or app.vacancy.position_id
    offer.department_id = values.get("department_id") or app.vacancy.department_id
    offer.employment_type = values.get("employment_type") or app.vacancy.employment_type
    offer.start_date, offer.expires_on = start, expires
    offer.basic_salary, offer.currency = str(salary), org.currency
    offer.probation_months = values.get("probation_months") or 0
    offer.extra_terms = (values.get("extra_terms") or "").strip()[:3000] or None
    offer.signatory_name = (values.get("signatory_name") or "").strip()[:120] or actor.full_name
    offer.signatory_title = (values.get("signatory_title") or "").strip()[:120] or "Human Resource Manager"
    offer.status = "draft"
    db.session.flush()
    audit.record("recruitment.offer_saved", target=app, target_label=app.candidate.full_name)
    db.session.commit()
    return offer


def offer_letter_data(offer, org, reference="DRAFT", issued=None):
    app = offer.application
    from app.models.employee import LABELS
    return {
        "reference": reference, "issued": (issued or date.today()).isoformat(),
        "org_name": org.name, "org_address": org.address, "org_phone": org.phone, "org_email": org.email,
        "candidate_name": app.candidate.full_name, "candidate_first_name": app.candidate.first_name,
        "candidate_location": app.candidate.location,
        "position": offer.position.title if offer.position else app.vacancy.title,
        "department": offer.department.name if offer.department else None,
        "employment_type": LABELS["employment_type"].get(offer.employment_type, offer.employment_type),
        "start_date": offer.start_date.isoformat(), "expires_on": offer.expires_on.isoformat(),
        "salary": offer.basic_salary, "currency": offer.currency, "probation_months": offer.probation_months,
        "extra_terms": offer.extra_terms, "signatory_name": offer.signatory_name,
        "signatory_title": offer.signatory_title, "location": app.vacancy.location,
    }


def _next_offer_reference(org_id, year):
    """Offer references are never reused, even when a withdrawn offer is re-issued: count every
    issuance ever recorded (audit log) as well as references currently held."""
    from app.models import AuditLog
    issued = db.session.scalar(select(func.count(AuditLog.id)).where(
        AuditLog.organization_id == org_id, AuditLog.action == "recruitment.offer_issued",
        AuditLog.details["reference"].as_string().like(f"OFF/{year}/%")))
    held = db.session.scalar(select(func.count(Offer.id)).where(Offer.reference.like(f"OFF/{year}/%")))
    return f"OFF/{year}/{max(issued, held) + 1:04d}"


def _token():
    t = secrets.token_urlsafe(32)
    return t, hashlib.sha256(t.encode()).hexdigest()


def issue_offer(actor, org, offer):
    if not can_manage_application(actor, offer.application):
        raise RecruitmentError("You can't issue this offer.")
    if offer.status != "draft":
        raise RecruitmentError("Only draft offers can be issued.")
    token, digest = _token()
    for _ in range(3):
        ref = _next_offer_reference(offer.organization_id, date.today().year)
        offer.reference = ref
        offer.letter = offer_letter_data(offer, org, ref, date.today())
        offer.status, offer.token_hash = "issued", digest
        offer.issued_by_id, offer.issued_at = actor.id, utcnow()
        try:
            db.session.flush()
            break
        except IntegrityError:
            db.session.rollback()
            offer = db.session.get(Offer, offer.id)
    else:
        raise RecruitmentError("Could not allocate a reference number. Try again.")
    app = offer.application
    if app.stage != "offer":
        old = app.stage
        app.stage, app.stage_changed_at = "offer", utcnow()
        _event(app, "stage", actor, from_stage=old, to_stage="offer")
    _event(app, "offer", actor, note=f"Offer {ref} issued; respond by {offer.expires_on:%d %b %Y}.")
    audit.record("recruitment.offer_issued", target=app, target_label=app.candidate.full_name,
                 details={"reference": ref})
    db.session.commit()
    return token


def new_offer_link(actor, offer):
    if offer.status != "issued":
        raise RecruitmentError("The offer is not awaiting a response.")
    token, digest = _token()
    offer.token_hash = digest
    _event(offer.application, "offer", actor, note="New response link created; the previous link no longer works.")
    audit.record("recruitment.offer_link_regenerated", target=offer.application,
                 target_label=offer.application.candidate.full_name)
    db.session.commit()
    return token


def offer_by_token(token):
    if not token or len(token) > 100:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    return db.session.scalar(select(Offer).where(Offer.token_hash == digest))


def expire_if_due(offer, today=None):
    if offer.status == "issued" and offer.expires_on < (today or date.today()):
        offer.status = "expired"
        _event(offer.application, "offer", note=f"Offer {offer.reference} expired without a response.")
        db.session.commit()


def respond_offer(offer, org, accept, note=None, *, actor=None, channel="link"):
    expire_if_due(offer)
    if offer.status != "issued":
        raise RecruitmentError("This offer is no longer open for a response.")
    offer.status = "accepted" if accept else "declined"
    offer.responded_at, offer.response_channel = utcnow(), channel
    offer.response_note = (note or "").strip()[:500] or None
    if channel == "link":
        offer.token_hash = None  # one response only
    app = offer.application
    who = app.candidate.full_name if channel == "link" else f"{actor.full_name} (recorded)"
    _event(app, "offer", actor, note=f"Offer {offer.reference} {offer.status} by {who}."
                                     + (f" “{offer.response_note}”" if offer.response_note else ""))
    if not accept:
        old = app.stage
        app.stage, app.stage_changed_at = "withdrawn", utcnow()
        _event(app, "stage", actor, from_stage=old, to_stage="withdrawn", note="Candidate declined the offer.")
    audit.record(f"recruitment.offer_{offer.status}", target=app, target_label=app.candidate.full_name,
                 organization_id=org.id, actor=actor, details={"reference": offer.reference, "channel": channel})
    targets = {u.id: u for u in recruiters(org)}
    if app.vacancy.hiring_manager and app.vacancy.hiring_manager.active:
        targets[app.vacancy.hiring_manager_id] = app.vacancy.hiring_manager
    for u in targets.values():
        if actor is None or u.id != actor.id:
            notify(u, f"{app.candidate.full_name} {offer.status} the offer", f"{app.vacancy.title} · {offer.reference}",
                   link=f"/app/recruitment/applications/{app.id}", icon="check" if accept else "x")
    db.session.commit()


def withdraw_offer(actor, offer, reason):
    if not can_manage_application(actor, offer.application):
        raise RecruitmentError("You can't withdraw this offer.")
    if offer.status not in ("draft", "issued", "accepted") or offer.employee_id:
        raise RecruitmentError("This offer can't be withdrawn.")
    if not (reason or "").strip():
        raise RecruitmentError("Give a reason.", "reason")
    was = offer.status
    offer.status, offer.token_hash = "withdrawn", None
    _event(offer.application, "offer", actor, note=f"Offer {offer.reference or '(draft)'} withdrawn: {reason.strip()}")
    audit.record("recruitment.offer_withdrawn", target=offer.application,
                 target_label=offer.application.candidate.full_name, details={"was": was})
    db.session.commit()


def convert_to_employee(actor, org, offer):
    """Create the employee record from an accepted offer — no re-keying."""
    from app.services import employees as emp_svc
    if not actor.has_permission("employees.manage"):
        raise RecruitmentError("You need permission to register employees.")
    if offer.status != "accepted" or offer.employee_id:
        raise RecruitmentError("Only an accepted offer that hasn't been converted can become an employee.")
    app, cand = offer.application, offer.application.candidate
    if cand.anonymized_at:
        raise RecruitmentError("This candidate's data was removed.")
    probation_end = None
    if offer.probation_months:
        m = offer.start_date.month - 1 + offer.probation_months
        y, m = offer.start_date.year + m // 12, m % 12 + 1
        import calendar
        probation_end = date(y, m, min(offer.start_date.day, calendar.monthrange(y, m)[1])) - timedelta(days=1)
    values = {"first_name": cand.first_name, "last_name": cand.last_name, "email": cand.email,
              "phone": cand.phone, "department_id": offer.department_id, "position_id": offer.position_id,
              "employment_type": offer.employment_type, "hire_date": offer.start_date,
              "probation_end_date": probation_end, "supervisor_id": None}
    emp = emp_svc.create_employee(actor, values, sensitive={"basic_salary": offer.basic_salary,
                                                            "salary_currency": offer.currency})
    cv = app.cv_file or cand.cv_file
    if cv is not None:
        from app.models import EmployeeDocument
        copy = save_file(organization_id=emp.organization_id, category="employee_document", filename=cv.filename,
                         content_type=cv.content_type, data=read_file(cv), uploaded_by_id=actor.id)
        db.session.add(EmployeeDocument(employee_id=emp.id, category="cv", title=f"CV ({app.vacancy.title} application)",
                                        file_id=copy.id, uploaded_by_id=actor.id, shared_with_employee=True))
    offer.employee_id, cand.employee_id = emp.id, emp.id
    old = app.stage
    app.stage, app.stage_changed_at = "hired", utcnow()
    _event(app, "stage", actor, from_stage=old, to_stage="hired",
           note=f"Employee record {emp.employee_number} created.")
    v = app.vacancy
    hired = db.session.scalar(select(func.count(Application.id)).where(Application.vacancy_id == v.id,
                                                                     Application.stage == "hired"))
    if hired >= v.openings and v.status in ("open", "closed"):
        v.status = "filled"
    audit.record("recruitment.candidate_hired", target=emp, target_label=f"{emp.full_name} ({emp.employee_number})",
                 details={"vacancy": v.reference, "offer": offer.reference})
    db.session.commit()
    return emp


# ================================================================ candidates & data protection
def anonymize_candidate(actor, cand):
    if cand.employee_id or any(a.stage == "hired" for a in cand.applications):
        raise RecruitmentError("Hired candidates are kept as employee records and can't be anonymised here.")
    files = {cand.cv_file} | {a.cv_file for a in cand.applications}
    for a in cand.applications:
        a.cover_letter = a.expected_salary = a.notice_period = None
        a.cv_file_id = a.ip_hash = None
        for e in a.events:
            e.note = None
        for i in a.interviews:
            for s in i.scores:
                s.comments = None
        if a.offer is not None:
            a.offer.letter, a.offer.token_hash, a.offer.response_note = None, None, None
    cand.first_name, cand.last_name = "Removed", "candidate"
    cand.email = f"removed-{cand.id}@candidates.invalid"
    cand.phone = cand.location = cand.cv_file_id = None
    cand.anonymized_at = utcnow()
    db.session.flush()
    for f in files:
        if f is not None:
            delete_file(f)
    audit.record("recruitment.candidate_anonymized", target=cand, target_label=f"Candidate #{cand.id}")
    db.session.commit()


def search_candidates(q=None, limit=200):
    stmt = select(Candidate).where(Candidate.anonymized_at.is_(None))
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(Candidate.first_name + " " + Candidate.last_name).like(like),
                              func.lower(Candidate.email).like(like), func.lower(Candidate.location).like(like)))
    return list(db.session.scalars(stmt.order_by(Candidate.updated_at.desc()).limit(limit)))
