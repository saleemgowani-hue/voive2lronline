# SN Softech Solutions – Voice to LR
## SaaS subscription & LR quota – deployment guide (Streamlit Cloud + Supabase)

### 0. What changed (audit summary)

The uploaded VoiceLR_13 was a **single-company app**. It had no login, it took company details from secrets, and it stored LRs in SQLite or in the Supabase `lr_store` table. This release adds the multi-tenant layer and the subscription system as an **extension**. The same `app.py` now runs in two modes:

| Mode | When | Behaviour |
|---|---|---|
| **Classic** | no `DATABASE_URL` secret | Exactly as before: laptop / one company, `lr.db` or Supabase `lr_store`, no login, no quota. |
| **SaaS** | `DATABASE_URL` set | Login per transporter, separate data per tenant, subscription plans, automatic LR counting, quota enforcement, renewal/payment, SN Super Admin panel. |

Unchanged in both modes: voice recognition (mic / file / typing), the Gemini/Claude field extraction, the LR PDF layout, multiple items, KG/MT/Fixed units, QR codes, WhatsApp sending, Saved LR search and CSV export, and Company Details. Each tenant now has its **own** company details, logo and signature. A new customer never sees Jai Bajrang's name, logo or signature.

**What changes for users in SaaS mode**

1. **Login screen.** Every customer gets a username and password from SN Admin.
2. **Draft → Finalize.** *Draft save* stores an LR without counting it. *Finalize LR* is the only action that counts an LR, and it unlocks PDF / WhatsApp / QR. (In classic mode the PDF downloaded before the save ran, so the quota could be skipped. That gap is closed in SaaS mode.)
3. **PDFs always come from the saved LR.** If someone edits the form of a finalized LR, the PDF stays on the saved version until they press *Update LR*. Editing a finalized LR never counts again.
4. **When blocked** (quota used up, expired, or suspended): new LR, voice fill, finalize and **editing** are all blocked, and the renewal screen is shown. Saved LR, PDF re-print, QR and CSV reports keep working. Editing is blocked too because otherwise an old LR could be rewritten into a new consignment for free.

---

### 1. Billing rules (as implemented)

| Topic | Rule |
|---|---|
| Plans | A ₹500 / 750 LR · B ₹750 / 1,200 LR · C ₹1,000 / 1,600 LR. Editable in **SN Admin → Plans**. A price or limit change applies from each tenant's **next** cycle. |
| What counts | Only **Finalize LR**, once per unique LR (unique per tenant + LR number). Drafts, edits, failed PDF generation and refused finalizations never count. |
| Billing cycle | Starts on the subscription date. Example: 6 Dec → renewal date 6 Jan. The customer can create LRs up to 5 Jan; on 6 Jan they are blocked unless renewed. The billing day is kept even in short months (31 Jan → 28 Feb → 31 Mar). |
| Quota reset | **Only after a successful renewal payment.** A new calendar month resets nothing. Unused LRs never carry forward. |
| Renew early (quota left) | The payment is queued. The new cycle and quota reset start automatically on the renewal date. Choosing a smaller plan here = **downgrade from the next cycle**. |
| Renew when expired or quota used up | A new cycle starts **the day payment is confirmed**, with the full quota. |
| Upgrade | Works immediately. Charge = **full price difference** (A→B ₹250, B→C ₹250, A→C ₹500). The billing date stays the same, LRs already used stay counted, and the allowance becomes the new plan's limit. The next renewal is at the new price. |
| Downgrade | Not immediate; choose the smaller plan when renewing. It applies from the next cycle. |
| Alerts | 80%, 90% and 100% banners on the LR and Subscription pages, plus a pop-up the moment a level is crossed (each logged once per cycle in history). An expiry reminder appears in the last 7 days. |
| Complimentary LR | SN Admin can add or remove LRs for the current cycle. A reason is required, and the actor, time and reason are stored in `quota_adjustments` and `subscription_history`. |

---

### 2. Security design

* All tables live in schema **`vlr`**, which Supabase's REST API does not expose. Access is explicitly revoked from `anon`, `authenticated` and `service_role`.
* The app logs in as **`vlr_app`**. This role can **only read** subscription, usage and payment tables, and **Row Level Security** limits each read to the logged-in tenant. It **cannot** insert or update LRs, usage, subscriptions or payments. Writes happen only through `SECURITY DEFINER` functions (`finalize_lr`, `save_draft`, `update_final_lr`, `create_payment`, …), and every function checks that the tenant id matches the session's tenant.
* `finalize_lr` locks the tenant's subscription row (`SELECT … FOR UPDATE`). It then checks active, not expired and quota left, inserts the LR plus one `lr_usage` row, and increments the counter, all in **one transaction**. If two phones finalize at the same moment, they queue, so the limit can never be exceeded (tested with 40 parallel requests).
* `lr_usage.lr_record_id` is UNIQUE, so an LR can never be counted twice.
* A **deferred constraint trigger** refuses, at commit, any final LR that has no usage row. Even a hand-written SQL `UPDATE` cannot create an uncounted LR.
* The admin panel logs in as **`vlr_admin`**. Only this role can run `admin_*` functions (assign plan, extend expiry, approve payment, change limit, complimentary quota).
* Payment amounts are always computed **in the database**, never taken from the browser. A subscription is activated only by:
  (a) Razorpay's own API confirming, server-to-server, that the payment link is fully paid with the exact amount and our reference (the database re-checks link id and amount), or
  (b) an SN Admin approving a manual payment.
* Customer passwords: PBKDF2-SHA256 (200,000 rounds). After 5 wrong attempts, the login is locked for 15 minutes.

---

### 3. One-time setup

#### 3.1 Supabase database
1. Open your Supabase project → **SQL Editor** → New query.
2. Paste all of `migrations/001_saas_subscription.sql` → **Run**. It is safe to run again later.
3. In a new query, set passwords for the two app roles (use long random passwords):
   ```sql
   alter role vlr_app   with login password 'CHANGE-ME-long-random-1';
   alter role vlr_admin with login password 'CHANGE-ME-long-random-2';
   ```
4. **Project Settings → Database → Connection string → "Transaction pooler"** (port 6543). Copy it twice:
   * replace the user `postgres.<project-ref>` with **`vlr_app.<project-ref>`** and use the vlr_app password → this is `DATABASE_URL`
   * replace it with **`vlr_admin.<project-ref>`** and use the vlr_admin password → this is `ADMIN_DATABASE_URL`
   * add `?sslmode=require` at the end of both.

   Use the pooler, not the direct `db.<ref>.supabase.co` host. On the free plan the direct host is IPv6-only, and Streamlit Cloud cannot reach it.

#### 3.2 SN Admin password
On your laptop, inside the project folder: `python tools/make_password_hash.py` → copy the printed `SN_ADMIN_PASSWORD_HASH = "..."` line.

#### 3.3 GitHub
Upload these files to the repository (overwrite the old ones):
`app.py, billing.py, saas_ui.py, payments.py, invoice.py, requirements.txt, logo.png, signature.png, .streamlit/config.toml`
(the `migrations/`, `tests/`, `tools/` folders are optional in the repo; they are not needed at runtime). **Never** upload `.streamlit/secrets.toml`.

#### 3.4 Streamlit Cloud → app → Settings → Secrets
Keep your existing lines (GEMINI_API_KEY, WhatsApp, COMPANY_* for the original company, **the same QR_SECRET**), and add:
```toml
DATABASE_URL = "postgresql://vlr_app.<ref>:<pw>@aws-0-<region>.pooler.supabase.com:6543/postgres?sslmode=require"
ADMIN_DATABASE_URL = "postgresql://vlr_admin.<ref>:<pw>@aws-0-<region>.pooler.supabase.com:6543/postgres?sslmode=require"
APP_URL = "https://<your-app>.streamlit.app"
SN_ADMIN_USER = "snadmin"
SN_ADMIN_PASSWORD_HASH = "pbkdf2_sha256$..."
SN_UPI_ID = "your-upi-id@bank"          # for manual UPI payments
# RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET  -> see PAYMENT_GATEWAY.md
```
Save → **Reboot app**.

#### 3.5 First login and tenants
1. Open the app → **SN Admin** tab → log in.
2. **New tenant** → code (e.g. `JBCC`), company name, username, password, plan, start date.
3. The customer logs in and fills in **Company Details** (name, address, GSTIN, mobiles, LR prefix, WhatsApp number, logo, signature).

#### 3.6 Bring the original company's old LRs across (optional)
After creating the original company's tenant, open `migrations/002_import_legacy_lr_store.sql` and change `'JBCC'` to that tenant's code. Run it in the SQL Editor. It copies every LR from `lr_store` as a *legacy* final LR (viewable, printable, **not counted**). It also makes that tenant keep using the secrets company details, `logo.png` and `signature.png`, and it keeps **old printed QR codes working**. `lr_store` itself is left untouched as a backup.

---

### 4. Recommended rollout
1. Deploy SaaS mode as a **second Streamlit app** from the same repo (for example a `saas` branch). Test it with a demo tenant.
2. Then switch the live app's secrets or point customers to the new URL.
3. The Facebook-lead demo app can stay in classic mode (no `DATABASE_URL`), or you can create a "DEMO" tenant on a small custom limit.

### 5. Day-to-day SN Admin tasks
| Task | Where |
|---|---|
| See all tenants, usage %, who is blocked | Tenants tab (CSV export) |
| Assign / change plan, new cycle | Manage tenant → Assign plan |
| Suspend / reactivate | Manage tenant → Activate / deactivate subscription |
| Turn a customer's login off | Manage tenant → Tenant login on/off |
| Special LR limit for a customer | Manage tenant → Change LR limit (blank = plan limit) |
| Give extra days | Manage tenant → Extend expiry |
| Free / complimentary LRs | Manage tenant → Complimentary quota adjustment (reason required) |
| Cash / bank received | Manage tenant → Record cash / bank payment (activates + invoice) |
| Approve UPI UTRs | Payments tab → Approve / Reject |
| Password reset, extra users | Manage tenant → Password reset / new user |
| Plans and prices | Plans tab |
| Audit trail | Audit log tab |

### 6. Running the tests yourself
You need any PostgreSQL 14+ server (a local install is fine; **do not** use the live database). Then:
```bash
pip install -r requirements.txt pytest
TEST_PG="host=localhost port=5432 user=postgres password=..." pytest tests -v
```
The tests create and drop their own throw-away databases. Results from this build are in `TEST_RESULTS.md`.

---

### 7. Sign up, Sign in, Forgot password (migration 003)
Run `migrations/003_signup_password_reset.sql` after 001 (it's already applied to the "Voice To LR" Supabase project).

| Feature | How it works |
|---|---|
| **Sign up** | A transporter creates their own account: company, name, mobile (required, unique), email (optional, unique), username and password. They get a **free trial** (default **3 days / 20 LR**). SN Admin can change this or switch sign-up off in **Plans → Sign up & free trial**. Upgrade isn't offered during a trial; buying a plan starts the paid cycle immediately. |
| **Sign in** | Username **or** mobile number **or** email + password. Locked for 15 minutes after 5 wrong attempts. |
| **Forgot password** | A 6-digit OTP (valid 10 min, max 5 attempts, max 3 requests an hour) is sent by **email** (needs `SMTP_*` secrets) or **WhatsApp** (needs `WA_OTP_TEMPLATE`, an approved Meta *Authentication* template). Otherwise the customer can choose **"SN Softech se reset karwayein"**: the request appears at the top of SN Admin → Tenants. Call the customer, set a new password in Manage tenant, then press **Ho gaya**. Only the OTP's hash is stored. |
| **Change password** | After login: sidebar → 🔑 Password badlein (the old password is required). |
| **SN Admin** | Manage tenant shows each tenant's users (name, mobile, email, last login) and lets you edit their contact details. |

### 8. Speed (v16)
Every box you type in makes Streamlit re-run the page. Until v15, each re-run made 4 database calls (to Supabase), so typing felt slow. From v16 the tenant details, subscription status, party list, logo/signature and the LR being edited are kept in a session cache, so **typing makes 0 database calls** (measured: 4 → 0 calls per keystroke). The quota is still checked **in the database** at the moment of *Finalize*. The display refreshes on its own within 60 seconds (10 seconds when blocked), and straight away after any action.
