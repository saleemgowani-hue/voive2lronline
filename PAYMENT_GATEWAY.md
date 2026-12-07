# SN Softech Solutions – Voice to LR
## Payment gateway integration

The app supports three ways to collect subscription money. You can enable any combination. The Subscription page only shows the options that are configured.

| Method | Activation | Needs |
|---|---|---|
| **Online – Razorpay Payment Link** (UPI, cards, netbanking, wallets) | Automatic, after Razorpay's API confirms payment server-to-server | Razorpay account + API keys |
| **UPI + UTR** | SN Admin approves in Payments tab | `SN_UPI_ID` secret |
| **Bank transfer + UTR** | SN Admin approves | `SN_BANK_DETAILS` secret |
| **Cash / cheque / other** | SN Admin records it in Manage tenant | nothing |

Every payment, successful or not, is stored in `vlr.payment_transactions` (reference, plan, amount, method, status, UTR / gateway ids, who verified, invoice number). A PDF **receipt / tax invoice** can be downloaded by the customer on the Subscription page and by SN Admin in the Payments tab.

---

### 1. Razorpay (recommended)

1. Create an account at razorpay.com and complete KYC. Business type: your proprietorship / company *SN Softech Solutions*.
2. Dashboard → **Account & Settings → API Keys → Generate Key**. Start with **Test Mode** keys (`rzp_test_…`).
3. Add to Streamlit Secrets:
   ```toml
   RAZORPAY_KEY_ID = "rzp_test_xxxxx"
   RAZORPAY_KEY_SECRET = "xxxxxxxx"
   APP_URL = "https://<your-app>.streamlit.app"   # Razorpay sends the customer back here
   ```
4. Reboot the app. On the Subscription page the customer now sees **"💳 Online (UPI / Card / Netbanking)"**.

#### How a payment flows
1. The customer chooses a plan and Renew / Upgrade → **Payment shuru karein**.
2. The database creates a payment row. The **amount is calculated there**: plan price for renewal, price difference for upgrade.
3. The app creates a **Razorpay Payment Link** for exactly that amount, with our reference (`VLRP…`), and stores the link id.
4. The customer pays on Razorpay's page.
5. Razorpay redirects back to `APP_URL` with a signed result. The app:
   * checks the HMAC signature with `RAZORPAY_KEY_SECRET`, **and**
   * calls Razorpay's API (`GET /payment_links/{id}`) to confirm the status is `paid`, the full amount was paid, and the reference matches, **and**
   * passes the link id and amount to the database, which compares them with the stored payment again before activating.
6. If the customer closes the browser before the redirect, nothing is lost. When they reopen the Subscription page, or press **Payment status check karein**, the app asks Razorpay again and activates if paid.
7. Expired or cancelled links are marked *failed*. Nothing changes in the subscription.

A browser that only *says* "payment successful" can never activate anything. Without Razorpay's API confirmation (or an admin's approval), the subscription stays as it is. This is covered by `tests/test_payments.py::test_razorpay_callback_page`.

#### Going live
Switch to **Live Mode** keys (`rzp_live_…`) in Secrets and reboot. Do one ₹1 test: temporarily create a plan "T" at ₹1 in SN Admin → Plans, pay it from a test tenant, then deactivate the plan.

#### Webhook (optional, for later)
Streamlit Cloud cannot receive webhooks, which is why the app verifies with Razorpay's API on redirect and on page load. If you later host a small always-on API (for example a Supabase Edge Function or a tiny FastAPI server):
* Razorpay Dashboard → Webhooks → event `payment_link.paid`, with a secret.
* Verify `X-Razorpay-Signature` with `payments.verify_webhook_signature(raw_body, signature, secret)`.
* Then call `payments.verify_payment_link(...)` and `billing.confirm_gateway_payment(...)` exactly as the app does. The function is idempotent, so webhook + redirect + page-load checks can all run safely; the payment is applied once.

### 2. Manual UPI (no gateway fees)
```toml
SN_UPI_ID = "snsoftech@okaxis"
SN_UPI_NAME = "SN Softech Solutions"
```
The customer sees a UPI QR and an "open in UPI app" button with the **exact amount** and the payment reference in the note. After paying, they type the 12-digit **UTR**. The payment moves to *pending verification*, and **nothing is activated yet**. SN Admin checks the bank or UPI statement → **Payments tab → Approve** (or Reject with a reason). The same UTR can never be used twice.

### 3. Bank transfer
```toml
SN_BANK_DETAILS = "SN Softech Solutions · A/c 1234567890 · IFSC ABCD0123456 · Bank XYZ, Raipur"
```
This works the same way as manual UPI (UTR → admin approval).

### 4. Automatic renewal
What is ready now:
* the customer can switch on **Auto-renew** (stored per subscription),
* expiry reminders in the last 7 days,
* early renewal is queued and starts automatically on the renewal date,
* `payments.py` keeps all gateway calls in one class, so a recurring method can be added there.

True auto-debit needs **Razorpay Subscriptions** with a UPI AutoPay or e-mandate authorisation from each customer, plus the always-on webhook from section 1 to receive `subscription.charged`. When you are ready:
1. Create matching Plans in Razorpay (₹500 / ₹750 / ₹1,000 monthly).
2. On auto-renew ON, create a Razorpay subscription for the tenant and store its id in `payment_transactions.meta`.
3. On each `subscription.charged` webhook, create a `renewal` payment row and confirm it with `confirm_gateway_payment` (amount checked by the DB).

### 5. Invoices / GST
* `SN_GSTIN` empty → a **Payment Receipt** is issued.
* `SN_GSTIN` set → a **Tax Invoice** is issued, with GST at `SN_GST_RATE` (default 18%) shown as **included** in the plan price (₹500 = ₹423.73 + ₹76.27 GST).
* Invoice numbers run in one sequence per database: `SN/VLR/2026-27/00001`.
* Please confirm the GST treatment (inclusive vs exclusive, SAC code, place of supply) with your CA before going live.
