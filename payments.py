"""SN Softech Solutions - Voice to LR
Payment gateway layer.

* Razorpay Payment Links (UPI, cards, netbanking, wallets) - verified
  server-to-server with Razorpay's API before any subscription is activated.
* Manual UPI / bank transfer - customer submits UTR, SN Admin approves.
* Webhook signature helper for a future always-on webhook endpoint.

A subscription is NEVER activated because the browser says "paid". The only
paths that activate are:
  1. verify_payment_link() -> Razorpay API says the link is paid with the
     exact amount and our reference -> billing.confirm_gateway_payment(), which
     re-checks link id + amount in the database.
  2. An SN Admin approving a manual payment (vlr_admin role only).
"""
import hashlib
import hmac
import time
import urllib.parse

import requests

API = "https://api.razorpay.com/v1"


class GatewayError(Exception):
    pass


class RazorpayGateway:
    def __init__(self, key_id, key_secret, timeout=20):
        if not (key_id and key_secret):
            raise GatewayError("Razorpay keys missing")
        self.key_id, self.key_secret, self.timeout = str(key_id), str(key_secret), timeout

    def _req(self, method, path, **kw):
        r = requests.request(method, API + path, auth=(self.key_id, self.key_secret), timeout=self.timeout, **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("description") or r.text
            except Exception:
                msg = r.text
            raise GatewayError(f"Razorpay {r.status_code}: {str(msg)[:200]}")
        return r.json()

    def create_link(self, amount_paise, txn_ref, description, customer_name, callback_url,
                    contact=None, valid_minutes=60 * 24):
        body = {
            "amount": int(amount_paise), "currency": "INR", "accept_partial": False,
            "reference_id": txn_ref, "description": description[:2048],
            "customer": {"name": customer_name[:100]}, "notify": {"sms": False, "email": False},
            "reminder_enable": False, "notes": {"txn_ref": txn_ref, "product": "SN Voice to LR"},
            "expire_by": int(time.time()) + valid_minutes * 60,
        }
        if contact:
            body["customer"]["contact"] = contact
        if callback_url:
            body["callback_url"], body["callback_method"] = callback_url, "get"
        d = self._req("POST", "/payment_links", json=body)
        return {"order_id": d["id"], "url": d["short_url"], "status": d.get("status")}

    def fetch_link(self, link_id):
        return self._req("GET", f"/payment_links/{urllib.parse.quote(link_id)}")


def verify_callback_signature(params, key_secret):
    """Razorpay Payment Link redirect: signature over
    link_id|reference_id|status|payment_id. A valid signature alone is still not
    enough to activate - verify_payment_link() is always called as well."""
    try:
        payload = "|".join([params["razorpay_payment_link_id"], params["razorpay_payment_link_reference_id"],
                            params["razorpay_payment_link_status"], params["razorpay_payment_id"]])
        sig = hmac.new(str(key_secret).encode(), payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, str(params["razorpay_signature"]))
    except (KeyError, TypeError):
        return False


def verify_webhook_signature(raw_body: bytes, signature: str, webhook_secret: str):
    sig = hmac.new(str(webhook_secret).encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, str(signature or ""))


def verify_payment_link(gateway, link_id, expected_ref, expected_amount_paise=None):
    """Asks Razorpay (server-to-server) whether the link is fully paid.
    Returns {'paid': bool, 'status', 'payment_id', 'amount_paise', 'reason'}."""
    d = gateway.fetch_link(link_id)
    status = d.get("status")
    out = {"paid": False, "status": status, "payment_id": None, "amount_paise": int(d.get("amount_paid") or 0),
           "reason": "", "raw": {"id": d.get("id"), "status": status, "amount": d.get("amount"),
                                 "amount_paid": d.get("amount_paid"), "reference_id": d.get("reference_id")}}
    if d.get("reference_id") != expected_ref:
        out["reason"] = "reference mismatch"
        return out
    if status != "paid":
        out["reason"] = f"link status {status}"
        return out
    if int(d.get("amount_paid") or 0) != int(d.get("amount") or -1):
        out["reason"] = "partial payment"
        return out
    if expected_amount_paise is not None and int(d["amount"]) != int(expected_amount_paise):
        out["reason"] = "amount mismatch"
        return out
    pays = [p for p in (d.get("payments") or []) if p.get("status") in ("captured", "authorized")]
    out["payment_id"] = (pays[-1].get("payment_id") if pays else None) or f"{link_id}-paid"
    out["paid"] = True
    return out


def upi_uri(vpa, payee_name, amount_paise, txn_ref):
    """upi:// link for any UPI app (GPay, PhonePe, Paytm, BHIM). Amount is fixed by the server."""
    q = {"pa": vpa, "pn": payee_name[:40], "am": f"{int(amount_paise) / 100:.2f}", "cu": "INR",
         "tn": f"Voice to LR {txn_ref}", "tr": txn_ref}
    return "upi://pay?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
