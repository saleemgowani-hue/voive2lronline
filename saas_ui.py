"""SN Softech Solutions - Voice to LR
Streamlit screens for SaaS mode: login, subscription dashboard, alerts,
renewal / upgrade / payment, and the SN Super Admin panel.

Every decision shown here is re-checked in the database; these screens only
display state and call the server-side functions in billing.py.
"""
import datetime as dt
import hmac
import time

import pandas as pd
import streamlit as st

import billing
import invoice
import notify
import payments
from billing import BRAND, BillingError, rupees

PAGE_SUB = "Subscription"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _d(x):
    if not x:
        return "-"
    try:
        return dt.date.fromisoformat(str(x)[:10]).strftime("%d-%m-%Y")
    except ValueError:
        return str(x)


def _dt(x):
    if not x:
        return ""
    try:
        return x.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d-%m-%Y %H:%M")
    except Exception:
        return str(x)[:16]


def brand_header(sub=""):
    st.markdown(
        f"""<div style="background:linear-gradient(90deg,#12295c,#1d4ed8);padding:14px 18px;border-radius:12px;
        color:#fff;margin-bottom:12px"><div style="font-size:1.25rem;font-weight:700">{BRAND}</div>
        <div style="opacity:.85;font-size:.9rem">{sub or 'Smart Software Solutions for Growing Businesses'}</div></div>""",
        unsafe_allow_html=True)


def progress_bar(pct, used, total):
    pct = float(pct or 0)
    color = "#16a34a" if pct < 80 else "#d97706" if pct < 90 else "#ea580c" if pct < 100 else "#dc2626"
    w = min(max(pct, 0), 100)
    st.markdown(
        f"""<div style="margin:6px 0 2px 0;font-size:.9rem"><b>{used:,}</b> / {total:,} LR used
        &nbsp;·&nbsp; <b style="color:{color}">{pct:g}%</b></div>
        <div style="background:#e5e7eb;border-radius:999px;height:18px;overflow:hidden">
        <div style="width:{w}%;background:{color};height:18px;border-radius:999px;transition:width .4s"></div></div>""",
        unsafe_allow_html=True)


def seller(S):
    return {"name": S.get("SN_COMPANY_NAME", "SN Softech Solutions"),
            "tagline": S.get("SN_TAGLINE", "Smart Software Solutions for Growing Businesses"),
            "contact": S.get("SN_CONTACT", "+91 99931 99719"), "email": S.get("SN_EMAIL", ""),
            "address": S.get("SN_ADDRESS", ""), "gstin": S.get("SN_GSTIN", ""),
            "gst_rate": S.get("SN_GST_RATE", 18)}


def gateway(S):
    if S.get("RAZORPAY_KEY_ID") and S.get("RAZORPAY_KEY_SECRET"):
        return payments.RazorpayGateway(S["RAZORPAY_KEY_ID"], S["RAZORPAY_KEY_SECRET"])
    return None


def contact_line(S):
    return f"Help: SN Softech Solutions · {S.get('SN_CONTACT', '+91 99931 99719')}"


# --------------------------------------------------------------------------
# Login
# --------------------------------------------------------------------------
def _admin_ok(S, user, pw):
    want_user = str(S.get("SN_ADMIN_USER", "snadmin"))
    if not hmac.compare_digest(user.strip().lower(), want_user.lower()):
        return False
    if S.get("SN_ADMIN_PASSWORD_HASH"):
        return billing.verify_password(pw, str(S["SN_ADMIN_PASSWORD_HASH"]))
    if S.get("SN_ADMIN_PASSWORD"):
        return hmac.compare_digest(pw, str(S["SN_ADMIN_PASSWORD"]))
    return False


def _sign_in(pool, ss, login_id, pw):
    a = billing.login(pool, login_id, pw)
    ss.clear()
    ss["auth"] = {"kind": "tenant", "username": login_id.strip().lower(), **a}


def _forgot_tab(S, pool):
    ss = st.session_state
    chans = []
    if notify.email_ready(S):
        chans.append(("email", "📧 Email par OTP"))
    if notify.whatsapp_otp_ready(S):
        chans.append(("whatsapp", "📲 WhatsApp par OTP"))
    chans.append(("admin", "☎️ SN Softech se reset karwayein"))
    if "fp_msg" in ss:
        k, t = ss.pop("fp_msg")
        getattr(st, k)(t)

    if not ss.get("fp_login"):
        with st.form("forgot_1"):
            lid = st.text_input("Username, mobile ya email", key="fp_id")
            ch = st.radio("OTP kaise chahiye?", [c for c, _ in chans], format_func=dict(chans).get, key="fp_ch")
            if st.form_submit_button("Aage badhein", type="primary", use_container_width=True):
                if not lid.strip():
                    st.error("Username, mobile ya email likhein.")
                    return
                try:
                    info, otp = billing.request_password_reset(pool, lid, ch)
                except BillingError as e:
                    st.error(e.message)
                    return
                generic = "Agar ye account mila to "
                if ch == "admin":
                    ss["fp_msg"] = ("success", generic + "aapki request SN Softech Solutions ko mil gayi hai. Hum jald hi "
                                    f"aapke registered mobile par sampark karenge. Turant madad: {S.get('SN_CONTACT', '+91 99931 99719')}")
                    st.rerun()
                if info.get("found") and not info.get("channel_ok"):
                    st.warning("Is account par " + ("email" if ch == "email" else "mobile") +
                               " darj nahi hai. 'SN Softech se reset karwayein' chunein.")
                    return
                if info.get("found"):
                    try:
                        if ch == "email":
                            notify.send_email_otp(S, info["email"], otp, info.get("username", ""))
                        else:
                            notify.send_whatsapp_otp(S, info["mobile"], otp)
                    except Exception as e:
                        st.error(f"OTP bhej nahi paye ({e}). 'SN Softech se reset karwayein' chunein.")
                        return
                    dest = notify.mask_email(info["email"]) if ch == "email" else notify.mask_mobile(info["mobile"])
                    ss["fp_msg"] = ("success", f"OTP {dest} par bhej diya gaya hai (10 minute tak chalega).")
                else:
                    ss["fp_msg"] = ("info", generic + "OTP bhej diya gaya hai.")
                ss["fp_login"] = lid.strip()
                st.rerun()
    else:
        st.caption(f"Account: **{ss['fp_login']}**")
        with st.form("forgot_2"):
            otp = st.text_input("OTP (6 ank)", max_chars=6)
            p1 = st.text_input("Naya password", type="password")
            p2 = st.text_input("Naya password dobara", type="password")
            if st.form_submit_button("Password badlein", type="primary", use_container_width=True):
                if p1 != p2:
                    st.error("Dono password alag hain.")
                else:
                    try:
                        billing.reset_password_with_otp(pool, ss["fp_login"], otp, p1)
                        ss.pop("fp_login", None)
                        ss["fp_msg"] = ("success", "✅ Password badal gaya. Ab 'Sign in' tab se login karein.")
                        st.rerun()
                    except BillingError as e:
                        extra = f" ({e.detail} koshish bachi)" if e.code == "RESET_WRONG_OTP" and e.detail else ""
                        st.error(e.message + extra)
        if st.button("↩️ Naya OTP / doosra account"):
            ss.pop("fp_login", None)
            st.rerun()


def login_page(S, pool):
    """Sign in / Sign up / Forgot password / SN Admin. Sets st.session_state['auth'] and reruns on success."""
    brand_header("Sign in karein ya naya account banayein")
    ss = st.session_state
    ps = billing.public_settings(pool)
    names = ["🔐 Sign in"] + (["📝 Sign up (naya account)"] if ps.get("signup_enabled") else []) + \
            ["🔑 Password bhool gaye", "🛡️ SN Admin"]
    tabs = dict(zip(names, st.tabs(names)))

    with tabs["🔐 Sign in"]:
        with st.form("login_tenant"):
            u = st.text_input("Username ya mobile number")
            p = st.text_input("Password", type="password")
            if st.form_submit_button("Sign in", type="primary", use_container_width=True):
                try:
                    _sign_in(pool, ss, u, p)
                    st.rerun()
                except BillingError as e:
                    st.error(e.message)
        st.caption("Password yaad nahi? '🔑 Password bhool gaye' tab kholein.")

    if "📝 Sign up (naya account)" in tabs:
        with tabs["📝 Sign up (naya account)"]:
            st.success(f"🎁 Naye transporter ke liye **{ps['trial_days']} din ka FREE trial** - {ps['trial_lr']} LR tak. "
                       "Card / payment ki zaroorat nahi.")
            with st.form("signup"):
                comp = st.text_input("Transport company ka naam *")
                owner = st.text_input("Aapka naam *")
                c1, c2 = st.columns(2)
                mob = c1.text_input("Mobile number * (10 ank)", max_chars=13)
                em = c2.text_input("Email (password bhoolne par OTP ke liye)")
                un = st.text_input("Username * (login ke liye, bina space)")
                c1, c2 = st.columns(2)
                p1 = c1.text_input("Password * (kam se kam 6 akshar)", type="password")
                p2 = c2.text_input("Password dobara *", type="password")
                agree = st.checkbox("Main SN Softech Solutions ki subscription sharton se sahmat hoon "
                                    "(trial ke baad aage chalane ke liye plan lena hoga).")
                if st.form_submit_button("Account banayein", type="primary", use_container_width=True):
                    if not (comp.strip() and owner.strip() and mob.strip() and un.strip()):
                        st.error("* wale sab khaane bharein.")
                    elif p1 != p2:
                        st.error("Dono password alag hain.")
                    elif not agree:
                        st.error("Sharton se sahmati par tick karein.")
                    else:
                        try:
                            r = billing.signup(pool, comp, owner, mob, em, un, p1)
                            _sign_in(pool, ss, un, p1)
                            ss["welcome"] = (f"🎉 Swagat hai {owner.strip()}! Aapka {r['trial_days']} din ka free trial "
                                             f"({r['trial_lr']} LR) shuru ho gaya. Pehle 'Company Details' bhar lein.")
                            st.rerun()
                        except BillingError as e:
                            st.error(e.message)

    with tabs["🔑 Password bhool gaye"]:
        _forgot_tab(S, pool)

    with tabs["🛡️ SN Admin"]:
        with st.form("login_admin"):
            u = st.text_input("Admin username")
            p = st.text_input("Admin password", type="password")
            if st.form_submit_button("Admin login", use_container_width=True):
                fails = ss.get("_admin_fails", 0)
                if fails >= 5:
                    st.error("Bahut baar galat password. App ko refresh karke baad mein koshish karein.")
                elif _admin_ok(S, u, p):
                    ss.clear()
                    ss["auth"] = {"kind": "admin", "username": u.strip().lower()}
                    st.rerun()
                else:
                    ss["_admin_fails"] = fails + 1
                    time.sleep(1.5)
                    st.error("Admin username ya password galat hai.")
    st.caption(contact_line(S))


def change_password_box(ts, auth):
    """Sidebar: apna password badlein."""
    with st.expander("🔑 Password badlein"):
        with st.form("chg_pw"):
            old = st.text_input("Purana password", type="password")
            p1 = st.text_input("Naya password", type="password")
            p2 = st.text_input("Naya password dobara", type="password")
            if st.form_submit_button("Badlein"):
                if p1 != p2:
                    st.error("Dono naye password alag hain.")
                else:
                    try:
                        ts.change_password(auth["user_id"], auth["username"], old, p1)
                        st.success("Password badal gaya.")
                    except BillingError as e:
                        st.error("Purana password galat hai." if e.code == "LOGIN_FAILED" else e.message)


# --------------------------------------------------------------------------
# Alerts + blocked screen (used on the LR pages)
# --------------------------------------------------------------------------
BLOCK_TEXT = {
    "QUOTA_EXCEEDED": "Is billing cycle ki LR limit poori ho gayi hai.",
    "SUBSCRIPTION_EXPIRED": "Aapki subscription ki tareekh khatam ho gayi hai.",
    "SUBSCRIPTION_INACTIVE": "Aapki subscription SN Softech Solutions ne abhi band (suspend) ki hai.",
    "TENANT_INACTIVE": "Ye account band hai.",
    "NO_SUBSCRIPTION": "Is account par koi subscription nahi hai.",
}


def usage_banner(sub):
    if not sub or not sub.get("has_subscription"):
        return
    pct, rem = float(sub["usage_pct"]), sub["remaining"]
    days = sub["days_left"]
    if sub.get("blocked"):
        return
    if pct >= 90:
        st.error(f"⚠️ {pct:g}% LR use ho chuke hain - sirf {rem} LR bache hain. Abhi upgrade karein taaki kaam na ruke.")
    elif pct >= 80:
        st.warning(f"🔔 {pct:g}% LR use ho chuke hain ({rem} bache). Upgrade par vichar karein.")
    if sub.get("plan_code") == "TRIAL":
        st.info(f"🎁 FREE trial · Trial khatam: {_d(sub['cycle_end'])} ({days} din bache) · "
                f"{rem} LR bache. Aage chalane ke liye 'Subscription' se plan kharidein.")
    elif days <= 7 and not sub.get("prepaid_cycles"):
        st.warning(f"📅 Subscription {_d(sub['expiry_date'])} tak hai ({days} din bache). Samay par renew karein.")


def toast_alert(level):
    if level:
        st.toast({80: "🔔 80% LR quota use ho gaya", 90: "⚠️ 90% LR quota use ho gaya",
                  100: "⛔ LR quota poora ho gaya"}.get(int(level), ""))


def blocked_screen(sub, S, go_sub_cb):
    brand_header("Subscription renewal")
    reason = sub.get("block_reason")
    trial = sub.get("plan_code") == "TRIAL"
    if trial and reason in ("SUBSCRIPTION_EXPIRED", "QUOTA_EXCEEDED"):
        st.error("⛔ Aapka FREE trial poora ho gaya. LR banana jaari rakhne ke liye plan kharidein.")
    else:
        st.error("⛔ Naya LR abhi nahi ban sakta. " + BLOCK_TEXT.get(reason, ""))
    if sub.get("has_subscription"):
        progress_bar(sub["usage_pct"], sub["lr_used"], sub["total_allowance"])
        c1, c2, c3 = st.columns(3)
        c1.metric("Plan", f"{sub['plan_name']}")
        c2.metric("LR used", f"{sub['lr_used']} / {sub['total_allowance']}")
        c3.metric("Valid till", _d(sub["expiry_date"]))
    st.info("Purane saare LR 'Saved LR' mein surakshit hain - aap unhe dekh, print aur Excel mein nikaal sakte hain.")
    if reason in ("QUOTA_EXCEEDED", "SUBSCRIPTION_EXPIRED"):
        a, b = st.columns(2)
        a.button("🛒 Plan kharidein" if trial else "🔄 Renew karein", type="primary", use_container_width=True,
                 on_click=go_sub_cb, args=("renewal",))
        if reason == "QUOTA_EXCEEDED" and not trial:
            b.button("⬆️ Bada plan lein (Upgrade)", use_container_width=True, on_click=go_sub_cb, args=("upgrade",))
    st.caption(contact_line(S))


# --------------------------------------------------------------------------
# Subscription dashboard + payments (customer)
# --------------------------------------------------------------------------
def _check_open_razorpay(ts, S, force=False):
    """Re-verify unpaid online payments with Razorpay (server-to-server)."""
    gw = gateway(S)
    if not gw:
        return None
    ss = st.session_state
    if not force and time.time() - ss.get("_rzp_checked", 0) < 45:
        return None
    ss["_rzp_checked"] = time.time()
    out = None
    for p in ts.payments(10):
        if p["method"] != "razorpay" or p["status"] != "created" or not p["gateway_order_id"]:
            continue
        try:
            v = payments.verify_payment_link(gw, p["gateway_order_id"], p["txn_ref"], p["amount_paise"])
        except Exception as e:
            out = ("warning", f"Payment status abhi nahi mil paya: {e}")
            continue
        if v["paid"]:
            billing.confirm_gateway_payment(ts.pool, p["txn_ref"], p["gateway_order_id"], v["payment_id"],
                                            v["amount_paise"], v["raw"])
            out = ("success", f"✅ Payment {p['txn_ref']} safal - subscription update ho gayi.")
        elif v["status"] in ("expired", "cancelled"):
            ts.mark_failed(p["txn_ref"], f"Razorpay link {v['status']}")
            out = ("warning", f"Payment {p['txn_ref']} ka link {v['status']} ho gaya. Dobara payment karein.")
    return out


def _start_payment(ts, S, plan_code, purpose, method, tenant_name):
    ss = st.session_state
    try:
        x = ts.create_payment(plan_code, purpose, method)
        if method == "razorpay":
            gw = gateway(S)
            cb = str(S.get("APP_URL", "")).strip().rstrip("/")
            link = gw.create_link(x["amount_paise"], x["txn_ref"],
                                  f"{BRAND} - {x['plan_name']} ({'Upgrade' if purpose == 'upgrade' else 'Renewal'})",
                                  tenant_name, (cb + "/") if cb else None)
            ts.set_gateway_order(x["txn_ref"], link["order_id"])
            ss["pay_link"] = {"txn_ref": x["txn_ref"], "url": link["url"]}
        ss["pay_msg"] = ("success", f"Payment request {x['txn_ref']} bana: {rupees(x['amount_paise'])}. Neeche diye tareeke se payment karein.")
    except BillingError as e:
        ss["pay_msg"] = ("error", e.message)
    except payments.GatewayError as e:
        ts.mark_failed(x["txn_ref"], str(e)) if "x" in locals() else None
        ss["pay_msg"] = ("error", f"Online payment shuru nahi hua: {e}")


def subscription_page(ts, sub, S, tenant, qr_png):
    ss = st.session_state
    brand_header("Subscription & LR usage")
    msg = _check_open_razorpay(ts, S)
    if msg:
        getattr(st, msg[0])(msg[1])
        sub = ts.state()
    if not sub.get("has_subscription"):
        st.error(BLOCK_TEXT["NO_SUBSCRIPTION"]); st.caption(contact_line(S)); return

    if sub["blocked"]:
        st.error("⛔ " + BLOCK_TEXT.get(sub["block_reason"], sub["block_reason"]) + " Naya LR band hai - neeche renew / upgrade karein.")
    else:
        usage_banner(sub)

    progress_bar(sub["usage_pct"], sub["lr_used"], sub["total_allowance"])
    c = st.columns(3)
    c[0].metric("Current plan", sub["plan_name"])
    c[1].metric("Subscription amount", "FREE trial" if sub["price_paise"] == 0 else rupees(sub["price_paise"]) + " / month")
    c[2].metric("Monthly LR allowance", f"{sub['total_allowance']:,}",
                help=(f"Plan {sub['lr_limit']} + complimentary {sub['bonus_lr']}" if sub["bonus_lr"] else None))
    c = st.columns(3)
    c[0].metric("LR generated (this cycle)", f"{sub['lr_used']:,}")
    c[1].metric("Remaining LR", f"{sub['remaining']:,}")
    c[2].metric("Usage", f"{float(sub['usage_pct']):g}%")
    c = st.columns(3)
    if sub.get("plan_code") == "TRIAL":
        c[0].metric("Trial shuru", _d(sub["cycle_start"]))
        c[1].metric("Trial ka aakhri din", _d(sub["expiry_date"]), help="Is tareekh tak naya LR bana sakte hain.")
        c[2].metric("Trial khatam", _d(sub["cycle_end"]),
                    help="Is din se naya LR band. Aage chalane ke liye plan kharidein - purana data surakshit rahega.")
    else:
        c[0].metric("Subscription start", _d(sub["cycle_start"]))
        c[1].metric("Expiry date", _d(sub["expiry_date"]), help="Is tareekh tak naya LR bana sakte hain.")
        c[2].metric("Next quota reset", _d(sub["next_reset_date"]),
                    help="Quota sirf safal renewal/payment ke baad reset hota hai, sirf mahina badalne se nahi. Bache LR aage nahi judte.")
    if sub["prepaid_cycles"]:
        st.success(f"✅ Agle cycle ka renewal ho chuka hai ({sub['next_plan_name']}). {_d(sub['next_reset_date'])} ko quota naya ho jaayega.")

    st.divider()
    st.subheader("Renew / Upgrade")
    plans = ts.plans()
    methods = []
    if gateway(S):
        methods.append(("razorpay", "💳 Online (UPI / Card / Netbanking) - turant chalu"))
    if S.get("SN_UPI_ID"):
        methods.append(("upi_manual", "📱 UPI se bhejein + UTR daalein (SN Admin verify karega)"))
    if S.get("SN_BANK_DETAILS"):
        methods.append(("bank_manual", "🏦 Bank transfer + UTR (SN Admin verify karega)"))
    if not methods:
        st.info("Online payment abhi set nahi hai. Renew ke liye SN Softech Solutions se sampark karein. " + contact_line(S))
    else:
        default_kind = ss.pop("sub_intent", None)
        trial = sub["price_paise"] == 0
        can_upgrade = not trial and not sub["expired"] and sub["status"] == "active" and not sub["prepaid_cycles"]
        kinds = ["renewal"] + (["upgrade"] if can_upgrade else [])
        kind = st.radio("Kya karna hai?", kinds, horizontal=True, key="pay_kind",
                        index=kinds.index(default_kind) if default_kind in kinds else 0,
                        format_func=lambda k: {"renewal": "🛒 Plan kharidein" if trial else "🔄 Renew (agla mahina)",
                                               "upgrade": "⬆️ Upgrade (abhi)"}[k])
        if kind == "upgrade":
            options = [p for p in plans if p["price_paise"] > sub["price_paise"]]
        else:
            options = plans
        if not options:
            st.info("Aap sabse bade plan par hain.")
        else:
            def label(p):
                if kind == "upgrade":
                    return (f"{p['name']} - {p['lr_limit']:,} LR/month · abhi dena hoga "
                            f"{rupees(p['price_paise'] - sub['price_paise'])} (fark)")
                return f"{p['name']} - {rupees(p['price_paise'])}/month · {p['lr_limit']:,} LR"
            codes = [p["code"] for p in options]
            cur = codes.index(sub["plan_code"]) if sub["plan_code"] in codes else 0
            pick = st.selectbox("Plan chunein", range(len(options)), index=cur, format_func=lambda i: label(options[i]),
                                key="pay_plan")
            plan = options[pick]
            if kind == "upgrade":
                st.caption(f"Upgrade turant lagu hoga: limit {plan['lr_limit']:,} ho jaayegi, is cycle ke "
                           f"{sub['lr_used']} LR count rahenge, billing tareekh ({_d(sub['next_reset_date'])}) wahi rahegi. "
                           f"Agla renewal {rupees(plan['price_paise'])} par.")
            elif trial or sub["expired"] or sub["block_reason"] == "QUOTA_EXCEEDED":
                st.caption("Payment safal hote hi naya cycle aaj se shuru hoga aur poora quota mil jaayega.")
            else:
                st.caption(f"Abhi ka cycle chalta rahega; naya cycle {_d(sub['next_reset_date'])} se shuru hoga. "
                           "Bache hue LR aage nahi judte. Chhota plan bhi yahan se chun sakte hain (agle cycle se lagu).")
            m = st.radio("Payment ka tareeka", [k for k, _ in methods], format_func=dict(methods).get, key="pay_method")
            st.button(f"Payment shuru karein ({rupees((plan['price_paise'] - sub['price_paise']) if kind == 'upgrade' else plan['price_paise'])})",
                      type="primary", use_container_width=True, on_click=_start_payment,
                      args=(ts, S, plan["code"], kind, m, tenant.get("name", "")))
    if "pay_msg" in ss:
        k, t = ss.pop("pay_msg")
        getattr(st, k)(t)

    # ---- open payment: how to pay ----
    pays = ts.payments(50)
    open_p = next((p for p in pays if p["status"] in ("created", "pending_verification")), None)
    if open_p:
        st.markdown(f"#### Payment {open_p['txn_ref']} · {rupees(open_p['amount_paise'])} · {open_p['plan_name']}")
        if open_p["status"] == "pending_verification":
            st.info(f"UTR {open_p['utr']} mil gaya. SN Admin verify karte hi subscription chalu ho jaayegi.")
        elif open_p["method"] == "razorpay":
            link = ss.get("pay_link") if ss.get("pay_link", {}).get("txn_ref") == open_p["txn_ref"] else None
            if link:
                st.link_button("💳 Abhi payment karein (Razorpay)", link["url"], type="primary", use_container_width=True)
            st.caption("Payment ke baad yahan wapas aakar 'Payment status check karein' dabayein. "
                       "Subscription tabhi chalu hoti hai jab Razorpay se payment confirm ho.")
            if st.button("🔁 Payment status check karein", use_container_width=True):
                r = _check_open_razorpay(ts, S, force=True)
                ss["pay_msg"] = r or ("info", "Payment abhi tak nahi mila. Payment pura hone par dobara check karein.")
                st.rerun()
        else:
            if open_p["method"] == "upi_manual" and S.get("SN_UPI_ID"):
                uri = payments.upi_uri(S["SN_UPI_ID"], S.get("SN_UPI_NAME", "SN Softech Solutions"),
                                       open_p["amount_paise"], open_p["txn_ref"])
                q1, q2 = st.columns([1, 2])
                try:
                    q1.image(qr_png(uri, box=6, border=2), caption="Kisi bhi UPI app se scan karein")
                except Exception:
                    pass
                q2.markdown(f"**UPI ID:** `{S['SN_UPI_ID']}`  \n**Amount:** {rupees(open_p['amount_paise'])}  \n"
                            f"**Note mein likhein:** {open_p['txn_ref']}")
                q2.link_button("📱 UPI app mein kholein (mobile)", uri)
            elif open_p["method"] == "bank_manual":
                st.text(str(S.get("SN_BANK_DETAILS", "")))
            with st.form("utr_form"):
                utr = st.text_input("Payment ke baad UTR / Reference number daalein")
                if st.form_submit_button("UTR bhejein", type="primary"):
                    try:
                        ts.submit_utr(open_p["txn_ref"], utr)
                        ss["pay_msg"] = ("success", "UTR mil gaya. SN Admin verify karte hi subscription chalu ho jaayegi.")
                        st.rerun()
                    except BillingError as e:
                        st.error(e.message)

    # ---- auto renewal preference ----
    st.divider()
    ar = st.toggle("🔁 Auto-renew reminder (expiry se pehle renewal yaad dilayein / auto-debit taiyaar hone par apne aap)",
                   value=bool(sub["auto_renew"]), key="auto_renew_t")
    if ar != bool(sub["auto_renew"]):
        ts.set_auto_renew(ar)
        st.rerun()

    # ---- history ----
    st.subheader("Payment history")
    if not pays:
        st.caption("Abhi koi payment nahi.")
    else:
        df = pd.DataFrame([{"Ref": p["txn_ref"], "Date": _dt(p["created_at"]), "Plan": p["plan_name"],
                            "Type": "Upgrade" if p["purpose"] == "upgrade" else "Renewal",
                            "Amount": rupees(p["amount_paise"]), "Method": p["method"],
                            "Status": p["status"], "UTR / Payment ID": p["utr"] or p["gateway_payment_id"] or "",
                            "Invoice": p["invoice_no"] or ""} for p in pays])
        st.dataframe(df, use_container_width=True, hide_index=True)
        paid = [p for p in pays if p["invoice_no"]]
        if paid:
            i = st.selectbox("Receipt / invoice download", range(len(paid)), key="inv_pick",
                             format_func=lambda i: f"{paid[i]['invoice_no']} · {rupees(paid[i]['amount_paise'])}")
            full = ts.payment(paid[i]["txn_ref"])
            pdf = invoice.build_invoice_pdf(full, tenant, seller(S))
            st.download_button("🧾 Invoice PDF", pdf, file_name=paid[i]["invoice_no"].replace("/", "-") + ".pdf",
                               mime="application/pdf")
    with st.expander("Subscription history"):
        h = ts.history(100)
        st.dataframe(pd.DataFrame([{"When": _dt(x["created_at"]), "Event": x["event"],
                                    "Details": str(x["details"]), "By": x["actor"]} for x in h]),
                     use_container_width=True, hide_index=True)
    st.caption(contact_line(S))


# --------------------------------------------------------------------------
# Payment callback (Razorpay redirect) - customer may not be logged in here
# --------------------------------------------------------------------------
def payment_callback_page(S, pool):
    brand_header("Payment status")
    q = {k: str(v) for k, v in st.query_params.items()}
    gw = gateway(S)
    if not gw:
        st.error("Online payment set nahi hai."); return
    if not payments.verify_callback_signature(q, S["RAZORPAY_KEY_SECRET"]):
        st.error("Payment ki jaankari sahi nahi lagi. Paisa kata ho to login karke 'Payment status check karein' dabayein.")
        return
    ref, link = q["razorpay_payment_link_reference_id"], q["razorpay_payment_link_id"]
    try:
        v = payments.verify_payment_link(gw, link, ref)          # server-to-server confirmation
        if v["paid"]:
            r = billing.confirm_gateway_payment(pool, ref, link, v["payment_id"], v["amount_paise"], v["raw"])
            if r["status"] == "success":
                st.success(f"✅ Payment safal! Ref {ref}. Subscription update ho gayi.")
            else:
                st.warning(f"Payment mila (Ref {ref}), SN Admin ise check karke lagayenge.")
        else:
            st.warning(f"Payment abhi poora nahi hua ({v['status']}). Login karke dobara koshish karein.")
    except BillingError as e:
        st.error(e.message)
    except Exception as e:
        st.error(f"Payment check nahi ho paya: {e}. Login karke 'Payment status check karein' dabayein.")
    base = str(S.get("APP_URL", "")).strip().rstrip("/")
    if base:
        st.link_button("Login / App kholein", base + "/")
    st.caption(contact_line(S))


# --------------------------------------------------------------------------
# SN Super Admin panel
# --------------------------------------------------------------------------
def _run(fn, ok_msg):
    try:
        fn()
        st.session_state["adm_msg"] = ("success", ok_msg)
    except BillingError as e:
        st.session_state["adm_msg"] = ("error", e.message + (f" ({e.detail})" if e.detail else ""))
    except Exception as e:
        st.session_state["adm_msg"] = ("error", f"Error: {e}")


def admin_panel(adm, S, logout_cb):
    brand_header("SN Super Admin panel")
    st.sidebar.button("🚪 Logout", on_click=logout_cb, use_container_width=True)
    if "adm_msg" in st.session_state:
        k, t = st.session_state.pop("adm_msg")
        getattr(st, k)(t)
    try:
        rows = adm.tenants_overview()
    except BillingError as e:
        st.error(f"Admin database connection: {e.message}. ADMIN_DATABASE_URL (vlr_admin) secrets mein dekhein.")
        return
    tabs = st.tabs(["📊 Tenants", "🛠️ Manage tenant", "💰 Payments", "📦 Plans", "➕ New tenant", "📜 Audit log"])

    with tabs[0]:
        act = [r for r in rows if r["is_active"]]
        blocked = [r for r in act if r["status"] != "active" or r["expired"] or (r["remaining"] == 0)]
        pend = sum(int(r["pending_payments"] or 0) for r in rows)
        mrr = sum(int(r["price_paise"] or 0) for r in act if r["status"] == "active" and not r["expired"])
        c = st.columns(4)
        c[0].metric("Active tenants", len(act)); c[1].metric("Blocked now", len(blocked))
        c[2].metric("Payments to verify", pend); c[3].metric("Active monthly value", rupees(mrr))
        resets = adm.reset_requests()
        if resets:
            st.warning(f"🔑 {len(resets)} customer ne password reset maanga hai. Unhe phone karke 'Manage tenant' "
                       "se naya password set karein, phir 'Ho gaya' dabayein.")
            for r in resets:
                c1, c2 = st.columns([5, 1])
                c1.write(f"**{r['tenant_code']}** {r['tenant_name']} · user **{r['username']}** "
                         f"({r['full_name'] or '-'}) · 📞 {r['mobile'] or '-'} · {r['email'] or ''} · {_dt(r['created_at'])}")
                if c2.button("Ho gaya", key=f"rs_{r['id']}"):
                    _run(lambda: adm.close_reset(r["id"]), "Reset request band ki."); st.rerun()
        df = pd.DataFrame([{"Code": r["code"], "Name": r["name"], "Login": "✅" if r["is_active"] else "⛔",
                            "Plan": r["plan_code"], "Status": ("expired" if r["expired"] else r["status"]),
                            "Used": r["lr_used"], "Allowance": r["allowance"], "Remaining": r["remaining"],
                            "Usage %": float(r["usage_pct"] or 0), "Start": _d(r["cycle_start"]),
                            "Renewal": _d(r["cycle_end"]), "Prepaid": r["prepaid_cycles"],
                            "Total final LR": r["total_final_lr"], "Pending pay": r["pending_payments"],
                            "Users": r["users"]} for r in rows])
        st.dataframe(df, use_container_width=True, hide_index=True,
                     column_config={"Usage %": st.column_config.ProgressColumn("Usage %", min_value=0, max_value=100,
                                                                               format="%.0f%%")})
        if not df.empty:
            st.download_button("⬇️ Tenants CSV", df.to_csv(index=False).encode("utf-8-sig"), "tenants.csv", "text/csv")

    with tabs[1]:
        if not rows:
            st.info("Abhi koi tenant nahi. 'New tenant' tab se banayein.")
        else:
            i = st.selectbox("Tenant", range(len(rows)), key="adm_t",
                             format_func=lambda i: f"{rows[i]['code']} · {rows[i]['name']}")
            r = rows[i]; tid = r["id"]
            if r["allowance"] is not None:
                progress_bar(float(r["usage_pct"] or 0), r["lr_used"], r["allowance"])
                st.caption(f"Plan {r['plan_code']} · {rupees(r['price_paise'])} · cycle {_d(r['cycle_start'])} → "
                           f"{_d(r['cycle_end'])} · status {r['status']}{' (EXPIRED)' if r['expired'] else ''}"
                           f"{' · custom limit ' + str(r['custom_lr_limit']) if r['custom_lr_limit'] else ''}"
                           f"{' · next cycle prepaid' if r['prepaid_cycles'] else ''}")
            plan_codes = [p["code"] for p in adm.plans(include_inactive=False)]
            a, b = st.columns(2)
            with a.form(f"assign_{tid}"):
                st.markdown("**Assign plan**")
                pc = st.selectbox("Plan", plan_codes)
                nc = st.checkbox("Naya cycle aaj se shuru karein (quota reset)")
                rs = st.text_input("Reason", key="r_assign")
                if st.form_submit_button("Assign"):
                    _run(lambda: adm.assign_plan(tid, pc, nc, rs), f"Plan {pc} assign ho gaya."); st.rerun()
            with b.form(f"status_{tid}"):
                st.markdown("**Activate / deactivate subscription**")
                stt = st.radio("Status", ["active", "suspended"], horizontal=True,
                               index=0 if r["status"] == "active" else 1)
                rs = st.text_input("Reason", key="r_status")
                if st.form_submit_button("Save status"):
                    _run(lambda: adm.set_subscription_status(tid, stt, rs), "Status badal diya."); st.rerun()
            a, b = st.columns(2)
            with a.form(f"limit_{tid}"):
                st.markdown("**Change LR limit** (khaali = plan ki limit)")
                lim = st.text_input("Custom monthly LR limit", value=str(r["custom_lr_limit"] or ""))
                rs = st.text_input("Reason", key="r_limit")
                if st.form_submit_button("Save limit"):
                    _run(lambda: adm.set_lr_limit(tid, int(lim) if lim.strip() else None, rs), "LR limit badal di."); st.rerun()
            with b.form(f"extend_{tid}"):
                st.markdown("**Extend expiry** (renewal date)")
                cur_end = r["cycle_end"] or dt.date.today()
                nd = st.date_input("Naya renewal date", value=cur_end + dt.timedelta(days=7))
                rs = st.text_input("Reason", key="r_extend")
                if st.form_submit_button("Extend"):
                    _run(lambda: adm.extend_expiry(tid, nd, rs), f"Renewal date {_d(nd)} ho gayi."); st.rerun()
            a, b = st.columns(2)
            with a.form(f"adj_{tid}"):
                st.markdown("**Complimentary quota adjustment** (sirf is cycle ke liye, audit log mein)")
                dl = st.number_input("LR + / -", value=50, step=10)
                rs = st.text_input("Reason (zaroori)", key="r_adj")
                if st.form_submit_button("Apply"):
                    _run(lambda: adm.adjust_quota(tid, int(dl), rs), f"{int(dl):+d} LR adjust ho gaye."); st.rerun()
            with b.form(f"cash_{tid}"):
                st.markdown("**Record cash / bank payment received**")
                pc2 = st.selectbox("Plan ", plan_codes)
                pu = st.radio("Type", ["renewal", "upgrade"], horizontal=True)
                me = st.selectbox("Method", ["cash", "bank_manual", "upi_manual"])
                ref = st.text_input("Receipt / UTR no.")
                if st.form_submit_button("Record & activate"):
                    _run(lambda: adm.record_payment(tid, pc2, pu, me, ref), "Payment record ho gaya aur subscription update ho gayi."); st.rerun()
            a, b = st.columns(2)
            with a.form(f"login_{tid}"):
                st.markdown("**Tenant login on/off**")
                on = st.radio("Login", ["on", "off"], horizontal=True, index=0 if r["is_active"] else 1)
                rs = st.text_input("Reason", key="r_login")
                if st.form_submit_button("Save"):
                    _run(lambda: adm.set_tenant_active(tid, on == "on", rs), "Tenant login badal diya."); st.rerun()
            with b.form(f"pw_{tid}"):
                st.markdown(f"**Password reset / new user** (users: {r['users']})")
                un = st.text_input("Username")
                pw = st.text_input("Naya password", type="password")
                new = st.checkbox("Ye naya user hai")
                if st.form_submit_button("Save user"):
                    if len(pw) < 6:
                        st.session_state["adm_msg"] = ("error", "Password kam se kam 6 akshar.")
                    else:
                        _run((lambda: adm.add_user(tid, un, pw)) if new else (lambda: adm.set_password(un, pw)),
                             "User save ho gaya.")
                    st.rerun()
            st.markdown("**Users**")
            st.dataframe(pd.DataFrame([{"Username": x["username"], "Naam": x["full_name"], "Mobile": x["mobile"],
                                        "Email": x["email"], "Active": x["is_active"], "Last login": _dt(x["last_login"])}
                                       for x in adm.users(tid)]), use_container_width=True, hide_index=True)
            with st.form(f"contact_{tid}"):
                st.markdown("**User ka naam / mobile / email badlein** (password bhoolne par OTP isi par jaata hai)")
                c1, c2, c3, c4 = st.columns(4)
                cu = c1.text_input("Username ")
                cn = c2.text_input("Naam")
                cm = c3.text_input("Mobile")
                ce = c4.text_input("Email")
                if st.form_submit_button("Save contact"):
                    _run(lambda: adm.set_user_contact(cu, cn, cm, ce), "Contact save ho gaya."); st.rerun()
            st.markdown("**Tenant-wise LR usage (har cycle)**")
            u = adm.usage_by_cycle(tid)
            st.dataframe(pd.DataFrame([{"Cycle": x["cycle_no"], "Start": _d(x["cycle_start"]), "LR counted": x["lr_counted"],
                                        "First LR": _dt(x["first_lr"]), "Last LR": _dt(x["last_lr"])} for x in u]),
                         use_container_width=True, hide_index=True)
            st.markdown("**History**")
            st.dataframe(pd.DataFrame([{"When": _dt(x["created_at"]), "Event": x["event"], "Details": str(x["details"]),
                                        "By": x["actor"]} for x in adm.history(tid, 200)]),
                         use_container_width=True, hide_index=True)

    with tabs[2]:
        pend = adm.payments(status="pending_verification")
        st.markdown(f"**Verify manual payments ({len(pend)})**")
        for p in pend:
            with st.container(border=True):
                st.write(f"**{p['txn_ref']}** · {p['tenant_code']} {p['tenant_name']} · {p['plan_code']} {p['purpose']} · "
                         f"**{rupees(p['amount_paise'])}** · {p['method']} · UTR **{p['utr']}** · {_dt(p['created_at'])}")
                c1, c2, c3 = st.columns([2, 1, 1])
                note = c1.text_input("Note / reason", key=f"n_{p['txn_ref']}")
                if c2.button("✅ Approve", key=f"ap_{p['txn_ref']}", type="primary"):
                    _run(lambda: adm.approve_payment(p["txn_ref"], note), f"{p['txn_ref']} approve - subscription chalu."); st.rerun()
                if c3.button("❌ Reject", key=f"rj_{p['txn_ref']}"):
                    _run(lambda: adm.reject_payment(p["txn_ref"], note), f"{p['txn_ref']} reject."); st.rerun()
        review = adm.payments(status="needs_review")
        if review:
            st.warning(f"{len(review)} payment 'needs_review' mein hain (subscription badalne ke baad confirm hue). "
                       "Inhe 'Manage tenant' se manually lagayein ya refund karein.")
            st.dataframe(pd.DataFrame(review), use_container_width=True, hide_index=True)
        st.markdown("**All payments**")
        allp = adm.payments(limit=1000)
        df = pd.DataFrame([{"Ref": p["txn_ref"], "Date": _dt(p["created_at"]), "Tenant": p["tenant_code"],
                            "Plan": p["plan_code"], "Type": p["purpose"], "Amount": rupees(p["amount_paise"]),
                            "Method": p["method"], "Status": p["status"],
                            "UTR / Payment ID": p["utr"] or p["gateway_payment_id"] or "",
                            "Verified by": p["verified_by"] or "", "Invoice": p["invoice_no"] or "",
                            "Failure": p["failure_reason"] or ""} for p in allp])
        st.dataframe(df, use_container_width=True, hide_index=True)
        if not df.empty:
            st.download_button("⬇️ Payments CSV", df.to_csv(index=False).encode("utf-8-sig"), "payments.csv", "text/csv")
        inv = [p for p in allp if p["invoice_no"]]
        if inv:
            j = st.selectbox("Invoice", range(len(inv)), key="adm_inv",
                             format_func=lambda j: f"{inv[j]['invoice_no']} · {inv[j]['tenant_code']} · {rupees(inv[j]['amount_paise'])}")
            full = adm.payment(inv[j]["txn_ref"])
            ten = next((r for r in rows if r["code"] == inv[j]["tenant_code"]), {})
            st.download_button("🧾 Invoice PDF", invoice.build_invoice_pdf(full, {"name": ten.get("name"), "code": ten.get("code"), "settings": {}}, seller(S)),
                               file_name=inv[j]["invoice_no"].replace("/", "-") + ".pdf", mime="application/pdf")

    with tabs[3]:
        pl = adm.plans()
        st.dataframe(pd.DataFrame([{"Code": p["code"], "Name": p["name"], "Price": rupees(p["price_paise"]),
                                    "LR limit": p["lr_limit"], "Active": p["is_active"], "Order": p["sort_order"]} for p in pl]),
                     use_container_width=True, hide_index=True)
        st.caption("Price/limit badalne par chalu cycle wahi rehta hai; naya price/limit agle renewal se lagta hai.")
        with st.form("plan_form"):
            codes = ["(naya plan)"] + [p["code"] for p in pl if p["code"] != "TRIAL"]
            sel = st.selectbox("Plan", codes)
            base = next((p for p in pl if p["code"] == sel), None)
            code = st.text_input("Code (A-Z, 0-9)", value=base["code"] if base else "")
            name = st.text_input("Naam", value=base["name"] if base else "")
            price = st.number_input("Price ₹ / month", min_value=1, value=int(base["price_paise"] / 100) if base else 500)
            lim = st.number_input("LR limit / month", min_value=1, value=int(base["lr_limit"]) if base else 750)
            act = st.checkbox("Active (customer ko dikhe)", value=base["is_active"] if base else True)
            so = st.number_input("Order", value=int(base["sort_order"]) if base else len(pl) + 1)
            if st.form_submit_button("Save plan", type="primary"):
                _run(lambda: adm.upsert_plan(code.strip().upper(), name.strip(), price, lim, act, so), "Plan save ho gaya.")
                st.rerun()

        st.markdown("#### Sign up & free trial")
        cfgs = adm.app_settings()
        with st.form("signup_cfg"):
            en = st.checkbox("Naye transporter khud Sign up kar sakein", value=cfgs.get("signup_enabled", "true") == "true")
            c1, c2 = st.columns(2)
            td = c1.number_input("Free trial - din", min_value=1, max_value=60, value=int(cfgs.get("trial_days", 7)))
            tl = c2.number_input("Free trial - LR", min_value=1, max_value=2000, value=int(cfgs.get("trial_lr", 50)))
            if st.form_submit_button("Save sign up settings"):
                def _save():
                    adm.set_setting("signup_enabled", "true" if en else "false")
                    adm.set_setting("trial_days", int(td))
                    adm.set_setting("trial_lr", int(tl))
                _run(_save, "Sign up / trial settings save ho gayi (naye account par lagu).")
                st.rerun()

    with tabs[4]:
        with st.form("new_tenant"):
            code = st.text_input("Tenant code (jaise JBCC, bina space)")
            name = st.text_input("Transport company ka naam")
            un = st.text_input("Login username")
            pw = st.text_input("Password (min 6)", type="password")
            pc = st.selectbox("Plan", [p["code"] for p in adm.plans(include_inactive=False)])
            sd = st.date_input("Subscription start", value=dt.date.today())
            if st.form_submit_button("Create tenant", type="primary"):
                if len(pw) < 6 or not (code.strip() and name.strip() and un.strip()):
                    st.session_state["adm_msg"] = ("error", "Sab fields bharein, password kam se kam 6 akshar.")
                else:
                    _run(lambda: adm.create_tenant(code.strip(), name.strip(), un.strip(), pw, pc, sd),
                         f"Tenant {code} ban gaya. Username: {un}")
                st.rerun()

    with tabs[5]:
        st.markdown("**Complimentary quota adjustments**")
        st.dataframe(pd.DataFrame([{"When": _dt(x["created_at"]), "Tenant": x["tenant_code"], "Cycle": x["cycle_no"],
                                    "Delta": x["delta"], "Reason": x["reason"], "By": x["actor"]}
                                   for x in adm.quota_adjustments()]), use_container_width=True, hide_index=True)
        st.markdown("**All subscription events**")
        st.dataframe(pd.DataFrame([{"When": _dt(x["created_at"]), "Tenant": x["tenant_code"], "Event": x["event"],
                                    "Details": str(x["details"]), "By": x["actor"]} for x in adm.history(None, 500)]),
                     use_container_width=True, hide_index=True)
