"""HRMaster+ permission matrix — the single source of truth for authorization.

``flask rbac sync`` (and the test fixtures) write this matrix to the ``roles``,
``permissions`` and ``role_permissions`` tables. Routes are protected with
``@permission_required(...)``; templates only *hide* controls for convenience.

Permissions for modules that are not built yet are defined now so the matrix is
complete and later stages only add routes, not authorization design.
"""

# key: (module, description)
PERMISSIONS = {
    # --- Organization workspace (Stage 3) ---------------------------------
    "org.dashboard": ("organization", "View the organization dashboard"),
    "org.settings": ("organization", "Manage organization profile and settings"),
    "org.branding": ("organization", "Manage organization logo and branding"),
    "users.view": ("users", "View organization user accounts"),
    "users.invite": ("users", "Invite users to the organization"),
    "users.manage": ("users", "Change user roles, deactivate and reactivate users"),
    "audit.view": ("audit", "View the organization audit log"),
    # --- Employees & structure (Stages 4–5) --------------------------------
    "employees.view": ("employees", "View employee records within own scope (team / department)"),
    "employees.view_all": ("employees", "View all employee records in the organization"),
    "employees.manage": ("employees", "Register and update employees"),
    "employees.sensitive": ("employees", "View/edit restricted fields (Ghana Card, salary, bank)"),
    "employees.documents": ("employees", "Manage employee documents"),
    "employees.export": ("employees", "Export employee records"),
    "structure.manage": ("structure", "Manage departments, positions and reporting lines"),
    # --- Attendance & leave (Stages 6–7) -----------------------------------
    "attendance.self": ("attendance", "Clock in/out and view own attendance"),
    "attendance.team": ("attendance", "Review attendance of assigned staff"),
    "attendance.manage": ("attendance", "Manage attendance, shifts, devices and corrections"),
    "leave.apply": ("leave", "Apply for leave"),
    "leave.approve": ("leave", "Approve or reject assigned leave requests"),
    "leave.manage": ("leave", "Manage leave types, policies and balances"),
    # --- Payroll (Stage 8) -------------------------------------------------
    "payroll.self": ("payroll", "View own payslips"),
    "payroll.view": ("payroll", "View payroll records"),
    "payroll.process": ("payroll", "Prepare and calculate payroll"),
    "payroll.approve": ("payroll", "Approve and lock payroll runs"),
    # --- Talent (Stages 10–13) ---------------------------------------------
    "recruitment.manage": ("recruitment", "Manage vacancies, applicants and offers"),
    "performance.self": ("performance", "Complete own appraisals"),
    "performance.review": ("performance", "Review assigned staff"),
    "performance.manage": ("performance", "Manage appraisal cycles and templates"),
    "training.manage": ("training", "Manage training programmes"),
    "training.self": ("self-service", "View own training, request places, evaluate courses and upload certificates"),
    "relations.manage": ("relations", "Manage confidential disciplinary and grievance cases"),
    "relations.self": ("self-service", "Raise grievances, see own cases, answer queries and appeal decisions"),
    "ai.use": ("self-service", "Ask the HR assistant about company policies and your own leave"),
    "ai.draft": ("ai", "Draft announcements, letter templates and job adverts with the AI assistant"),
    "ai.manage": ("ai", "Turn the AI assistant on or off and set its limits"),
    # --- Documents, reports, comms ----------------------------------------
    "documents.self": ("documents", "View own documents"),
    "documents.manage": ("documents", "Manage organization documents and contracts"),
    "reports.view": ("reports", "View HR reports"),
    "reports.payroll": ("reports", "View payroll and statutory reports"),
    "reports.all": ("reports", "View organization-wide analytics (otherwise limited to own departments)"),
    "reports.schedule": ("reports", "Schedule reports for themselves and colleagues"),
    "billing.view": ("billing", "View the subscription and invoices"),
    "billing.manage": ("billing", "Change plan, pay invoices and manage the payment method"),
    "announcements.manage": ("communication", "Publish announcements"),
    "integrations.manage": ("integrations", "Manage API keys, webhooks and accounting export settings"),
    # --- Employee self-service (Stage 9) ----------------------------------
    "profile.self": ("self-service", "View own employee profile and request changes"),
    "requests.self": ("self-service", "Submit HR requests (letters, document copies, enquiries)"),
    "requests.manage": ("self-service", "Process employee requests, profile changes and uploaded documents"),
    "billing.manage": ("billing", "Manage the organization subscription"),
    # --- Platform (no tenant) ----------------------------------------------
    "platform.dashboard": ("platform", "View platform dashboard"),
    "platform.orgs.view": ("platform", "View organizations (metadata only)"),
    "platform.orgs.manage": ("platform", "Suspend and reactivate organizations"),
    "platform.billing": ("platform", "Manage plans, subscriptions and revenue"),
    "platform.support": ("platform", "Open consent-based support sessions"),
    "platform.settings": ("platform", "Manage platform configuration"),
    "platform.audit": ("platform", "View platform audit log"),
}

_SELF_SERVICE = {
    "org.dashboard", "attendance.self", "leave.apply", "payroll.self",
    "performance.self", "documents.self", "profile.self", "requests.self", "training.self",
    "relations.self", "ai.use",
}

# key: (name, scope, rank, description, permissions)
ROLES = {
    # Platform roles
    "super_admin": (
        "Super Administrator", "platform", 1, "Operates the HRMaster+ platform.",
        {"platform.dashboard", "platform.orgs.view", "platform.orgs.manage", "platform.billing",
         "platform.support", "platform.settings", "platform.audit"},
    ),
    "platform_support": (
        "Platform Support Administrator", "platform", 2, "Supports tenants with consent.",
        {"platform.dashboard", "platform.orgs.view", "platform.support"},
    ),
    "platform_finance": (
        "Platform Finance Administrator", "platform", 3, "Subscriptions and revenue.",
        {"platform.dashboard", "platform.orgs.view", "platform.billing"},
    ),
    # Organization roles
    "org_admin": (
        "Organization Administrator", "organization", 10, "Owns the workspace and all modules.",
        {k for k in PERMISSIONS if not k.startswith("platform.")},
    ),
    "hr_manager": (
        "HR Manager", "organization", 20, "Runs all HR operations.",
        _SELF_SERVICE | {
            "users.view", "users.invite", "audit.view",
            "employees.view", "employees.view_all", "employees.manage", "employees.sensitive", "employees.documents", "employees.export",
            "structure.manage", "attendance.team", "attendance.manage", "leave.approve", "leave.manage",
            "recruitment.manage", "performance.review", "performance.manage", "training.manage",
            "relations.manage", "documents.manage", "reports.view", "announcements.manage", "requests.manage",
            "ai.draft", "reports.all", "reports.schedule",
        },
    ),
    "hr_officer": (
        "HR Officer", "organization", 30, "Registers employees and processes HR requests.",
        _SELF_SERVICE | {
            "users.view", "employees.view", "employees.view_all", "employees.manage", "employees.documents",
            "attendance.team", "documents.manage", "reports.view", "requests.manage", "ai.draft",
            "reports.all",
        },
    ),
    "finance_officer": (
        "Finance Officer (Accountant)", "organization", 40, "Processes payroll and payments.",
        _SELF_SERVICE | {
            "employees.view", "employees.view_all", "employees.sensitive", "payroll.view", "payroll.process",
            "payroll.approve", "reports.view", "reports.payroll", "reports.all", "reports.schedule",
            "billing.view",
        },
    ),
    "department_head": (
        "Department Head", "organization", 50, "Leads a department.",
        _SELF_SERVICE | {"employees.view", "attendance.team", "leave.approve", "performance.review", "reports.view",
                         "reports.schedule"},
    ),
    "supervisor": (
        "Supervisor", "organization", 60, "Supervises assigned staff.",
        _SELF_SERVICE | {"employees.view", "attendance.team", "leave.approve", "performance.review"},
    ),
    "auditor": (
        "Auditor", "organization", 70, "Read-only access to audit logs and reports.",
        {"org.dashboard", "audit.view", "users.view", "reports.view", "reports.payroll", "reports.all", "payroll.view"},
    ),
    "employee": (
        "Employee", "organization", 90, "Employee self-service.",
        set(_SELF_SERVICE),
    ),
}

ORG_ADMIN_ROLE = "org_admin"
DEFAULT_INVITE_ROLE = "employee"


def validate_matrix():
    for key, (_n, scope, _r, _d, perms) in ROLES.items():
        unknown = perms - PERMISSIONS.keys()
        if unknown:
            raise ValueError(f"Role {key} references unknown permissions: {sorted(unknown)}")
        if scope == "organization" and any(p.startswith("platform.") for p in perms):
            raise ValueError(f"Organization role {key} must not hold platform permissions")
        if scope == "platform" and any(not p.startswith("platform.") for p in perms):
            raise ValueError(f"Platform role {key} must not hold tenant permissions")


validate_matrix()
