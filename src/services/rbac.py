"""Roles -> permissions. Human roles sign in to the UI/API with a session; machine tokens (agents, services) carry
their scopes in api_token. Sign-off, approval and payment release additionally require a human principal
(workflow guard "human"), so no token, agent or customer tool can ever take them."""

HUMAN_ROLES: dict[str, tuple[str, ...]] = {
    "ap_clerk": ("read", "write", "case.work", "ticket.work", "report"),
    "auditor": ("read", "audit", "audit.decide", "report"),
    "payments": ("read", "payment.release", "report"),
    "dept_staff": ("read", "write", "ticket.work"),
    "manager": ("read", "write", "case.work", "ticket.work", "finding.waive", "case.reopen", "po.approve", "ticket.close",
                "report"),
    "admin": ("read", "admin", "audit", "report"),
}
ROLE_TITLES = {"ap_clerk": "AP clerk", "auditor": "Auditor", "payments": "Payments", "dept_staff": "Department staff",
               "manager": "Manager", "admin": "Administrator"}
