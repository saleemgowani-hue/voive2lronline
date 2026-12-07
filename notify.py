"""SN Softech Solutions - Voice to LR: OTP bhejna (Email / WhatsApp)."""
import smtplib
import ssl
from email.message import EmailMessage

import requests

BRAND = "SN Softech Solutions – Voice to LR"


def email_ready(S):
    return bool(S.get("SMTP_HOST") and S.get("SMTP_USER") and S.get("SMTP_PASSWORD"))


def whatsapp_otp_ready(S):
    return bool(S.get("WA_TOKEN") and S.get("WA_PHONE_ID") and S.get("WA_OTP_TEMPLATE"))


def send_email_otp(S, to, otp, username=""):
    msg = EmailMessage()
    msg["Subject"] = f"{otp} - Voice to LR password reset OTP"
    msg["From"] = str(S.get("SMTP_FROM") or S["SMTP_USER"])
    msg["To"] = to
    msg.set_content(
        f"Namaste {username},\n\n"
        f"Aapka Voice to LR password reset OTP hai: {otp}\n"
        "Ye OTP 10 minute tak chalega. Kisi ko na batayein.\n\n"
        "Agar aapne password reset nahi maanga, to is email ko ignore karein.\n\n"
        f"{BRAND}\n{S.get('SN_CONTACT', '+91 99931 99719')}\n")
    host, port = str(S["SMTP_HOST"]), int(S.get("SMTP_PORT", 465))
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
            s.login(str(S["SMTP_USER"]), str(S["SMTP_PASSWORD"]))
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ctx)
            s.login(str(S["SMTP_USER"]), str(S["SMTP_PASSWORD"]))
            s.send_message(msg)


def send_whatsapp_otp(S, mobile10, otp):
    """Meta WhatsApp Cloud API 'Authentication' template (copy-code button)."""
    ver = S.get("WA_API_VERSION", "v21.0")
    url = f"https://graph.facebook.com/{ver}/{S['WA_PHONE_ID']}/messages"
    body = {"messaging_product": "whatsapp", "to": "91" + str(mobile10)[-10:], "type": "template",
            "template": {"name": S["WA_OTP_TEMPLATE"], "language": {"code": S.get("WA_OTP_LANG", "en")},
                         "components": [
                             {"type": "body", "parameters": [{"type": "text", "text": otp}]},
                             {"type": "button", "sub_type": "url", "index": "0",
                              "parameters": [{"type": "text", "text": otp}]}]}}
    r = requests.post(url, json=body, headers={"Authorization": "Bearer " + str(S["WA_TOKEN"])}, timeout=20)
    if r.status_code >= 400:
        raise RuntimeError(f"WhatsApp {r.status_code}: {r.text[:200]}")


def mask_email(e):
    if not e or "@" not in e:
        return ""
    a, b = e.split("@", 1)
    return (a[:2] + "***@" + b) if len(a) > 2 else ("***@" + b)


def mask_mobile(m):
    m = str(m or "")
    return ("XXXXXX" + m[-4:]) if len(m) >= 4 else ""
