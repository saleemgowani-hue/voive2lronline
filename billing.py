"""SN Softech Solutions - Voice to LR
Server-side subscription, quota and tenant service.

All quota decisions are made INSIDE PostgreSQL (functions in schema vlr, see
migrations/001_saas_subscription.sql). This module only calls those functions
inside a transaction that carries the logged-in tenant id, so Row Level
Security can filter every read. Nothing here trusts values coming from the
browser: amounts, limits and counts are always computed by the database.
"""
import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import os

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

BRAND = "SN Softech Solutions – Voice to LR"

# --------------------------------------------------------------------------
# Errors (shown to users in simple Hinglish)
# --------------------------------------------------------------------------
MESSAGES = {
    "QUOTA_EXCEEDED": "Is mahine ki LR limit poori ho gayi hai. Naya LR banane ke liye plan renew ya upgrade karein.",
    "SUBSCRIPTION_EXPIRED": "Subscription ki tareekh khatam ho gayi hai. Naya LR banane ke liye renew karein.",
    "SUBSCRIPTION_INACTIVE": "Subscription abhi band (suspended) hai. SN Softech Solutions se sampark karein.",
    "TENANT_INACTIVE": "Ye account band hai. SN Softech Solutions se sampark karein.",
    "NO_SUBSCRIPTION": "Is account par koi subscription nahi hai. SN Softech Solutions se sampark karein.",
    "LR_ALREADY_FINAL": "Ye LR number pehle se final hai. Naya LR number lein ya 'Saved LR' se use kholein.",
    "LR_NOT_FOUND": "LR nahi mila.",
    "LR_NOT_FINAL": "Ye LR abhi draft hai - pehle Finalize karein.",
    "EDIT_BLOCKED": "Limit poori / subscription khatam hone par purane LR sirf dekhe aur print kiye ja sakte hain, badle nahi ja sakte. Renew ke baad edit kar sakenge.",
    "LR_NO_REQUIRED": "LR number zaroori hai.",
    "LR_NO_MISMATCH": "LR number badla nahi ja sakta.",
    "LR_IMMUTABLE": "LR number badla nahi ja sakta.",
    "FIELDS_REQUIRED": "LR No, Consignor aur Consignee zaroori hain.",
    "TOO_MANY_DRAFTS": "Bahut saare draft pade hain. Purane draft finalize karein.",
    "BAD_DATA": "LR ka data sahi nahi hai.",
    "PLAN_NOT_AVAILABLE": "Ye plan abhi uplabdh nahi hai.",
    "ALREADY_RENEWED": "Agle mahine ka renewal pehle se ho chuka hai.",
    "UPGRADE_NEEDS_ACTIVE": "Upgrade sirf chalu subscription par hota hai. Subscription khatam ho gayi ho to naye plan par Renew karein.",
    "UPGRADE_AFTER_RENEWAL": "Agle mahine ka renewal pehle se paid hai, isliye abhi upgrade nahi ho sakta. SN Softech Solutions se sampark karein.",
    "NOT_AN_UPGRADE": "Ye plan aapke abhi ke plan se bada nahi hai. Chhota plan agle renewal par chunein.",
    "BAD_METHOD": "Payment ka tareeka sahi nahi hai.",
    "BAD_PURPOSE": "Payment ka prakar sahi nahi hai.",
    "BAD_UTR": "UTR / Reference number sahi nahi lag raha (8 se 30 akshar/ank).",
    "UTR_ALREADY_USED": "Ye UTR number pehle hi kisi payment mein diya ja chuka hai.",
    "TXN_NOT_OPEN": "Ye payment ab badla nahi ja sakta (pehle hi process ho chuka hai).",
    "TXN_NOT_FOUND": "Payment record nahi mila.",
    "GATEWAY_MISMATCH": "Payment ki jaankari match nahi hui. Paisa kata ho to SN Softech Solutions ko UTR bhejein.",
    "PAYMENT_NOT_SUCCESS": "Payment safal nahi hua.",
    "REASON_REQUIRED": "Kaaran (reason) likhna zaroori hai.",
    "BAD_DELTA": "Quota adjustment sahi nahi hai.",
    "BAD_DATE": "Tareekh sahi nahi hai.",
    "USER_NOT_FOUND": "User nahi mila.",
    "LOGIN_FAILED": "Username ya password galat hai.",
    "LOGIN_LOCKED": "Bahut baar galat password. 15 minute baad koshish karein.",
    "PERMISSION_DENIED": "Is kaam ki anumati nahi hai.",
    "TENANT_CONTEXT_MISSING": "Login session nahi mila. Dobara login karein.",
    "TENANT_MISMATCH": "Login session nahi mila. Dobara login karein.",
    "UNCOUNTED_FINAL_LR": "LR count nahi hua, isliye save nahi hua.",
    "DUPLICATE": "Ye naam / username pehle se hai.",
    "SIGNUP_CLOSED": "Naya account abhi band hai. SN Softech Solutions se sampark karein.",
    "SIGNUP_COMPANY": "Transport company ka naam likhein.",
    "SIGNUP_MOBILE": "Sahi 10 ank ka mobile number likhein.",
    "SIGNUP_EMAIL": "Email sahi nahi lag raha.",
    "SIGNUP_USERNAME": "Username 3-30 akshar ka ho (A-Z, 0-9, _ . - ), bina space.",
    "SIGNUP_BUSY": "Abhi bahut saare naye account ban rahe hain. Thodi der baad koshish karein.",
    "USERNAME_TAKEN": "Ye username pehle se kisi ka hai. Doosra username chunein.",
    "MOBILE_TAKEN": "Is mobile number se account pehle se bana hai. Sign in karein ya 'Password bhool gaye' use karein.",
    "EMAIL_TAKEN": "Is email se account pehle se bana hai. Sign in karein ya 'Password bhool gaye' use karein.",
    "TRIAL_BUY_PLAN": "Free trial mein upgrade nahi hota - seedha plan kharidein (Renew chunein).",
    "RESET_TOO_MANY": "Ek ghante mein 3 se zyada baar OTP maanga gaya. Thodi der baad koshish karein.",
    "RESET_INVALID": "OTP sahi nahi hai ya purana ho gaya. Naya OTP mangwayein.",
    "RESET_EXPIRED": "OTP ka samay (10 minute) khatam ho gaya ya bahut galat koshish hui. Naya OTP mangwayein.",
    "RESET_WRONG_OTP": "OTP galat hai.",
    "WEAK_PASSWORD": "Password kam se kam 6 akshar ka rakhein.",
    "BAD_SETTING": "Setting sahi nahi hai.",
}


class BillingError(Exception):
    def __init__(self, code, detail=""):
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}" if detail else code)

    @property
    def message(self):
        return MESSAGES.get(self.code, f"Error: {self.code} {self.detail}".strip())

    @property
    def blocks_generation(self):
        return self.code in ("QUOTA_EXCEEDED", "SUBSCRIPTION_EXPIRED", "SUBSCRIPTION_INACTIVE",
                             "TENANT_INACTIVE", "NO_SUBSCRIPTION")


# --------------------------------------------------------------------------
# Connection + transaction helpers
# --------------------------------------------------------------------------
def make_pool(url, max_size=4):
    """Connection pool. prepare_threshold=None keeps it compatible with the
    Supabase transaction pooler (port 6543)."""
    from psycopg_pool import ConnectionPool
    return ConnectionPool(url, min_size=1, max_size=max_size, open=True, timeout=20,
                          kwargs={"prepare_threshold": None, "connect_timeout": 15})


@contextlib.contextmanager
def tx(pool, tenant=None):
    """One database transaction. When tenant is given, it is stored in the
    transaction-local setting app.tenant_id, which RLS policies and the vlr
    functions check."""
    try:
        with pool.connection() as conn:
            with conn.transaction():
                with conn.cursor(row_factory=dict_row) as cur:
                    if tenant is not None:
                        cur.execute("select set_config('app.tenant_id', %s, true)", (str(int(tenant)),))
                    yield cur
    except psycopg.errors.RaiseException as e:
        msg = (e.diag.message_primary or "")
        if msg.startswith("VLR:"):
            code, _, detail = msg[4:].partition("|")
            raise BillingError(code, detail) from None
        raise
    except psycopg.errors.InsufficientPrivilege as e:
        raise BillingError("PERMISSION_DENIED", str(e).splitlines()[0]) from None
    except psycopg.errors.UniqueViolation as e:
        raise BillingError("DUPLICATE", (e.diag.constraint_name or "")) from None


def _one(pool, tenant, sql, params=()):
    with tx(pool, tenant) as cur:
        cur.execute(sql, params)
        return cur.fetchone() if cur.description else None


def _all(pool, tenant, sql, params=()):
    with tx(pool, tenant) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# --------------------------------------------------------------------------
# Passwords (PBKDF2-SHA256, standard library only)
# --------------------------------------------------------------------------
_ITER = 200_000


def hash_password(pw):
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, _ITER)
    return f"pbkdf2_sha256${_ITER}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def verify_password(pw, stored):
    try:
        algo, it, salt, h = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


def login(pool, username, password):
    """Returns {'user_id','tenant_id','tenant_code','tenant_name'} or raises BillingError."""
    row = _one(pool, None, "select * from vlr.get_login(%s)", (username or "",))
    if not row:
        verify_password(password or "", hash_password("dummy"))   # same timing for unknown users
        raise BillingError("LOGIN_FAILED")
    if row["locked_until"] and row["locked_until"] > dt.datetime.now(dt.timezone.utc):
        raise BillingError("LOGIN_LOCKED")
    ok = verify_password(password or "", row["pw_hash"])
    _one(pool, None, "select vlr.record_login(%s, %s)", (row["user_id"], ok))
    if not ok:
        raise BillingError("LOGIN_FAILED")
    if not (row["user_active"] and row["tenant_active"]):
        raise BillingError("TENANT_INACTIVE")
    return {k: row[k] for k in ("user_id", "tenant_id", "tenant_code", "tenant_name")}


def public_settings(pool):
    try:
        return _one(pool, None, "select vlr.public_settings() as s")["s"]
    except Exception:
        return {"signup_enabled": False, "trial_days": 0, "trial_lr": 0}


def signup(pool, company, owner, mobile, email, username, password):
    """Naya transporter khud account banata hai -> free trial. Returns {'tenant_id','tenant_code',...}."""
    if len(password or "") < 6:
        raise BillingError("WEAK_PASSWORD")
    return _one(pool, None, "select vlr.signup_tenant(%s,%s,%s,%s,%s,%s) as r",
                (company, owner, mobile, email, username, hash_password(password)))["r"]


def make_otp():
    import secrets as _s
    return f"{_s.randbelow(1_000_000):06d}"


def request_password_reset(pool, login_id, channel):
    """channel: email | whatsapp | admin. Returns (info, otp). The caller sends the OTP."""
    otp = make_otp() if channel != "admin" else None
    info = _one(pool, None, "select vlr.request_password_reset(%s,%s,%s) as r", (login_id or "", channel, otp))["r"]
    return info, otp


def reset_password_with_otp(pool, login_id, otp, new_password):
    if len(new_password or "") < 6:
        raise BillingError("WEAK_PASSWORD")
    r = _one(pool, None, "select vlr.reset_password_with_otp(%s,%s,%s) as r",
             (login_id or "", (otp or "").strip(), hash_password(new_password)))["r"]
    if not r.get("ok"):
        raise BillingError(r.get("reason", "RESET_INVALID"), str(r.get("attempts_left", "")))
    return True


def tenant_public(pool, code=None):
    """Tenant name/settings for the QR viewer (no login). code=None -> legacy tenant."""
    return _one(pool, None, "select * from vlr.tenant_public(%s)", (code,))


def tenant_asset_public(pool, tenant_id, kind):
    r = _one(pool, None, "select vlr.tenant_asset_public(%s, %s) as b", (tenant_id, kind))
    return bytes(r["b"]) if r and r["b"] is not None else None


def confirm_gateway_payment(pool, txn_ref, order_id, payment_id, amount_paise, raw=None):
    """Only call after payments.verify_* confirmed the payment server-to-server."""
    r = _one(pool, None, "select vlr.confirm_gateway_payment(%s,%s,%s,%s,%s) as r",
             (txn_ref, order_id, payment_id, int(amount_paise), Jsonb(raw or {})))
    return r["r"]


# --------------------------------------------------------------------------
# Tenant (customer) service
# --------------------------------------------------------------------------
class TenantService:
    def __init__(self, pool, tenant_id, actor="user"):
        self.pool, self.tid, self.actor = pool, int(tenant_id), str(actor)

    # ---- subscription ----
    def state(self):
        return _one(self.pool, self.tid, "select vlr.subscription_state(%s) as s", (self.tid,))["s"]

    def plans(self):
        return _all(self.pool, self.tid,
                    "select code, name, price_paise, lr_limit from vlr.subscription_plans "
                    "where is_active order by sort_order, price_paise")

    def set_auto_renew(self, on):
        _one(self.pool, self.tid, "select vlr.set_auto_renew(%s, %s)", (self.tid, bool(on)))

    def history(self, limit=100):
        return _all(self.pool, self.tid,
                    "select created_at, event, details, actor from vlr.subscription_history "
                    "order by created_at desc limit %s", (limit,))

    # ---- LR ----
    def finalize_lr(self, data):
        return _one(self.pool, self.tid, "select vlr.finalize_lr(%s,%s,%s,%s) as r",
                    (self.tid, data.get("lr_no", ""), Jsonb(data), self.actor))["r"]

    def save_draft(self, data):
        return _one(self.pool, self.tid, "select vlr.save_draft(%s,%s,%s,%s) as r",
                    (self.tid, data.get("lr_no", ""), Jsonb(data), self.actor))["r"]

    def update_final_lr(self, data):
        return _one(self.pool, self.tid, "select vlr.update_final_lr(%s,%s,%s,%s) as r",
                    (self.tid, data.get("lr_no", ""), Jsonb(data), self.actor))["r"]

    def lr_list(self, limit=2000):
        return _all(self.pool, self.tid,
                    "select lr_no, status, data, is_legacy, finalized_at, updated_at from vlr.lr_records "
                    "order by updated_at desc, id desc limit %s", (limit,))

    def lr_get(self, lr_no):
        return _one(self.pool, self.tid,
                    "select lr_no, status, data, is_legacy, finalized_at, updated_at from vlr.lr_records "
                    "where lr_no = %s", (lr_no,))

    def next_lr_no(self, prefix):
        r = _one(self.pool, self.tid,
                 r"""select coalesce(max((substring(lr_no from '(\d+)$'))::numeric), 1000) + 1 as n
                     from vlr.lr_records where left(lr_no, length(%s)) = %s
                     and substring(lr_no from '(\d+)$') is not null""", (prefix, prefix))
        return f"{prefix}{int(r['n'])}"

    def change_password(self, user_id, username, old_password, new_password):
        if len(new_password or "") < 6:
            raise BillingError("WEAK_PASSWORD")
        a = login(self.pool, username, old_password)          # purana password jaanchein
        if int(a["user_id"]) != int(user_id):
            raise BillingError("LOGIN_FAILED")
        _one(self.pool, self.tid, "select vlr.change_own_password(%s,%s,%s)",
             (self.tid, int(user_id), hash_password(new_password)))

    # ---- parties / settings / assets ----
    def parties(self):
        return [r["name"] for r in _all(self.pool, self.tid, "select name from vlr.parties order by name")]

    def add_parties(self, names):
        with tx(self.pool, self.tid) as cur:
            for n in {str(x).strip() for x in names if str(x or "").strip()}:
                cur.execute("insert into vlr.parties(tenant_id, name) values (%s, %s) on conflict do nothing",
                            (self.tid, n))

    def tenant(self):
        return _one(self.pool, self.tid,
                    "select id, code, name, is_active, inherit_secrets, settings from vlr.tenants where id = %s",
                    (self.tid,))

    def save_settings(self, values):
        _one(self.pool, self.tid, "select vlr.save_tenant_settings(%s, %s)", (self.tid, Jsonb(values)))

    def asset(self, kind):
        r = _one(self.pool, self.tid, "select data from vlr.tenant_assets where kind = %s", (kind,))
        return bytes(r["data"]) if r else None

    def save_asset(self, kind, data):
        _one(self.pool, self.tid,
             "insert into vlr.tenant_assets(tenant_id, kind, data) values (%s,%s,%s) "
             "on conflict (tenant_id, kind) do update set data = excluded.data, updated_at = now()",
             (self.tid, kind, data))

    # ---- payments ----
    def create_payment(self, plan_code, purpose, method):
        return _one(self.pool, self.tid, "select vlr.create_payment(%s,%s,%s,%s,%s) as r",
                    (self.tid, plan_code, purpose, method, self.actor))["r"]

    def set_gateway_order(self, txn_ref, order_id):
        _one(self.pool, self.tid, "select vlr.set_gateway_order(%s,%s,%s)", (self.tid, txn_ref, order_id))

    def submit_utr(self, txn_ref, utr):
        _one(self.pool, self.tid, "select vlr.submit_manual_payment(%s,%s,%s)", (self.tid, txn_ref, utr))

    def mark_failed(self, txn_ref, reason):
        _one(self.pool, self.tid, "select vlr.mark_payment_failed(%s,%s,%s)", (self.tid, txn_ref, reason))

    def payments(self, limit=100):
        return _all(self.pool, self.tid,
                    """select p.txn_ref, p.created_at, p.purpose, p.method, p.amount_paise, p.status, p.utr,
                              p.gateway_order_id, p.gateway_payment_id, p.invoice_no, p.verified_at,
                              p.failure_reason, s.code as plan_code, s.name as plan_name
                       from vlr.payment_transactions p join vlr.subscription_plans s on s.id = p.plan_id
                       order by p.created_at desc limit %s""", (limit,))

    def payment(self, txn_ref):
        return _one(self.pool, self.tid,
                    """select p.*, s.code as plan_code, s.name as plan_name
                       from vlr.payment_transactions p join vlr.subscription_plans s on s.id = p.plan_id
                       where p.txn_ref = %s""", (txn_ref,))


# --------------------------------------------------------------------------
# SN Super Admin service (uses the vlr_admin connection)
# --------------------------------------------------------------------------
class AdminService:
    def __init__(self, pool, actor="sn_admin"):
        self.pool, self.actor = pool, "admin:" + str(actor)

    def _call(self, fn, *args):
        ph = ",".join(["%s"] * len(args))
        return _one(self.pool, None, f"select vlr.{fn}({ph}) as r", args)["r"]

    # ---- views ----
    def tenants_overview(self):
        return _all(self.pool, None, """
            select t.id, t.code, t.name, t.is_active, t.inherit_secrets,
                   p.code as plan_code, s.status, s.price_paise, s.lr_limit, s.bonus_lr, s.lr_used,
                   s.lr_limit + s.bonus_lr as allowance,
                   greatest(s.lr_limit + s.bonus_lr - s.lr_used, 0) as remaining,
                   case when s.lr_limit + s.bonus_lr > 0
                        then round(100.0 * s.lr_used / (s.lr_limit + s.bonus_lr), 1) end as usage_pct,
                   s.cycle_start, s.cycle_end, s.prepaid_cycles, s.custom_lr_limit,
                   vlr.today() >= s.cycle_end as expired,
                   (select count(*) from vlr.lr_records r where r.tenant_id = t.id and r.status = 'final') as total_final_lr,
                   (select count(*) from vlr.payment_transactions x where x.tenant_id = t.id
                      and x.status = 'pending_verification') as pending_payments,
                   (select string_agg(username, ', ') from vlr.tenant_users u where u.tenant_id = t.id) as users
            from vlr.tenants t
            left join vlr.tenant_subscriptions s on s.tenant_id = t.id
            left join vlr.subscription_plans p on p.id = s.plan_id
            order by t.name""")

    def plans(self, include_inactive=True):
        return _all(self.pool, None, "select * from vlr.subscription_plans "
                    + ("" if include_inactive else "where is_active ") + "order by sort_order, price_paise")

    def payments(self, status=None, tenant_id=None, limit=500):
        cond, args = [], []
        if status:
            cond.append("p.status = %s"); args.append(status)
        if tenant_id:
            cond.append("p.tenant_id = %s"); args.append(tenant_id)
        where = ("where " + " and ".join(cond)) if cond else ""
        return _all(self.pool, None, f"""
            select p.txn_ref, p.created_at, t.code as tenant_code, t.name as tenant_name, s.code as plan_code,
                   p.purpose, p.method, p.amount_paise, p.status, p.utr, p.gateway_order_id,
                   p.gateway_payment_id, p.verified_by, p.verified_at, p.invoice_no, p.failure_reason
            from vlr.payment_transactions p join vlr.tenants t on t.id = p.tenant_id
            join vlr.subscription_plans s on s.id = p.plan_id {where}
            order by p.created_at desc limit %s""", (*args, limit))

    def payment(self, txn_ref):
        return _one(self.pool, None, """select p.*, s.code as plan_code, s.name as plan_name
            from vlr.payment_transactions p join vlr.subscription_plans s on s.id = p.plan_id
            where p.txn_ref = %s""", (txn_ref,))

    def usage_by_cycle(self, tenant_id):
        return _all(self.pool, None, """
            select cycle_no, cycle_start, count(*) as lr_counted, min(counted_at) as first_lr,
                   max(counted_at) as last_lr
            from vlr.lr_usage where tenant_id = %s group by cycle_no, cycle_start
            order by cycle_start desc""", (tenant_id,))

    def history(self, tenant_id=None, limit=300):
        if tenant_id:
            return _all(self.pool, None, """select h.created_at, t.code as tenant_code, h.event, h.details, h.actor
                from vlr.subscription_history h join vlr.tenants t on t.id = h.tenant_id
                where h.tenant_id = %s order by h.created_at desc limit %s""", (tenant_id, limit))
        return _all(self.pool, None, """select h.created_at, t.code as tenant_code, h.event, h.details, h.actor
            from vlr.subscription_history h join vlr.tenants t on t.id = h.tenant_id
            order by h.created_at desc limit %s""", (limit,))

    def quota_adjustments(self, tenant_id=None):
        return _all(self.pool, None, """select q.created_at, t.code as tenant_code, q.cycle_no, q.delta,
                q.reason, q.actor from vlr.quota_adjustments q join vlr.tenants t on t.id = q.tenant_id
                where (%s::bigint is null or q.tenant_id = %s) order by q.created_at desc""",
                    (tenant_id, tenant_id))

    def reset_requests(self, only_open=True):
        return _all(self.pool, None, f"""
            select r.id, r.created_at, r.channel, r.status, r.handled_by, u.username, u.full_name, u.mobile,
                   u.email, t.code as tenant_code, t.name as tenant_name
            from vlr.password_resets r join vlr.tenant_users u on u.id = r.user_id
            join vlr.tenants t on t.id = r.tenant_id
            {"where r.status = 'open' and r.channel = 'admin'" if only_open else ""}
            order by r.created_at desc limit 200""")

    def close_reset(self, rid):
        self._call("admin_close_reset", int(rid), self.actor)

    def app_settings(self):
        return {r["key"]: r["value"] for r in _all(self.pool, None, "select key, value from vlr.app_settings")}

    def set_setting(self, key, value):
        self._call("admin_set_setting", key, str(value), self.actor)

    def set_user_contact(self, username, full_name, mobile, email):
        self._call("admin_set_user_contact", username, full_name, mobile, email, self.actor)

    def users(self, tenant_id):
        return _all(self.pool, None, """select username, full_name, mobile, email, is_active, last_login
            from vlr.tenant_users where tenant_id = %s order by id""", (tenant_id,))

    def tenant_name(self, tenant_id):
        r = _one(self.pool, None, "select code, name from vlr.tenants where id = %s", (tenant_id,))
        return r

    # ---- changes (every one is audited in subscription_history) ----
    def upsert_plan(self, code, name, price_rupees, lr_limit, active=True, sort=0):
        return self._call("admin_upsert_plan", code, name, int(round(float(price_rupees) * 100)), int(lr_limit),
                          bool(active), int(sort), self.actor)

    def create_tenant(self, code, name, username, password, plan_code, start=None):
        return self._call("admin_create_tenant", code, name, username, hash_password(password), plan_code,
                          start, self.actor)

    def add_user(self, tenant_id, username, password):
        self._call("admin_add_user", tenant_id, username, hash_password(password), self.actor)

    def set_password(self, username, password):
        self._call("admin_set_password", username, hash_password(password), self.actor)

    def assign_plan(self, tenant_id, plan_code, new_cycle, reason):
        self._call("admin_assign_plan", tenant_id, plan_code, bool(new_cycle), self.actor, reason)

    def set_subscription_status(self, tenant_id, status, reason):
        self._call("admin_set_subscription_status", tenant_id, status, self.actor, reason)

    def set_tenant_active(self, tenant_id, active, reason):
        self._call("admin_set_tenant_active", tenant_id, bool(active), self.actor, reason)

    def set_lr_limit(self, tenant_id, limit, reason):
        self._call("admin_set_lr_limit", tenant_id, (int(limit) if limit else None), self.actor, reason)

    def extend_expiry(self, tenant_id, new_cycle_end, reason):
        self._call("admin_extend_expiry", tenant_id, new_cycle_end, self.actor, reason)

    def adjust_quota(self, tenant_id, delta, reason):
        self._call("admin_adjust_quota", tenant_id, int(delta), reason, self.actor)

    def approve_payment(self, txn_ref, note=""):
        return self._call("admin_approve_payment", txn_ref, self.actor, note)

    def reject_payment(self, txn_ref, reason):
        self._call("admin_reject_payment", txn_ref, self.actor, reason)

    def record_payment(self, tenant_id, plan_code, purpose, method, reference):
        return self._call("admin_record_payment", tenant_id, plan_code, purpose, method, reference, self.actor)


def rupees(paise):
    try:
        v = int(paise or 0) / 100
    except (TypeError, ValueError):
        return "₹0"
    return f"₹{v:,.0f}" if v == int(v) else f"₹{v:,.2f}"
