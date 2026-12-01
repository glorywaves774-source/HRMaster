"""The API catalogue: one list that drives both ``/api/v1/openapi.json`` and the developer page."""
from app.services.integrations import SCOPES
from app.services.webhooks import EVENTS

LIST_PARAMS = [
    {"name": "limit", "in": "query", "type": "integer", "description": "1–100, default 50"},
    {"name": "cursor", "in": "query", "type": "string", "description": "next_cursor from the previous page"},
]

EMPLOYEE_EXAMPLE = {
    "id": 42, "employee_number": "EMP-0042", "title": "Ms", "first_name": "Akosua", "middle_name": None,
    "last_name": "Boateng", "gender": "female", "email": "akosua@kente.com.gh", "phone": "+233 24 555 0101",
    "employment_type": "permanent", "employment_status": "active", "hire_date": "2024-03-01",
    "probation_end_date": None, "exit_date": None, "biometric_id": "1042",
    "department": {"id": 3, "name": "Finance", "code": "FIN"}, "position": {"id": 7, "title": "Accountant"},
    "supervisor": {"id": 12, "employee_number": "EMP-0012", "name": "Kwame Mensah"}, "has_user_account": True,
    "date_of_birth": "1993-07-21", "sensitive": None,
    "created_at": "2024-03-01T09:12:00Z", "updated_at": "2026-11-02T14:40:51Z",
}

ENDPOINTS = [
    {"group": "Basics", "method": "GET", "path": "/", "scope": None, "summary": "Who am I",
     "description": "The organization and the key's name, prefix, permissions and expiry. Use it to test a key.",
     "example": {"data": {"api_version": "v1", "organization": {"id": 5, "name": "Kente Logistics Ltd",
                                                                "country": "GH", "currency": "GHS",
                                                                "timezone": "Africa/Accra"},
                          "key": {"name": "Sage sync", "prefix": "hrm_live_Ab3dE5fG",
                                  "scopes": ["employees:read"], "expires_at": None}}}},
    {"group": "Structure", "method": "GET", "path": "/departments", "scope": "employees:read",
     "summary": "List departments", "params": LIST_PARAMS + [
         {"name": "status", "in": "query", "type": "string", "description": "active or closed"}],
     "example": {"data": [{"id": 3, "name": "Finance", "code": "FIN", "parent_id": None, "status": "active",
                           "head_employee_id": 12}], "has_more": False, "next_cursor": None}},
    {"group": "Structure", "method": "GET", "path": "/positions", "scope": "employees:read",
     "summary": "List positions", "params": LIST_PARAMS + [
         {"name": "department_id", "in": "query", "type": "integer", "description": "Only this department"}]},
    {"group": "Employees", "method": "GET", "path": "/employees", "scope": "employees:read",
     "summary": "List employees",
     "description": "Current staff by default. Sensitive fields (Ghana Card, SSNIT, TIN, salary, bank) are "
                    "included in “sensitive” only for keys with employees:sensitive.",
     "params": LIST_PARAMS + [
         {"name": "status", "in": "query", "type": "string",
          "description": "current (default), all, or one status: probation, active, suspended, resigned, "
                         "terminated, retired, deceased"},
         {"name": "department_id", "in": "query", "type": "integer", "description": "Only this department"},
         {"name": "employee_number", "in": "query", "type": "string", "description": "Exact match"},
         {"name": "updated_since", "in": "query", "type": "string",
          "description": "ISO 8601 date-time — for incremental syncs"}],
     "example": {"data": [EMPLOYEE_EXAMPLE], "has_more": True, "next_cursor": "NDI"}},
    {"group": "Employees", "method": "GET", "path": "/employees/{id}", "scope": "employees:read",
     "summary": "Get an employee", "example": {"data": EMPLOYEE_EXAMPLE}},
    {"group": "Employees", "method": "POST", "path": "/employees", "scope": "employees:write",
     "summary": "Register an employee", "idempotent": True,
     "description": "Required: first_name, last_name, hire_date. The plan's employee limit applies. "
                    "“sensitive” needs employees:sensitive. A hire is recorded in the employment history and "
                    "audited under the key's creator.",
     "body": {"first_name": "Akosua", "last_name": "Boateng", "gender": "female", "hire_date": "2026-12-01",
              "email": "akosua@kente.com.gh", "phone": "+233 24 555 0101", "department_id": 3,
              "position_id": 7, "employment_type": "permanent", "employee_number": "EMP-0042",
              "sensitive": {"ghana_card_number": "GHA-123456789-0", "basic_salary": "4500.00"}},
     "status": 201},
    {"group": "Employees", "method": "PATCH", "path": "/employees/{id}", "scope": "employees:write",
     "summary": "Update an employee",
     "description": "Send only the fields to change. Department, position or supervisor changes are recorded as "
                    "a transfer. Status changes (exits, suspension) are made in HRMaster+, not through the API.",
     "body": {"phone": "+233 20 444 9090", "department_id": 4}},
    {"group": "Leave", "method": "GET", "path": "/leave/types", "scope": "leave:read", "summary": "List leave types",
     "params": LIST_PARAMS},
    {"group": "Leave", "method": "GET", "path": "/leave/requests", "scope": "leave:read",
     "summary": "List leave requests", "params": LIST_PARAMS + [
         {"name": "status", "in": "query", "type": "string", "description": "pending, approved, rejected, cancelled"},
         {"name": "employee_id", "in": "query", "type": "integer", "description": "One employee"},
         {"name": "from", "in": "query", "type": "string", "description": "Overlapping on or after (YYYY-MM-DD)"},
         {"name": "to", "in": "query", "type": "string", "description": "Overlapping on or before (YYYY-MM-DD)"}],
     "example": {"data": [{"id": 88, "employee": {"id": 42, "employee_number": "EMP-0042",
                                                   "name": "Akosua Boateng"},
                           "leave_type": {"id": 1, "code": "ANNUAL", "name": "Annual leave"},
                           "start_date": "2026-12-21", "end_date": "2026-12-31", "days": "7.0",
                           "status": "approved", "current_step": 2, "total_steps": 2,
                           "decided_at": "2026-12-02T10:05:00Z", "created_at": "2026-11-30T08:00:00Z"}],
                 "has_more": False, "next_cursor": None}},
    {"group": "Leave", "method": "GET", "path": "/leave/requests/{id}", "scope": "leave:read",
     "summary": "Get a leave request"},
    {"group": "Leave", "method": "POST", "path": "/leave/requests", "scope": "leave:write",
     "summary": "Submit a leave request", "idempotent": True,
     "description": "Submitted for the employee and sent through the normal approvals. Balances, notice and "
                    "overlap rules apply. Types that need a supporting document cannot be submitted by API.",
     "body": {"employee_id": 42, "leave_type_code": "ANNUAL", "start_date": "2026-12-21",
              "end_date": "2026-12-31", "reason": "Christmas with family"}, "status": 201},
    {"group": "Leave", "method": "GET", "path": "/leave/balances", "scope": "leave:read",
     "summary": "An employee's leave balances", "params": [
         {"name": "employee_id", "in": "query", "type": "integer", "description": "Required", "required": True},
         {"name": "year", "in": "query", "type": "integer", "description": "Default: this year"}]},
    {"group": "Attendance", "method": "GET", "path": "/attendance/records", "scope": "attendance:read",
     "summary": "Daily attendance records", "params": LIST_PARAMS + [
         {"name": "from", "in": "query", "type": "string", "description": "Required (YYYY-MM-DD)", "required": True},
         {"name": "to", "in": "query", "type": "string", "description": "Required; at most 93 days after from",
          "required": True},
         {"name": "employee_id", "in": "query", "type": "integer", "description": "One employee"}]},
    {"group": "Attendance", "method": "POST", "path": "/attendance/punches", "scope": "attendance:write",
     "summary": "Send clock punches", "idempotent": True,
     "description": "Up to 500 punches. Identify each person by employee_id, employee_number or the biometric_id "
                    "enrolled on the time clock. Timestamps without an offset are read in the organization's "
                    "time zone. Duplicates are ignored. 201 when all matched; 202 when some biometric ids are "
                    "unknown (they are stored and attached once the id is added to an employee).",
     "body": {"punches": [{"employee_number": "EMP-0042", "timestamp": "2026-11-30T07:58:00+00:00",
                           "direction": "in"},
                          {"biometric_id": "1042", "timestamp": "2026-11-30T17:04:00+00:00", "direction": "out"}]},
     "example": {"data": {"received": 2, "duplicates": 0, "unmatched": 0, "stored": 2, "records": 1}},
     "status": 201},
    {"group": "Payroll", "method": "GET", "path": "/payroll/runs", "scope": "payroll:read",
     "summary": "Approved payroll runs", "params": LIST_PARAMS + [
         {"name": "year", "in": "query", "type": "integer", "description": "One year"}],
     "description": "Approved and reversed runs only; drafts are never exposed."},
    {"group": "Payroll", "method": "GET", "path": "/payroll/runs/{id}", "scope": "payroll:read",
     "summary": "A payroll run with totals",
     "example": {"data": {"id": 9, "period": "2026-10", "label": "October 2026", "status": "approved",
                          "period_start": "2026-10-01", "period_end": "2026-10-31", "pay_date": "2026-10-30",
                          "employee_count": 37, "rule_set": "GH-2026", "approved_at": "2026-10-28T15:02:11Z",
                          "reversed_at": None,
                          "totals": {"gross": "182450.00", "net_pay": "139872.35", "paye": "27310.15"}}}},
    {"group": "Payroll", "method": "GET", "path": "/payroll/runs/{id}/payslips", "scope": "payroll:read",
     "summary": "Payslip figures in a run", "params": LIST_PARAMS,
     "description": "Bank account numbers are masked unless the key also has employees:sensitive."},
    {"group": "Payroll", "method": "GET", "path": "/payroll/runs/{id}/journal", "scope": "payroll:read",
     "summary": "The payroll journal",
     "description": "Balanced debit and credit lines using the account codes set under Integrations → Accounting.",
     "example": {"data": {"date": "2026-10-30", "reference": "PAY-2026-10", "narration": "Payroll October 2026",
                          "total_debits": "205167.40", "total_credits": "205167.40",
                          "lines": [{"account_code": "6000", "account_name": "Salaries and wages",
                                     "line": "salaries_expense", "department": None,
                                     "description": "Salaries and wages — October 2026",
                                     "debit": "182450.00", "credit": "0"}]}}},
]

ERRORS = [
    ("400", "invalid_json / invalid_parameter / invalid_cursor", "The request could not be read."),
    ("401", "unauthenticated / invalid_key / key_revoked / key_expired / key_owner_inactive",
     "No valid key. Keys stop working when revoked, expired, or when their creator no longer manages integrations."),
    ("403", "insufficient_scope / ip_not_allowed / plan_required / workspace_suspended",
     "The key may not do this."),
    ("404", "not_found", "No such record in your organization."),
    ("409", "journal_unavailable / run_reversed", "The record is not in a state that allows this."),
    ("413", "payload_too_large", "The body is over 1 MB."),
    ("422", "validation_error / unknown_field / idempotency_mismatch",
     "The data was refused; “field” names the problem field."),
    ("429", "rate_limited", "Over the per-minute limit; wait for Retry-After seconds."),
]


def openapi_document(base_url):
    paths = {}
    for ep in ENDPOINTS:
        op = {"summary": ep["summary"], "tags": [ep["group"]], "operationId": _op_id(ep),
              "description": ep.get("description", "") + (f"\n\nRequires scope `{ep['scope']}`." if ep["scope"]
                                                         else ""),
              "parameters": [], "responses": {}}
        for prm in ep.get("params", []):
            op["parameters"].append({"name": prm["name"], "in": prm["in"], "required": bool(prm.get("required")),
                                     "description": prm["description"], "schema": {"type": prm["type"]}})
        if "{id}" in ep["path"]:
            op["parameters"].insert(0, {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}})
        if ep.get("idempotent"):
            op["parameters"].append({"name": "Idempotency-Key", "in": "header", "required": False,
                                     "description": "Any unique string (up to 100). Retries with the same key "
                                                    "and body return the first response for 24 hours.",
                                     "schema": {"type": "string"}})
        if ep.get("body"):
            op["requestBody"] = {"required": True, "content": {"application/json": {
                "schema": {"type": "object"}, "example": ep["body"]}}}
        ok = str(ep.get("status", 200))
        op["responses"][ok] = {"description": "Success", "content": {"application/json": {
            "schema": {"type": "object"}, **({"example": ep["example"]} if ep.get("example") else {})}}}
        op["responses"]["default"] = {"description": "Error", "content": {"application/json": {
            "schema": {"$ref": "#/components/schemas/Error"}}}}
        if ep["scope"] is not None:
            op["security"] = [{"bearerAuth": []}]
        paths.setdefault(ep["path"], {})[ep["method"].lower()] = op
    return {
        "openapi": "3.1.0",
        "info": {"title": "HRMaster+ API", "version": "v1",
                 "description": "REST API for HRMaster+ workspaces. Create keys under Integrations (Business and "
                                "Enterprise plans). Permissions: " + "; ".join(f"`{k}` — {v[1]}"
                                                                              for k, v in SCOPES.items()),
                 "contact": {"name": "HRMaster+ support"}},
        "servers": [{"url": f"{base_url}/api/v1"}],
        "security": [{"bearerAuth": []}],
        "components": {
            "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer",
                                               "description": "hrm_live_… API key"}},
            "schemas": {"Error": {"type": "object", "properties": {"error": {"type": "object", "properties": {
                "code": {"type": "string"}, "message": {"type": "string"}, "field": {"type": "string"}},
                "required": ["code", "message"]}}}}},
        "paths": paths,
        "x-webhook-events": EVENTS,
    }


def _op_id(ep):
    base = ep["path"].strip("/").replace("/{id}", "_by_id").replace("/", "_") or "root"
    return f"{ep['method'].lower()}_{base}"


def grouped():
    out = {}
    for ep in ENDPOINTS:
        out.setdefault(ep["group"], []).append(ep)
    return out
