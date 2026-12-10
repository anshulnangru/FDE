"""People: users, passwords and browser sessions.

- Passwords are hashed with scrypt (stdlib), compared in constant time; 5 failed sign-ins lock the account 15 min.
- A session is a random 256-bit token in an HttpOnly, SameSite=Strict cookie; only its sha256 is stored. Every
  state-changing request made with a session must also send the session's CSRF token in a header.
- Admins manage users of their own tenant only, and cannot change their own role or deactivate themselves."""

import hashlib
import hmac
import os
import re
import secrets
from datetime import UTC, datetime, timedelta

from services.auth import Principal
from services.db import audit, connect, tenant_tx
from services.rbac import HUMAN_ROLES, ROLE_TITLES
from services.runtime import AppError, Ctx

SESSION_HOURS = 10
LOCK_AFTER, LOCK_MINUTES = 5, 15
MIN_PASSWORD = 12
TENANT_RX = re.compile(r"^[a-z0-9_-]{1,40}$")


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=len(dk) // 2)
        return hmac.compare_digest(got.hex(), dk)
    except (ValueError, TypeError):
        return False


_DUMMY = hash_password(secrets.token_hex(8))  # equal work for unknown users: no user enumeration by timing


def validate_password(pw: str) -> None:
    if len(pw or "") < MIN_PASSWORD or pw.lower() == pw or pw.upper() == pw or not re.search(r"\d", pw):
        raise AppError("VALIDATION_ERROR", f"Password must be at least {MIN_PASSWORD} characters with upper and lower "
                                           "case letters and a digit.")


def login(settings, tenant: str, user_id: str, password: str) -> dict:
    """-> {session, csrf, user}. One generic error for every failure (no hint which part was wrong)."""
    bad = AppError("UNAUTHENTICATED", "Company, user name or password is wrong, or the account is locked.")
    if not TENANT_RX.match(tenant or "") or not user_id or len(user_id) > 41 or not password or len(password) > 200:
        raise bad
    with tenant_tx(settings.app_dsn, tenant, settings) as conn:
        u = conn.execute("select * from app_user where user_id = %s for update", (user_id.lower(),)).fetchone()
        if u is None:
            check_password(password, _DUMMY)
            raise bad
        now = datetime.now(UTC)
        if not u["active"] or (u["locked_until"] and u["locked_until"] > now):
            check_password(password, _DUMMY)
            raise bad
        if not check_password(password, u["password_hash"]):
            n = u["failed_logins"] + 1
            conn.execute("update app_user set failed_logins = %s, locked_until = %s where user_id = %s",
                         (0 if n >= LOCK_AFTER else n, now + timedelta(minutes=LOCK_MINUTES) if n >= LOCK_AFTER else None, u["user_id"]))
            audit(conn, tenant, u["user_id"], "login", "LOCKED" if n >= LOCK_AFTER else "BAD_PASSWORD")
            # commit the counter even though we refuse
        else:
            conn.execute("update app_user set failed_logins = 0, locked_until = null where user_id = %s", (u["user_id"],))
            return _start_session(conn, tenant, u, now, "login")
    raise bad


def _start_session(conn, tenant: str, u: dict, now: datetime, how: str) -> dict:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    conn.execute("insert into user_session (session_hash, tenant_id, user_id, csrf_hash, expires_at) values (%s,%s,%s,%s,%s)",
                 (_h(token), tenant, u["user_id"], _h(csrf), now + timedelta(hours=SESSION_HOURS)))
    audit(conn, tenant, u["user_id"], how, "OK")
    return {"session": token, "csrf": csrf, "user": _public(u), "expires_in": SESSION_HOURS * 3600}


# ---------------- public demo ----------------
# (user_id, display name, role, department): the demo people every company gets when DEMO_PASSWORD is set, in the
# order the demo's role picker lists them.
DEMO_PEOPLE = [("admin", "Ada Admin", "admin", None), ("manager", "Morgan Manager", "manager", None),
               ("clerk", "Casey Clerk", "ap_clerk", "accounts_payable"), ("auditor", "Avery Auditor", "auditor", "audit"),
               ("payments", "Pat Payments", "payments", "payments"), ("warehouse", "Wren Warehouse", "dept_staff", "warehouse"),
               ("procurement", "Parker Procurement", "dept_staff", "procurement"), ("safety", "Sam Safety", "dept_staff", "safety"),
               ("finops", "Fin Ops", "dept_staff", "finance_ops"), ("admin2", "Sasha Second-Admin", "admin", None)]
DEMO_USERS = frozenset(p[0] for p in DEMO_PEOPLE)


def demo_people(settings) -> dict:
    return {"enabled": bool(settings.demo_tenant), "tenant": settings.demo_tenant,
            "people": [{"user_id": u, "display_name": n, "role": r, "role_title": ROLE_TITLES.get(r, r), "department": d}
                       for u, n, r, d in DEMO_PEOPLE] if settings.demo_tenant else []}


def demo_login(settings, user_id: str) -> dict:
    """Session for one of the built-in demo people of the demo company, without a password. Only that company, only
    those people; every rule (roles, four eyes, audit) applies exactly as for a normal sign-in."""
    tenant = settings.demo_tenant
    if not tenant:
        raise AppError("NOT_FOUND", "The public demo is not enabled on this server.")
    if user_id not in DEMO_USERS:
        raise AppError("VALIDATION_ERROR", "Pick one of the demo people.")
    with tenant_tx(settings.app_dsn, tenant, settings) as conn:
        u = conn.execute("select * from app_user where user_id = %s", (user_id,)).fetchone()
        if u is None or not u["active"]:
            raise AppError("NOT_FOUND", "That demo person is not available.")
        return _start_session(conn, tenant, u, datetime.now(UTC), "demo_login")


def _demo_guard(ctx: Ctx, user_id: str) -> None:
    if user_id in DEMO_USERS and ctx.p.tenant_id == ctx.svc.settings.demo_tenant:
        raise AppError("FORBIDDEN", "The built-in demo people stay as they are so every visitor can try every role. "
                                    "Create a new user to try this.")


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def resolve_session(settings, token: str, csrf: str | None, needs_csrf: bool) -> Principal | None:
    if not token or len(token) > 100:
        return None
    with connect(settings.app_dsn, settings) as conn:
        row = conn.execute("select * from resolve_session(%s)", (_h(token),)).fetchone()
    if row is None:
        return None
    tenant, user_id, role, display, dept, csrf_hash = row
    if needs_csrf and not (csrf and hmac.compare_digest(_h(csrf), csrf_hash)):
        raise AppError("FORBIDDEN", "Missing or wrong CSRF token. Reload the page and try again.")
    return Principal(tenant, user_id, role, frozenset(HUMAN_ROLES[role]), kind="human", display=display, department=dept)


def logout(ctx: Ctx, token: str) -> dict:
    ctx.conn.execute("update user_session set revoked = true where session_hash = %s", (_h(token),))
    return {"status": "signed_out"}


def _public(u: dict) -> dict:
    return {k: u[k] for k in ("user_id", "display_name", "role", "department", "active")} | {"tenant_id": u["tenant_id"]}


def me(ctx: Ctx) -> dict:
    return {"user_id": ctx.p.principal, "display_name": ctx.p.display or ctx.p.principal, "role": ctx.p.role,
            "role_title": ROLE_TITLES.get(ctx.p.role, ctx.p.role), "department": ctx.p.department, "tenant_id": ctx.p.tenant_id,
            "kind": ctx.p.kind, "permissions": sorted(ctx.p.scopes)}


# ---------------- user admin (scope: admin) ----------------
def list_users(ctx: Ctx) -> dict:
    rows = ctx.conn.execute("select user_id, display_name, role, department, active, tenant_id, locked_until from app_user order by user_id")
    return {"users": [{**_public(r), "locked": bool(r["locked_until"] and r["locked_until"] > datetime.now(UTC))} for r in rows],
            "roles": [[r, ROLE_TITLES.get(r, r)] for r in HUMAN_ROLES]}


PRIVILEGED = {"auditor", "payments", "manager", "admin"}  # roles that sign off, release money or administer


def _request(ctx: Ctx, kind: str, target: str, payload: dict) -> dict:
    from psycopg.types.json import Jsonb
    r = ctx.conn.execute("insert into admin_request (tenant_id, kind, target, payload, requested_by) values (%s,%s,%s,%s,%s) returning id",
                         (ctx.p.tenant_id, kind, target, Jsonb(payload), ctx.p.principal)).fetchone()
    return {"status": "pending_second_admin", "request_id": r["id"],
            "note": "Granting a sign-off role or resetting someone else's password needs a second administrator to approve."}


def create_user(ctx: Ctx, user_id: str, display_name: str, role: str, password: str, department: str | None = None) -> dict:
    if role not in HUMAN_ROLES:
        raise AppError("VALIDATION_ERROR", f"role must be one of {', '.join(HUMAN_ROLES)}.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,40}", user_id or ""):
        raise AppError("VALIDATION_ERROR", "User name: 2-41 lower-case letters, digits, dot, dash or underscore.")
    if not (display_name or "").strip() or len(display_name) > 100:
        raise AppError("VALIDATION_ERROR", "Display name is required (up to 100 characters).")
    validate_password(password)
    if ctx.conn.execute("select 1 from app_user where user_id = %s", (user_id,)).fetchone():
        raise AppError("CONFLICT", f"User {user_id} already exists.")
    payload = {"user_id": user_id, "display_name": display_name.strip(), "role": role, "department": department,
               "password_hash": hash_password(password)}
    if role in PRIVILEGED:
        return _request(ctx, "create_user", user_id, payload)
    return _create(ctx, payload, ctx.p.principal)


def _create(ctx: Ctx, d: dict, by: str) -> dict:
    row = ctx.conn.execute("insert into app_user (tenant_id, user_id, display_name, role, department, password_hash, created_by)"
                           " values (%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning *",
                           (ctx.p.tenant_id, d["user_id"], d["display_name"], d["role"], d["department"], d["password_hash"], by)).fetchone()
    if row is None:
        raise AppError("CONFLICT", f"User {d['user_id']} already exists.")
    return {"user": _public(row)}


def update_user(ctx: Ctx, user_id: str, role: str | None = None, active: bool | None = None, password: str | None = None,
                department: str | None = None) -> dict:
    _demo_guard(ctx, user_id)
    if user_id == ctx.p.principal and (role is not None or active is False):
        raise AppError("FORBIDDEN", "You cannot change your own role or deactivate yourself; ask another administrator.")
    if role is not None and role not in HUMAN_ROLES:
        raise AppError("VALIDATION_ERROR", f"role must be one of {', '.join(HUMAN_ROLES)}.")
    if password is not None:
        validate_password(password)
    d = {"role": role, "active": active, "department": department,
         "password_hash": hash_password(password) if password is not None else None}
    if all(v is None for v in d.values()):
        raise AppError("VALIDATION_ERROR", "Nothing to change.")
    if not ctx.conn.execute("select 1 from app_user where user_id = %s", (user_id,)).fetchone():
        raise AppError("NOT_FOUND", f"User {user_id} not found in this tenant.")
    if role in PRIVILEGED or (password is not None and user_id != ctx.p.principal):
        return _request(ctx, "update_user", user_id, d)
    return _update(ctx, user_id, d)


def _update(ctx: Ctx, user_id: str, d: dict) -> dict:
    sets, args = [], []
    for col in ("role", "active", "department"):
        if d.get(col) is not None:
            sets.append(f"{col} = %s")
            args.append(d[col])
    if d.get("password_hash"):
        sets += ["password_hash = %s", "failed_logins = 0", "locked_until = null"]
        args.append(d["password_hash"])
    row = ctx.conn.execute(f"update app_user set {', '.join(sets)} where user_id = %s returning *", (*args, user_id)).fetchone()
    if row is None:
        raise AppError("NOT_FOUND", f"User {user_id} not found in this tenant.")
    if d.get("active") is False or d.get("password_hash") or d.get("role") is not None:  # sign them out everywhere
        ctx.conn.execute("update user_session set revoked = true where user_id = %s", (user_id,))
    return {"user": _public(row)}


def list_admin_requests(ctx: Ctx) -> dict:
    rows = ctx.conn.execute("select id, kind, target, payload, requested_by, status, decided_by, ts from admin_request"
                            " order by id desc limit 100").fetchall()
    return {"items": [{**{k: v for k, v in r.items() if k != "payload"}, "ts": r["ts"].isoformat(),
                       "change": {k: v for k, v in r["payload"].items() if k != "password_hash" and v is not None}
                       | ({"password": "reset"} if r["payload"].get("password_hash") else {})} for r in rows]}


def decide_admin_request(ctx: Ctx, request_id: int, approve: bool) -> dict:
    if not ctx.p.human:
        raise AppError("FORBIDDEN", "Only a signed-in administrator can decide this.")
    r = ctx.conn.execute("select * from admin_request where id = %s and status = 'pending' for update", (request_id,)).fetchone()
    if r is None:
        raise AppError("NOT_FOUND", "No pending request with that id.")
    if r["kind"] == "update_user":
        _demo_guard(ctx, r["target"])
    if r["requested_by"] == ctx.p.principal or r["target"] == ctx.p.principal:
        raise AppError("FORBIDDEN", "Separation of duties: a second administrator (not the requester or the person affected) must decide.")
    out = {}
    if approve:
        out = _create(ctx, r["payload"], r["requested_by"]) if r["kind"] == "create_user" else _update(ctx, r["target"], r["payload"])
    ctx.conn.execute("update admin_request set status = %s, decided_by = %s, decided_at = now() where id = %s",
                     ("applied" if approve else "refused", ctx.p.principal, request_id))
    return {"request_id": request_id, "status": "applied" if approve else "refused", **out}


def seed_demo_users(settings, tenant: str, password: str) -> list[str]:
    """Demo people for a tenant; existing users are left untouched. The password comes from DEMO_PASSWORD in .env."""
    validate_password(password)
    with tenant_tx(settings.app_dsn, tenant, settings) as conn:
        added = []
        for uid, name, role, dept in DEMO_PEOPLE:
            if conn.execute("insert into app_user (tenant_id, user_id, display_name, role, department, password_hash, created_by)"
                            " values (%s,%s,%s,%s,%s,%s,'setup') on conflict do nothing returning user_id",
                            (tenant, uid, name, role, dept, hash_password(password))).fetchone():
                added.append(uid)
    return added
