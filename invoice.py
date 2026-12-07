"""SN Softech Solutions - Voice to LR: payment receipt / tax invoice PDF."""
import datetime as dt
import io

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

ORANGE = (1.0, 0.42, 0.0)
NAVY = (0.07, 0.16, 0.36)


def _r(paise):
    return f"Rs. {int(paise) / 100:,.2f}"


def build_invoice_pdf(pay, tenant, seller):
    """pay: payment row (dict) with invoice_no, txn_ref, amount_paise, plan_name, purpose, method,
    utr / gateway_payment_id, verified_at.
    tenant: {'name','code', 'settings':{GSTIN, COMPANY_ADDRESS...}}
    seller: {'name','tagline','address','contact','email','gstin','gst_rate'}  (GST shown only if gstin set)."""
    buf = io.BytesIO()
    W, H = A4
    c = canvas.Canvas(buf, pagesize=A4)
    gst = bool(seller.get("gstin"))
    rate = float(seller.get("gst_rate") or 18) if gst else 0.0

    c.setFillColorRGB(*NAVY); c.rect(0, H - 95, W, 95, fill=1, stroke=0)
    c.setFillColorRGB(1, 1, 1); c.setFont("Helvetica-Bold", 20)
    c.drawString(40, H - 45, seller.get("name") or "SN Softech Solutions")
    c.setFont("Helvetica", 10)
    c.drawString(40, H - 62, seller.get("tagline") or "Smart Software Solutions for Growing Businesses")
    c.drawString(40, H - 78, "  |  ".join(x for x in (seller.get("contact"), seller.get("email")) if x))
    c.setFillColorRGB(*ORANGE); c.setFont("Helvetica-Bold", 14)
    c.drawRightString(W - 40, H - 45, "TAX INVOICE" if gst else "PAYMENT RECEIPT")
    c.setFillColorRGB(1, 1, 1); c.setFont("Helvetica", 10)
    c.drawRightString(W - 40, H - 62, "Voice to LR - Subscription")

    y = H - 130
    c.setFillColorRGB(0, 0, 0)
    when = pay.get("verified_at") or pay.get("created_at") or dt.datetime.now()
    try:
        when_s = when.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d-%m-%Y")
    except Exception:
        when_s = str(when)[:10]
    rows = [("Invoice No.", pay.get("invoice_no") or "-"), ("Date", when_s),
            ("Payment Ref.", pay.get("txn_ref") or "-")]
    if seller.get("address"):
        rows.append(("Seller address", seller["address"]))
    if gst:
        rows.append(("Seller GSTIN", seller["gstin"]))
    for k, v in rows:
        c.setFont("Helvetica-Bold", 10); c.drawString(40, y, k)
        c.setFont("Helvetica", 10); c.drawString(150, y, str(v)[:90]); y -= 16

    y -= 10
    st = tenant.get("settings") or {}
    c.setFont("Helvetica-Bold", 11); c.drawString(40, y, "Billed to"); y -= 16
    c.setFont("Helvetica", 10)
    for line in [st.get("COMPANY_NAME") or tenant.get("name"), st.get("COMPANY_ADDRESS"),
                 ("GSTIN: " + st["GSTIN"]) if st.get("GSTIN") else None, "Customer code: " + str(tenant.get("code", ""))]:
        if line:
            c.drawString(40, y, str(line)[:100]); y -= 14

    y -= 16
    c.setFillColorRGB(0.93, 0.95, 0.98); c.rect(40, y - 6, W - 80, 22, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 0); c.setFont("Helvetica-Bold", 10)
    c.drawString(48, y, "Description"); c.drawRightString(W - 48, y, "Amount")
    y -= 26
    total = int(pay["amount_paise"])
    purpose = "Plan upgrade (difference)" if pay.get("purpose") == "upgrade" else "Monthly subscription"
    c.setFont("Helvetica", 10)
    c.drawString(48, y, f"Voice to LR - {pay.get('plan_name') or pay.get('plan_code')} - {purpose}")
    if gst:
        taxable = round(total * 100 / (100 + rate))
        tax = total - taxable
        c.drawRightString(W - 48, y, _r(taxable)); y -= 18
        c.drawString(48, y, f"GST @ {rate:g}% (included in plan price)"); c.drawRightString(W - 48, y, _r(tax))
    else:
        c.drawRightString(W - 48, y, _r(total))
    y -= 14
    c.line(40, y, W - 40, y); y -= 20
    c.setFont("Helvetica-Bold", 12); c.drawString(48, y, "Total paid"); c.drawRightString(W - 48, y, _r(total))
    y -= 30
    c.setFont("Helvetica", 10)
    method = {"razorpay": "Online (Razorpay)", "upi_manual": "UPI (verified by SN Admin)",
              "bank_manual": "Bank transfer (verified by SN Admin)", "cash": "Cash"}.get(pay.get("method"), pay.get("method"))
    c.drawString(48, y, f"Payment method: {method}"); y -= 14
    ref = pay.get("gateway_payment_id") or pay.get("utr")
    if ref:
        c.drawString(48, y, f"Transaction / UTR: {ref}"); y -= 14
    c.setFont("Helvetica-Oblique", 8.5); c.setFillColorRGB(0.35, 0.35, 0.35)
    c.drawString(40, 40, "This is a computer-generated document and does not need a signature.")
    c.drawRightString(W - 40, 40, "SN Softech Solutions – Voice to LR")
    c.save()
    return buf.getvalue()
