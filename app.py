"""SN Voice LR - bolkar Transport LR (Bilty) bharein.
Mic -> Whisper (Hindi) -> Claude (fields) -> editable form -> SQLite -> PDF."""
import io, json, re, sqlite3, difflib, datetime as dt
import pandas as pd
import re
import streamlit as st
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas

_is_admin = (st.session_state.get("auth") or {}).get("kind") == "admin"
st.set_page_config(page_title="SN Softech Solutions – Voice to LR" if _is_admin else "SN Voice LR", page_icon="🚚",
                   layout="wide" if _is_admin else "centered")
try:
    S = dict(st.secrets)
except Exception:
    S = {}
COMPANY = S.get("COMPANY_NAME", "Your Transport Company")
ADDRESS = S.get("COMPANY_ADDRESS", "")
PREFIX = S.get("LR_PREFIX", "LR")
import os
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lr.db")

# ---------- SaaS mode (SN Softech Solutions – Voice to LR) ----------
# DATABASE_URL secret ho to app multi-tenant SaaS ki tarah chalti hai (login, subscription, LR quota).
# Na ho to bilkul pehle jaisi single-company app (laptop / lr.db / Supabase lr_store).
SAAS = bool(str(S.get("DATABASE_URL", "")).strip())
TENANT_CTX = {}          # is run ka tenant: {"tenant": {...}, "assets": {...}}
TS = None                # billing.TenantService (login ke baad)
SUB = None               # subscription state (login ke baad)
if SAAS:
    import billing, saas_ui
    from billing import BillingError

    @st.cache_resource(show_spinner=False)
    def _pool(url, size):
        return billing.make_pool(url, max_size=size)

    def _app_pool():
        return _pool(str(S["DATABASE_URL"]), 8)

    def _admin_pool():
        return _pool(str(S.get("ADMIN_DATABASE_URL") or S["DATABASE_URL"]), 2)

GLOBAL_KEYS = {"APP_URL"}   # SaaS mein ye sab tenants ke liye ek hi (secrets se)

# ---------- SaaS speed: har box bharne par database na jaaye (session cache) ----------
import time as _time
_MISS = object()

def _cache():
    return st.session_state.setdefault("_c", {})

def cached(key, fn, ttl=None):
    """Session-level cache. Form ke har keystroke par Supabase call nahi hota.
    Quota ki asli jaanch hamesha database mein Finalize ke waqt hoti hai, isliye ye sirf dikhane ke liye hai."""
    c = _cache()
    hit = c.get(key, _MISS)
    if hit is not _MISS and (ttl is None or _time.time() - hit[0] < ttl):
        return hit[1]
    val = fn()
    c[key] = (_time.time(), val)
    return val

def uncache(*prefixes):
    c = _cache()
    for k in list(c):
        if any(k.startswith(p) for p in prefixes):
            c.pop(k, None)

# ---------- database ----------
def db():
    c = sqlite3.connect(DB)
    c.execute("create table if not exists parties(name text primary key)")
    c.execute("create table if not exists settings(k text primary key, v text)")
    c.execute("""create table if not exists lr(id integer primary key autoincrement,
        lr_no text, date text, consignor text, consignee text, frm text, to_ text,
        truck text, packages text, packing text, descr text, weight text, cweight text,
        ftype text, freight text, advance text, created text)""")
    have = [r[1] for r in c.execute("pragma table_info(lr)")]
    for col in ("rate", "stch", "gench", "value", "invoice", "items", "data", "updated"):
        if col not in have:
            c.execute(f"alter table lr add column {col} text")
    return c

def parties():
    if SAAS:
        return cached("parties", lambda: TS.parties() if TS else []) if TS else []
    with db() as c:
        return [r[0] for r in c.execute("select name from parties order by name")]

def cfg(key, default=""):
    """Pehle app ki Company Details (database), phir secrets.toml, phir default."""
    if SAAS:
        t = TENANT_CTX.get("tenant") or {}
        v = (t.get("settings") or {}).get(key)
        if v not in (None, ""):
            return str(v)
        if key in GLOBAL_KEYS or t.get("inherit_secrets"):   # sirf purani (pehli) company secrets wali details leti hai
            v = S.get(key)
            return str(v) if v not in (None, "") else default
        return default
    with db() as c:
        r = c.execute("select v from settings where k=?", (key,)).fetchone()
    return r[0] if r and r[0] not in (None, "") else str(S.get(key, default))

# ---------- LR storage (laptop: SQLite file | online: Supabase, taaki restart par LR na mitein) ----------
def _sb():
    u, k = str(S.get("SUPABASE_URL", "")).strip().rstrip("/"), str(S.get("SUPABASE_KEY", "")).strip()
    if not (u and k):
        return None
    h = {"apikey": k, "Content-Type": "application/json"}
    if not k.startswith("sb_"):   # purani (JWT) keys ko Authorization bhi chahiye; naye sb_secret_/sb_publishable_ keys ko nahi
        h["Authorization"] = "Bearer " + k
    return u, h

def storage_mode():
    return "Supabase (online, surakshit)" if _sb() else "Is computer ki file (lr.db)"

def _chk(r):
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")

def lr_pack(d):
    o = {k: d.get(k, "") for k in KEYS + ["date", "ftype", "wunit", "cunit"]}
    o["sign"] = bool(d.get("sign", True)); o["items"] = d.get("items") or []
    return o

def _from_row(r):
    if r.get("data"):
        d = json.loads(r["data"]) if isinstance(r["data"], str) else dict(r["data"])
    else:   # purane LR (jo naye format se pehle save hue)
        d = {k: r.get(k) or "" for k in KEYS + ["date", "ftype"]}
        d["frm"], d["to"] = r.get("frm") or "", r.get("to_") or ""
        d["items"] = json.loads(r["items"]) if r.get("items") else [{"packages": r.get("packages") or "", "packing": r.get("packing") or "", "descr": r.get("descr") or ""}]
        d["sign"] = True
    d.setdefault("wunit", "KG"); d.setdefault("cunit", "KG")
    for k in KEYS + ["date", "ftype"]:
        d.setdefault(k, "")
    d["packages"], d["packing"], d["descr"] = items_summary(d["items"])
    d["_updated"] = r.get("updated") or r.get("created") or ""
    d["_status"] = r.get("status") or "final"
    d["_legacy"] = bool(r.get("is_legacy"))
    return d

def lr_all():
    """Saare saved LR, sabse naya pehle."""
    if SAAS:
        rows = cached("lrlist", TS.lr_list, ttl=30)
        return [_from_row({"data": x["data"], "updated": str(x["updated_at"]), "status": x["status"],
                           "is_legacy": x["is_legacy"]}) for x in rows]
    sb = _sb()
    if sb:
        import requests
        r = requests.get(sb[0] + "/rest/v1/lr_store?select=lr_no,data,updated&order=updated.desc&limit=2000", headers=sb[1], timeout=20)
        _chk(r)
        return [_from_row({"data": x["data"], "updated": x.get("updated")}) for x in r.json()]
    with db() as c:
        c.row_factory = sqlite3.Row
        rows = [dict(x) for x in c.execute("select * from lr order by coalesce(updated, created) desc, id desc")]
    return [_from_row(x) for x in rows]

def lr_exists(no):
    return any(x["lr_no"] == no for x in lr_all())

def lr_save(d):
    """Naya LR jodta hai ya wahi LR number ho to usi ko update karta hai."""
    data = json.dumps(lr_pack(d), ensure_ascii=False)
    now = dt.datetime.now().isoformat(timespec="seconds")
    with db() as c:
        for p in (d["consignor"], d["consignee"]):
            c.execute("insert or ignore into parties values(?)", (p,))
    sb = _sb()
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        r = requests.post(sb[0] + "/rest/v1/lr_store?on_conflict=lr_no", headers=h, timeout=20,
                          json={"lr_no": d["lr_no"], "data": data, "updated": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"})
        _chk(r)
        return
    cols = ["lr_no", "date", "consignor", "consignee", "frm", "to_", "truck", "packages", "packing", "descr",
            "weight", "cweight", "ftype", "freight", "advance", "value", "invoice"]
    vals = [wtxt(d, "weight") if c_ == "weight" else wtxt(d, "cweight") if c_ == "cweight" else d.get("to" if c_ == "to_" else c_, "") for c_ in cols]
    vals += [json.dumps(d.get("items") or [], ensure_ascii=False), data, now]
    with db() as c:
        row = c.execute("select id from lr where lr_no=?", (d["lr_no"],)).fetchone()
        if row:
            c.execute("update lr set " + ",".join(f"{x}=?" for x in cols + ["items", "data", "updated"]) + " where id=?", vals + [row[0]])
        else:
            c.execute(f"insert into lr({','.join(cols)},items,data,updated,created) values({','.join('?' * (len(cols) + 4))})", vals + [now])

def next_lr_no():
    pre = cfg("LR_PREFIX", "LR")
    if SAAS:
        return TS.next_lr_no(pre)
    try:
        nums = [int(m.group(1)) for x in lr_all() if x["lr_no"].startswith(pre) and (m := re.search(r"(\d+)$", x["lr_no"]))]
    except Exception:
        nums = []
    return f"{pre}{max(nums + [1000]) + 1}"

def match_party(name):
    if not name:
        return name
    p = parties()
    low = {x.lower(): x for x in p}
    m = difflib.get_close_matches(name.lower(), list(low), n=1, cutoff=0.75)
    return low[m[0]] if m else name

# ---------- voice + AI ----------
# Model band ho jaaye (404) to agle model par apne aap chala jaata hai
GEM_MODELS = [m for m in [S.get("GEMINI_MODEL"), "gemini-3.5-flash-lite", "gemini-flash-latest"] if m]

@st.cache_resource
def _gem():
    # client ko cache mein sambhal ke rakhte hain, warna request ke beech band ho jaata hai
    from google import genai
    return genai.Client(api_key=S["GEMINI_API_KEY"])

def _gen(**kw):
    last = None
    for m in GEM_MODELS:
        try:
            return _gem().models.generate_content(model=m, **kw)
        except Exception as e:
            last = e
            if "404" in str(e) or "NOT_FOUND" in str(e):
                continue
            raise
    raise last

def transcribe(audio_bytes, mime="audio/wav", name="voice.wav"):
    if S.get("GEMINI_API_KEY"):
        from google.genai import types
        r = _gen(contents=[
            "Transcribe this Hindi/Hinglish/Marathi transport LR dictation exactly. "
            "Write names in English letters, numbers as digits. Return only the text.",
            types.Part.from_bytes(data=audio_bytes, mime_type=mime)])
        return r.text.strip()
    from openai import OpenAI
    cl = OpenAI(api_key=S["OPENAI_API_KEY"])
    r = cl.audio.transcriptions.create(
        model="whisper-1", file=(name, audio_bytes), language="hi",
        prompt="Transport LR bilty: from, to, consignor, consignee, packages, wooden box, "
               "weight kg, freight, TBB, To Pay, Paid, truck number, advance")
    return r.text

PROMPT = """Extract transport LR (consignment note) fields from the spoken text (Hindi/Hinglish/Marathi/English).
Return ONLY a JSON object with these keys; use "" if not said, never guess:
lr_no, date (YYYY-MM-DD or ""), consignor, consignee, frm, to, truck (uppercase, no spaces, e.g. MH31AB1234),
items (LIST, one entry per different goods/item mentioned; each entry is an object with: packages (number), packing (e.g. wooden box, bori, drum), descr (goods name); example: "2 wooden box copper rod aur 5 bori chawal" gives two entries), weight (actual weight, number exactly as said, do NOT convert), wunit (unit of actual weight: "KG", "MT" (ton/tonne/metric ton) or "Fixed" if the weight is said to be fixed; "" if not said), cweight (charged weight, number exactly as said), cunit (unit of charged weight: "KG", "MT" or "Fixed"; "" if not said),
ftype (one of TBB, To Pay, Paid, or ""), freight (rupees number), advance (rupees number), value (declared value of goods as said, text, e.g. "As per challan" or an amount), invoice (INVOICE NUMBER(S) / bill number as text, exactly as said, e.g. INV-2456; several invoices separated by comma).
If only one weight is said, put it in weight and leave cweight empty. If a weight has no unit said, leave its unit "". Write names in English letters. Text: """

def extract(text):
    if S.get("GEMINI_API_KEY"):
        from google.genai import types
        r = _gen(contents=PROMPT + text,
            config=types.GenerateContentConfig(response_mime_type="application/json"))
        raw = r.text
    else:
        import anthropic
        cl = anthropic.Anthropic(api_key=S["ANTHROPIC_API_KEY"])
        m = cl.messages.create(model=S.get("CLAUDE_MODEL", "claude-haiku-5-5"), max_tokens=500,
                               messages=[{"role": "user", "content": PROMPT + text}])
        raw = m.content[0].text
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    return json.loads(raw)

# ---------- form state ----------
MAXI = 8   # ek LR mein max item lines
KEYS = ["lr_no", "consignor", "consignee", "frm", "to", "truck",
        "weight", "cweight", "freight", "advance", "value", "invoice"]
def init():
    for k in KEYS:
        st.session_state.setdefault("f_" + k, "")
    st.session_state.setdefault("n_items", 1)
    for i in range(MAXI):
        for p in ("ipk", "ipack", "idesc"):
            st.session_state.setdefault(f"f_{p}_{i}", "")
    st.session_state.setdefault("f_ftype", "TBB")
    st.session_state.setdefault("f_wunit", "KG"); st.session_state.setdefault("f_cunit", "KG")
    st.session_state.setdefault("f_date", dt.date.today())
    if not st.session_state["f_lr_no"]:
        st.session_state["f_lr_no"] = next_lr_no()
# init() ab UI se theek pehle chalta hai (SaaS mein login ke baad)

LABEL = {"lr_no": "LR No.", "consignor": "Consignor", "consignee": "Consignee", "frm": "From", "to": "To",
         "truck": "Truck No.",
         "weight": "Weight Actual", "cweight": "Weight Charged", "freight": "Freight Rs.", "advance": "Advance",
         "value": "Value", "invoice": "Invoice No."}

def apply(d):
    """Sirf wahi fields bharta hai jo bole gaye; baaki jaise hain waise rehte hain."""
    filled = []
    for k in KEYS:
        v = str(d.get(k, "") or "").strip()
        if k in ("consignor", "consignee"):
            v = match_party(v)
        if v:
            st.session_state["f_" + k] = v
            filled.append(LABEL[k])
    items = d.get("items")
    if not isinstance(items, list):
        items = []
    if not items and any(d.get(x) for x in ("packages", "packing", "descr")):
        items = [{"packages": d.get("packages", ""), "packing": d.get("packing", ""), "descr": d.get("descr", "")}]
    items = [it for it in items if isinstance(it, dict) and any(str(it.get(x, "") or "").strip() for x in ("packages", "packing", "descr"))][:MAXI]
    if items:
        st.session_state["n_items"] = len(items)
        for i in range(MAXI):
            it = items[i] if i < len(items) else {}
            st.session_state[f"f_ipk_{i}"] = str(it.get("packages", "") or "").strip()
            st.session_state[f"f_ipack_{i}"] = str(it.get("packing", "") or "").strip()
            st.session_state[f"f_idesc_{i}"] = str(it.get("descr", "") or "").strip()
        filled.append(f"Items ({len(items)})")
    for uk, sk, lab in (("wunit", "f_wunit", "Actual unit"), ("cunit", "f_cunit", "Charged unit")):
        u = str(d.get(uk, "") or "").strip().upper()
        u = {"TON": "MT", "TONS": "MT", "TONNE": "MT", "FIXED": "Fixed"}.get(u, u)
        if u in ("MT", "KG", "Fixed"):
            st.session_state[sk] = u
            filled.append(lab)
    if d.get("ftype") in ("TBB", "To Pay", "Paid"):
        st.session_state["f_ftype"] = d["ftype"]
        filled.append("Freight type")
    try:
        if d.get("date"):
            st.session_state["f_date"] = dt.date.fromisoformat(d["date"])
    except ValueError:
        pass
    return filled

def num(x):
    try:
        return float(str(x).replace(",", "") or 0)
    except ValueError:
        return 0.0

def get_items(ss):
    out = []
    for i in range(int(ss.get("n_items", 1))):
        it = {"packages": str(ss.get(f"f_ipk_{i}", "")).strip(), "packing": str(ss.get(f"f_ipack_{i}", "")).strip(),
              "descr": str(ss.get(f"f_idesc_{i}", "")).strip()}
        if any(it.values()):
            out.append(it)
    return out

def wtxt(d, which="weight"):
    """Weight ka chhapa jaane wala text: '500 KG', '2.5 MT' ya 'Fixed'."""
    unit = d.get("wunit" if which == "weight" else "cunit") or "KG"
    if unit == "Fixed":
        return "Fixed"
    v = str(d.get(which, "") or "").strip()
    return f"{v} {unit}" if v else ""

def items_summary(items):
    """DB / list / WhatsApp ke liye chhota saar."""
    pk = [it["packages"] for it in items if it["packages"]]
    try:
        total = f"{sum(float(x) for x in pk):g}" if pk else ""
    except ValueError:
        total = " + ".join(pk)
    packing = ", ".join(dict.fromkeys(it["packing"] for it in items if it["packing"]))
    descr = "; ".join(it["descr"] for it in items if it["descr"])
    return total, packing, descr

# ---------- QR code ----------
def lr_qr_text(d):
    """QR mein LR ki zaroori details (scan karne par text dikhta hai)."""
    try:
        dd = dt.date.fromisoformat(d["date"]).strftime("%d-%m-%Y")
    except ValueError:
        dd = d["date"]
    goods = "; ".join(" ".join(x for x in (it["packages"], it["packing"], it["descr"]) if x) for it in (d.get("items") or []))
    rows = [("LR No", d["lr_no"]), ("Date", dd), ("From", d["frm"]), ("To", d["to"]), ("Consignor", d["consignor"]),
            ("Consignee", d["consignee"]), ("Truck", d["truck"]), ("Goods", goods[:70]),
            ("Wt", wtxt(d)), ("Freight", (d["ftype"] + " " + d["freight"]).strip()),
            ("Inv", d.get("invoice", "")[:40])]
    return "\n".join(f"{k}: {v}" for k, v in rows if v)

import re, base64, hmac, hashlib, zlib

_F = ["lr_no", "date", "frm", "to", "consignor", "consignee", "truck", "weight", "cweight", "ftype",
      "freight", "advance", "rate", "stch", "gench", "value", "invoice"]

def _qr_secret():
    return str(S.get("QR_SECRET") or "sn-voice-lr").encode()

def _clean(x):
    return str(x or "").replace("\x1f", " ").replace("\x1e", " ").replace("\x1d", " ")

def _qr_tenant_code():
    """SaaS: naye tenants ke QR link mein tenant code (signed). Purani company ke QR bilkul pehle jaise."""
    t = TENANT_CTX.get("tenant") or {}
    return None if (not SAAS or t.get("inherit_secrets")) else t.get("code")

def _sig(comp, tcode):
    return hmac.new(_qr_secret(), ((tcode + "|").encode() if tcode else b"") + comp, hashlib.sha256).digest()[:6]

def lr_token(d, descr_max=None):
    """LR ki saari details ek chhote, signed token mein (database ke bina link se LR wapas ban jaata hai)."""
    items = d.get("items") or []
    rows = []
    for it in items:
        ds = _clean(it["descr"])
        rows.append("\x1f".join([_clean(it["packages"]), _clean(it["packing"]), ds[:descr_max] if descr_max else ds]))
    head = "\x1f".join(_clean(d.get(k, "")) for k in _F) + "\x1f" + ("1" if d.get("sign", True) else "0") + "\x1f" + _clean(d.get("wunit") or "KG") + "\x1f" + _clean(d.get("cunit") or "KG")
    raw = (head + "\x1d" + "\x1e".join(rows)).encode("utf-8")
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    comp = co.compress(raw) + co.flush()
    sig = _sig(comp, _qr_tenant_code())
    return base64.urlsafe_b64encode(sig + comp).decode().rstrip("=")

def lr_from_token(tok, tcode=None):
    b = base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4))
    sig, comp = b[:6], b[6:]
    if not hmac.compare_digest(sig, _sig(comp, tcode)):
        raise ValueError("signature galat")
    do = zlib.decompressobj(-15)
    raw = do.decompress(comp, 20000).decode("utf-8")
    head, _, rest = raw.partition("\x1d")
    p = head.split("\x1f")
    d = {k: p[i] if i < len(p) else "" for i, k in enumerate(_F)}
    d["sign"] = (p[len(_F)] != "0") if len(p) > len(_F) else True
    d["wunit"] = p[len(_F) + 1] if len(p) > len(_F) + 1 and p[len(_F) + 1] else "KG"
    d["cunit"] = p[len(_F) + 2] if len(p) > len(_F) + 2 and p[len(_F) + 2] else "KG"
    items = []
    for r in rest.split("\x1e") if rest else []:
        q = (r.split("\x1f") + ["", "", ""])[:3]
        items.append({"packages": q[0], "packing": q[1], "descr": q[2]})
    d["items"] = items
    d["packages"], d["packing"], d["descr"] = items_summary(items)
    return d

def lr_qr_payload(d):
    """APP_URL ho to QR mein LR kholne ka link, warna LR ki details ka text."""
    base = str(cfg("APP_URL")).strip().rstrip("/")
    if base:
        if not base.startswith("http"):
            base = "https://" + base
        tc = _qr_tenant_code()
        tail = ("&t=" + tc) if tc else ""
        url = base + "/?lr=" + lr_token(d) + tail
        if len(url) > 520:
            url = base + "/?lr=" + lr_token(d, descr_max=40) + tail
        return url
    return lr_qr_text(d)

def pdf_name(d):
    """PDF ki file ka naam = Consignor + LR number + date (search karna aasaan)."""
    import unicodedata
    def clean(x, n):
        t = "".join(ch if (unicodedata.category(ch)[0] in "LMN" or ch in " .-_") else " " for ch in str(x or ""))
        return re.sub(r"\s+", " ", t).strip(" .")[:n]
    try:
        ds = dt.date.fromisoformat(str(d.get("date"))).strftime("%d-%m-%Y")
    except Exception:
        ds = ""
    return " ".join(x for x in (clean(d.get("consignor"), 50), clean(d.get("lr_no"), 20), ds) if x) + ".pdf"

def pdf_to_png(pdf_bytes):
    try:
        try:
            import pymupdf as fz
        except ImportError:
            import fitz as fz
        doc = fz.open(stream=pdf_bytes, filetype="pdf")
        return doc[0].get_pixmap(dpi=140).tobytes("png")
    except Exception:
        return None

def _qr(text):
    """QR banata hai reportlab ke apne encoder se (koi extra library nahi chahiye)."""
    from reportlab.graphics.barcode import qrencoder
    q = qrencoder.QRCode(None, qrencoder.QRErrorCorrectLevel.L)
    q.addData(text)
    q.make()
    return q

def qr_matrix(text):
    q = _qr(text)
    n = q.getModuleCount()
    return [[bool(q.isDark(r, c)) for c in range(n)] for r in range(n)]

def qr_png(text, box=12, border=4):
    from PIL import Image
    m = qr_matrix(text)
    n = len(m)
    im = Image.new("1", ((n + 2 * border) * box,) * 2, 1)
    px = im.load()
    for r, row in enumerate(m):
        for c, v in enumerate(row):
            if v:
                for y in range((r + border) * box, (r + border + 1) * box):
                    for x in range((c + border) * box, (c + border + 1) * box):
                        px[x, y] = 0
    buf = io.BytesIO()
    im.convert("L").save(buf, "PNG")
    return buf.getvalue()

# ---------- PDF (white LR, original format) ----------
# Code string mein hai taaki Streamlit ka 'magic' har draw call ka None screen par na chhape.
_PDF_SRC = r'''
from reportlab.lib.utils import simpleSplit, ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
GSTIN = S.get("GSTIN", "")
MOBILES = [m.strip() for m in str(S.get("MOBILES", "")).split(",") if m.strip()]
EMAIL = S.get("EMAIL", "")
TAGLINE = S.get("TAGLINE", "FLEET OWNER, TRANSPORT CONTRACTORS & COMMISSION AGENT")
JURIS = S.get("JURISDICTION", "")
LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")
SIGN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "signature.png")
K = 0.726
PW, PH = 1159 * K, 1020 * K
PINK = (0.97, 0.78, 0.95); RED = (1.0, 0.42, 0.0); INK = (0, 0, 0)   # RED = company naam ka rang (orange)

def make_pdf(d):
    COMPANY = cfg("COMPANY_NAME", "Your Transport Company")
    ADDRESS = cfg("COMPANY_ADDRESS")
    GSTIN = cfg("GSTIN")
    MOBILES = [m.strip() for m in cfg("MOBILES").split(",") if m.strip()]
    EMAIL = cfg("EMAIL")
    TAGLINE = cfg("TAGLINE", "FLEET OWNER, TRANSPORT CONTRACTORS & COMMISSION AGENT")
    JURIS = cfg("JURISDICTION")
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(PW, PH))
    X = lambda x: x * K
    Y = lambda y: PH - y * K
    def T(x, y, s, sz=8, f="Helvetica", rgb=(0, 0, 0), al="l", maxw=None):
        s = str(s or "")
        if not s:
            return
        while maxw and stringWidth(s, f, sz) > maxw * K and sz > 4:
            sz -= 0.5
        c.setFillColorRGB(*rgb); c.setFont(f, sz)
        {"l": c.drawString, "c": c.drawCentredString, "r": c.drawRightString}[al](X(x), Y(y), s)
    def L(x1, y1, x2, y2, w=0.8, dash=None):
        c.setStrokeColorRGB(0, 0, 0); c.setLineWidth(w); c.setDash(*(dash or [])) if dash else c.setDash()
        c.line(X(x1), Y(y1), X(x2), Y(y2)); c.setDash()
    def R(x1, y1, x2, y2, w=0.8):
        c.setStrokeColorRGB(0, 0, 0); c.setLineWidth(w)
        c.rect(X(x1), Y(y2), (x2 - x1) * K, (y2 - y1) * K, stroke=1, fill=0)
    def para(x, y, text, sz, width, step):
        for ln in simpleSplit(text, "Helvetica", sz, width * K):
            T(x, y, ln, sz); y += step

    c.setFillColorRGB(1, 1, 1); c.rect(0, 0, PW, PH, fill=1, stroke=0)   # safed LR
    # header
    T(16, 82, "GSTIN -: " + GSTIN, 13.5, "Helvetica-Bold")
    T(570, 80, f"All Subject to {JURIS} Jurisdiction", 8, "Helvetica-Bold", al="c")
    L(455, 84, 685, 84, 0.6)
    for i, m in enumerate(MOBILES[:3]):
        T(1100, 70 + i * 23, ("Mob.: " if i == 0 else "") + m, 14, "Helvetica-Bold", (0, 0, 0), "r")
    _lg = asset_bytes("logo")
    if _lg:
        c.drawImage(ImageReader(io.BytesIO(_lg)), X(14), Y(223), 140 * K, 134 * K, preserveAspectRatio=True, anchor="c", mask="auto")
    T(570, 133, COMPANY, 40, "Helvetica-Bold", RED, "c", maxw=700)
    T(570, 177, TAGLINE, 11, "Helvetica-Bold", al="c", maxw=760)
    T(570, 200, ADDRESS, 10, "Helvetica-Bold", al="c", maxw=760)
    if EMAIL:
        T(570, 218, "E-Mail:-" + EMAIL, 10, "Helvetica-Bold", al="c")
    L(0, 226, 1105, 226, 1.2)
    # caution / insurance / notice
    T(190, 250, "CAUTION", 9, "Helvetica-Bold", al="c")
    para(10, 268, "This Consignment Will not be detained diverted re-routed re- booked without Consignee Bank's written Permssion. will be delivered at the destination", 6.5, 375, 10)
    T(575, 246, "AT OWNER'S RISK", 9, "Helvetica-Bold", al="c")
    R(396, 255, 752, 418)
    T(575, 277, "INSURANCE", 9.5, "Helvetica-Bold", al="c")
    for y, t in [(298, "The Customer has stated that"), (320, "He has not Insured the Consignment      OR"),
                 (342, "He has insured the Consignment"), (364, "Company ............................................................"),
                 (386, "Policy No. ......................................  Date ................"), (408, "Risk .......................................................................")]:
        T(404, y, t, 8)
    R(758, 265, 1105, 413)
    T(932, 288, "NOTICE", 9, "Helvetica-Bold", al="c")
    para(764, 302, "The Consignment Covered by this set of special Lorry Receipt from Shall be Stored at the Destination Under the Control of the Transport Operator and shall be delivered to or to the order of the Consignee Bank whole name is mentioned in the Lorry Receipt. It will under no circumstance be delivered to any one without the written authority from the Consignee Bank or its orderendorsed on the consignee copy or on a seperate latter of authority", 6, 336, 11)
    # consignment note box
    R(8, 310, 387, 425); L(8, 358, 387, 358)
    T(200, 342, "CONSIGNMENT NOTE", 10.5, al="c")
    T(22, 398, "No.", 9); T(52, 398, d["lr_no"], 12, "Helvetica-Bold", INK, maxw=135)
    T(200, 398, "DATE :", 9)
    try:
        dd = dt.date.fromisoformat(d["date"]).strftime("%d-%m-%Y")
    except ValueError:
        dd = d["date"]
    T(255, 398, dd, 12, "Helvetica-Bold", INK)
    # consignor / consignee
    T(8, 468, "Consignor", 9.5); T(8, 531, "Consignee", 9.5)
    for y in (469, 497, 534):
        L(118, y, 755, y, 0.5, [1, 2])
    T(125, 462, d["consignor"], 13, "Helvetica-Bold", INK, maxw=620)
    T(125, 528, d["consignee"], 13, "Helvetica-Bold", INK, maxw=620)
    # truck / from / to
    for y1, y2, lab, val in [(415, 460, "Truck No. :", d["truck"]), (460, 505, "From", d["frm"]), (505, 543, "To :", d["to"])]:
        R(765, y1, 1108, y2)
        T(775, y2 - 17, lab, 9.5, "Helvetica-Bold")
        T(865, y2 - 17, val, 13, "Helvetica-Bold", INK, maxw=235)
    # table
    R(3, 557, 1122, 880)
    for x in (98, 200, 625, 812):
        L(x, 557, x, 880)
    L(718, 585, 718, 828); L(625, 828, 812, 828); L(938, 557, 938, 880); L(1083, 557, 1083, 880)
    L(3, 636, 812, 636); L(625, 585, 1122, 585)
    T(50, 612, "Packages", 8.5, "Helvetica-Bold", al="c"); T(149, 604, "Method", 8.5, "Helvetica-Bold", al="c"); T(149, 620, "of Packing", 8.5, "Helvetica-Bold", al="c")
    T(412, 598, "DESCRIPTION (said to contain)", 9.5, "Helvetica-Bold", al="c")
    T(718, 574, "WEIGHT", 9, "Helvetica-Bold", al="c"); T(671, 607, "Actual", 8.5, al="c"); T(765, 607, "Charged", 8.5, al="c")
    T(1010, 577, "Rs.", 10, "Helvetica-Bold", al="c"); T(1102, 577, "Ps.", 10, "Helvetica-Bold", al="c")
    freight, adv = num(d["freight"]), num(d["advance"])
    total = freight
    rows = [(585, 666, "Freight", d["freight"]), (666, 747, "Advance", d["advance"]),
            (747, 828, "Balance", f"{total - adv:g}" if (total or adv) else ""), (828, 880, "Total", f"{total:g}" if total else "")]
    for y1, y2, lab, val in rows:
        L(812, y2, 1122, y2) if y2 < 880 else None
        big = lab == "Total"   # Total wali line bada aur bold
        T(818, (y1 + y2) / 2 + (9 if big else 5), lab, 22 if big else 10, "Helvetica-Bold" if big else "Helvetica")
        T(1074, (y1 + y2) / 2 + (9 if big else 6), val, 22 if big else 12, "Helvetica-Bold", INK, "r", maxw=130)
    # body values (multiple items)
    items = d.get("items")
    if items is None:
        items = [{"packages": d.get("packages", ""), "packing": d.get("packing", ""), "descr": d.get("descr", "")}]
    n = max(len(items), 1)
    step = min(34, 190 / n)
    y = 668
    for it in items:
        lines = [it["descr"]]
        if n <= 4:
            lines = simpleSplit(it["descr"], "Helvetica-Bold", 13, 405 * K)[:2] or [""]
        T(50, y, it["packages"], 13, "Helvetica-Bold", INK, "c", maxw=85)
        # Method of Packing: chhota font nahi - bada font, zaroorat ho to 2-3 line mein
        pk = re.sub(r"\s+", " ", str(it.get("packing") or "")).strip()
        pk = re.sub(r"(\d)([A-Za-z])", r"\1 \2", pk)   # "7LOOSE" -> "7 LOOSE"
        psz, maxl = (12.5, 3) if n <= 2 else (11, 2)
        grp = [g_.strip(" ,") for g_ in re.split(r"\s*,\s*|\s+(?=\d)", pk) if g_.strip(" ,")]   # "7 LOOSE 1 WOODEN BOX" -> 7 LOOSE / 1 WOODEN BOX
        p0 = psz
        while psz > 10 and any(stringWidth(g_, "Helvetica-Bold", psz) > 92 * K for g_ in grp):
            psz -= 0.5   # pehle koshish: har hissa ek line mein (jaise "1 WOODEN BOX")
        if len(grp) > maxl or any(stringWidth(g_, "Helvetica-Bold", psz) > 92 * K for g_ in grp):
            psz = p0
            while True:
                pls = [ln_ for g_ in grp for ln_ in simpleSplit(g_, "Helvetica-Bold", psz, 92 * K)]
                if len(pls) <= maxl or psz <= 8.5:
                    break
                psz -= 0.5
        else:
            pls = grp
        pls = pls[:maxl]
        pstep = (psz + 2.5) / K
        for k, ln in enumerate(pls):
            T(103, y + k * pstep, ln, psz, "Helvetica-Bold", INK, maxw=92)
        for k, ln in enumerate(lines):
            T(212, y + k * 19, ln, 13 if n <= 6 else 11.5, "Helvetica-Bold", INK, maxw=405)
        y += max(step, 19 * len(lines) + 8, pstep * len(pls) + 6)
    T(671, 668, wtxt(d, "weight"), 12, "Helvetica-Bold", INK, "c", maxw=86)
    T(765, 668, wtxt(d, "cweight"), 12, "Helvetica-Bold", INK, "c", maxw=86)
    T(718, 866, d["ftype"], 25, "Helvetica-Bold", INK, "c", maxw=170)   # TBB / To Pay / Paid: Weight ke dono column ke beech, sabse niche
    # footer
    # Invoice aur Value: label ke saamne chhota box, dono upar-neeche
    T(5, 914, "Invoice", 9.5); R(62, 892, 330, 926)
    T(70, 914, d.get("invoice", ""), 12, "Helvetica-Bold", INK, maxw=252)
    T(5, 958, "Value", 9.5); R(62, 936, 330, 970)
    T(70, 958, d["value"], 12, "Helvetica-Bold", INK, maxw=252)
    try:    # QR code (LR details)
        mat = qr_matrix(lr_qr_payload(d)); nq = len(mat); qs = 108.0; cq = qs / nq; qx, qy = 465, 893
        c.setFillColorRGB(0, 0, 0)
        for r_, row_ in enumerate(mat):
            for k_, v_ in enumerate(row_):
                if v_:
                    c.rect(X(qx + k_ * cq), Y(qy + (r_ + 1) * cq), cq * K + 0.15, cq * K + 0.15, stroke=0, fill=1)
        T(qx + qs / 2, 1016, "Scan to open LR", 7.5, "Helvetica-Bold", (0, 0, 0), "c")
    except Exception:
        pass
    T(640, 968, "Signature of Booking Official ...............................................", 9.5)
    _sg = asset_bytes("signature") if d.get("sign", True) else None
    if _sg:
        c.drawImage(ImageReader(io.BytesIO(_sg)), X(805), Y(964), 205 * K, 76 * K, preserveAspectRatio=True, anchor="c", mask="auto")
    T(5, 1000, "Goods accepted for carriage on the terms and conditions printed overleaf .", 8.5)
    c.save()
    return buf.getvalue()
'''
exec(compile(_PDF_SRC, 'pdf_code', 'exec'), globals())

def asset_bytes(kind):
    """Logo / signature. SaaS: har tenant ka apna (database mein). Purani company aur laptop: logo.png / signature.png."""
    if SAAS:
        t = TENANT_CTX.get("tenant")
        if not t:
            return None
        cache = TENANT_CTX.setdefault("assets", {}) if not TS else st.session_state.setdefault("_assets", {})
        if kind not in cache:
            b = None
            try:
                b = billing.tenant_asset_public(_app_pool(), t["id"], kind)
            except Exception:
                pass
            if not b and t.get("inherit_secrets"):
                p = LOGO if kind == "logo" else SIGN
                b = open(p, "rb").read() if os.path.exists(p) else None
            cache[kind] = b
        return cache[kind]
    p = LOGO if kind == "logo" else SIGN
    return open(p, "rb").read() if os.path.exists(p) else None

def prep_png(data, ink=None, max_w=700):
    """Logo/signature ki photo ko transparent PNG banata hai (light ya kaale background se)."""
    from PIL import Image, ImageFilter, ImageDraw
    im = Image.open(io.BytesIO(data))
    im.load()
    if im.width > 1100:
        im = im.resize((1100, int(im.height * 1100 / im.width)), Image.LANCZOS)
    if im.mode in ("RGBA", "LA") and im.getchannel("A").getextrema()[0] < 250:
        out = im.convert("RGBA")
    else:
        g = im.convert("L")
        mean = g.resize((1, 1), Image.BOX).getpixel((0, 0))
        if mean > 100:      # halka background (safed/copy ka kaagaz), gehri lakeer
            import numpy as np
            a = np.asarray(im.convert("RGB")).astype(np.float32)
            gg = a.mean(axis=2)
            gi = Image.fromarray(gg.astype(np.uint8))
            bg = np.asarray(gi.filter(ImageFilter.MaxFilter(23)).filter(ImageFilter.GaussianBlur(18))).astype(np.float32)
            al = np.clip((np.clip(bg - gg, 0, 255) - 38) / 45.0, 0, 1)
            al = al ** 0.7                               # halki lakeer thodi gehri
            strong = al > 0.8
            if ink:
                col = tuple(ink)                         # signature: tay kiya hua ink rang
            else:                                        # logo: photo ka apna rang (aam taur par kaala)
                col = tuple(int(x) for x in (np.median(a[strong], axis=0) if strong.sum() > 50 else (0, 0, 0)))
            out = Image.new("RGBA", im.size, col + (0,))
            out.putalpha(Image.fromarray((al * 255).astype(np.uint8)))
        else:               # kaala background, patli outline wali lakeer
            mask = g.point(lambda v: 255 if v > 8 else 0).filter(ImageFilter.MaxFilter(3))
            fl = mask.copy()
            ImageDraw.floodfill(fl, (0, 0), 128)
            filled = fl.point(lambda v: 0 if v == 128 else 255).filter(ImageFilter.MinFilter(3))
            alpha = filled.filter(ImageFilter.GaussianBlur(1.2))
            out = Image.new("RGBA", im.size, tuple(ink or (10, 25, 140)) + (0,))
            out.putalpha(alpha)
    box = out.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
    if box:
        m = 6
        out = out.crop((max(0, box[0] - m), max(0, box[1] - m), min(out.width, box[2] + m), min(out.height, box[3] + m)))
    if out.width > max_w:
        out = out.resize((max_w, int(out.height * max_w / out.width)), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()

# ---------- WhatsApp par PDF bhejna (Meta WhatsApp Cloud API) ----------
def wa_ready():
    return bool(S.get("WA_TOKEN") and S.get("WA_PHONE_ID"))

def wa_number(raw):
    n = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return "91" + n if len(n) == 10 else n

def send_wa(pdf_bytes, fname, to, caption, summary):
    """PDF ko WhatsApp par bhejta hai. WA_TEMPLATE ho to approved template (kabhi bhi chalta hai),
    warna seedha document (sirf tab jab samne wale ne pichhle 24 ghante mein business number ko message kiya ho)."""
    import requests
    ver = S.get("WA_API_VERSION", "v25.0")
    base = f"https://graph.facebook.com/{ver}/{S['WA_PHONE_ID']}"
    head = {"Authorization": "Bearer " + str(S["WA_TOKEN"])}
    r = requests.post(base + "/media", headers=head, timeout=60,
                      data={"messaging_product": "whatsapp", "type": "application/pdf"},
                      files={"file": (fname, pdf_bytes, "application/pdf")})
    if r.status_code >= 300:
        raise RuntimeError("PDF upload fail: " + r.text[:300])
    media_id = r.json()["id"]
    to = wa_number(to)
    if S.get("WA_TEMPLATE"):
        msg = {"messaging_product": "whatsapp", "to": to, "type": "template",
               "template": {"name": S["WA_TEMPLATE"], "language": {"code": S.get("WA_LANG", "en")},
                            "components": [
                                {"type": "header", "parameters": [{"type": "document", "document": {"id": media_id, "filename": fname}}]},
                                {"type": "body", "parameters": [{"type": "text", "text": summary}]}]}}
    else:
        msg = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "document",
               "document": {"id": media_id, "filename": fname, "caption": caption}}
    r = requests.post(base + "/messages", headers=head, json=msg, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(r.text[:400])
    return r.json()

def wa_after_download(pdf_bytes, fname, to, caption, summary):
    try:
        send_wa(pdf_bytes, fname, to, caption, summary)
        st.session_state["msg2"] = ("success", f"PDF WhatsApp par {wa_number(to)} ko bhej diya gaya.")
    except Exception as e:
        st.session_state["msg2"] = ("error", f"WhatsApp par nahi gaya: {e}")

MIME = {"wav": "audio/wav", "mp3": "audio/mp3", "m4a": "audio/aac", "aac": "audio/aac",
        "ogg": "audio/ogg", "opus": "audio/ogg", "oga": "audio/ogg", "flac": "audio/flac"}

def do_fill():
    ss = st.session_state
    text = ss.get("spoken", "").strip()
    up, mic = ss.get("upl"), ss.get("mic")
    src = up or mic
    try:
        if SAAS:   # limit / expiry par voice-to-LR band (server se check)
            _s = TS.state()
            if _s.get("blocked"):
                ss["msg"] = ("error", BillingError(_s["block_reason"]).message)
                return
        if not (S.get("GEMINI_API_KEY") or S.get("ANTHROPIC_API_KEY")):
            ss["msg"] = ("error", "API key nahi mili. .streamlit/secrets.toml mein GEMINI_API_KEY daalein, phir app dobara chalayein. Tab tak form haath se bhar sakte hain.")
            return
        if src is not None:
            data = src.getvalue()
            h = hash(data)
            if ss.get("last_audio") != h or not text:
                ext = (src.name.rsplit(".", 1)[-1].lower() if up else "wav")
                mime = MIME.get(ext, "audio/wav")
                fname = "voice." + ("ogg" if ext in ("opus", "oga") else ext)
                ss["spoken"] = text = transcribe(data, mime, fname)
                ss["last_audio"] = h
        if not text:
            ss["msg"] = ("warning", "Pehle bolein, audio file upload karein ya likhein.")
            return
        filled = apply(extract(text))
        empty = [LABEL[k] for k in KEYS if not ss["f_" + k] and k != "lr_no"]
        if not get_items(ss):
            empty.insert(0, "Items")
        if filled:
            m = f"{len(filled)} field bhare: " + ", ".join(filled) + "."
            if empty:
                m += " Baaki haath se bharein: " + ", ".join(empty) + "."
            ss["msg"] = ("success", m + " Check karke theek karein.")
        else:
            ss["msg"] = ("warning", "Awaaz/text mein koi field nahi mila. Form haath se bhar sakte hain, ya dobara bolkar dekhein.")
    except Exception as e:
        ss["msg"] = ("error", f"Error: {e}")

def add_item():
    if st.session_state["n_items"] < MAXI:
        st.session_state["n_items"] += 1

def del_item():
    n = st.session_state["n_items"]
    if n > 1:
        for p in ("ipk", "ipack", "idesc"):
            st.session_state[f"f_{p}_{n - 1}"] = ""
        st.session_state["n_items"] = n - 1

def _lr_key_del(key):
    """Edit mein LR ka number badla (ya purane number mein space tha) to purani entry hatao."""
    sb = _sb()
    if sb:
        import requests
        _chk(requests.delete(sb[0] + "/rest/v1/" + "lr_store", headers=sb[1], params={"lr_no": "eq." + str(key)}, timeout=20))
    else:
        with db() as c:
            c.execute("delete from lr where lr_no=?", (str(key),))
    st.cache_data.clear()


def save_current(d, auto=False):
    """LR ko save/update karta hai. auto=True: PDF download par apne aap."""
    ss = st.session_state
    no = str(d.get("lr_no", "")).strip()
    d = dict(d, lr_no=no)   # LR number ke aage-peeche ka space hata do
    _old_edit = ss.get("edit_lr")
    if not no or not d["consignor"] or not d["consignee"]:
        ss["msg2"] = ("warning" if auto else "error", "LR No, Consignor aur Consignee zaroori hain" + (" - isliye LR save nahi hua." if auto else "."))
        return False
    try:
        if lr_exists(no) and _norm_no(_old_edit) != _norm_no(no):
            ss["msg2"] = ("error", f"LR {no} pehle se saved hai, naya save nahi hua. LR number badlein, ya 'Saved LR' se use edit karein.")
            return False
        was = _norm_no(_old_edit) == _norm_no(no)
        lr_save(d)
        if str(_old_edit or "").strip() and str(_old_edit) != no:   # number badla / purane mein space tha
            try:
                _lr_key_del(_old_edit)
            except Exception:
                pass
        ss["edit_lr"] = no
        ss["msg2"] = ("success", f"LR {no} " + ("update ho gaya." if was else "save ho gaya."))
        return True
    except Exception as e:
        ss["msg2"] = ("error", f"LR save nahi hua: {e}")
        return False

def _auto_dl(data, fname, mime="application/pdf"):
    """Save ke baad PDF apne aap download (browser mein)."""
    import streamlit.components.v1 as components, time as _t
    b64 = base64.b64encode(data).decode()
    components.html(f"""<!-- {_t.time()} --><script>
(function(){{ const s = atob("{b64}"); const a = new Uint8Array(s.length); for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i);
let W = window; try {{ if (window.parent && window.parent.document) W = window.parent; }} catch (e) {{}}
const l = W.document.createElement("a"); l.href = W.URL.createObjectURL(new W.Blob([a], {{type: "{mime}"}})); l.download = {json.dumps(fname)};
l.style.display = "none"; W.document.body.appendChild(l); l.click(); setTimeout(() => l.remove(), 2000); }})();
</script>""", height=0)

def _defer_cb(key):
    """Button ka kaam agle run mein (taaza details ke saath) - taaki aakhri bhara box bhi save/PDF mein aaye."""
    st.session_state["_defer"] = key

def _run_defer(key, cb, args=(), dl=None):
    ss = st.session_state
    if dl is not None and ss.get("_autodl") == key:
        ss.pop("_autodl", None)
        _auto_dl(dl[0], dl[1])
        st.download_button("⬇️ PDF download na hui ho to yahan dabayein", dl[0], file_name=dl[1], mime="application/pdf",
                           use_container_width=True, key="again_" + key)
    if ss.get("_defer") != key:
        return
    ss.pop("_defer", None)
    for m in ("msg2", "bmsg"):
        ss.pop(m, None)
    _before = {k: ss[k] for k in list(ss.keys()) if str(k).startswith(("msg", "bmsg"))}
    g = globals()
    _ob = g.get("open_bill_cb")
    if _ob:   # bill page kholna agle run ki shuruaat mein (menu ban chuka hai)
        g["open_bill_cb"] = lambda no, *a, **k: ss.__setitem__("_open_bill_next", no)
    try:
        r = cb(*args)
    finally:
        if _ob:
            g["open_bill_cb"] = _ob
    ok = r is True or (r is None and any(str(k).startswith(("msg", "bmsg")) and isinstance(v, (tuple, list)) and v and v[0] == "success"
                                         and _before.get(k) is not v for k, v in ss.items()))
    if dl is not None and ok:
        ss["_autodl"] = key
    st.rerun()

def dl_cb(d, *wa):
    save_current(d, auto=True)
    if wa:
        wa_after_download(*wa)

def edit_lr_cb(d):
    for _pick_clear_ in ("consignor", "consignee", "frm", "to"):
        st.session_state["pick_" + _pick_clear_] = None
    ss = st.session_state
    for k in KEYS:
        ss["f_" + k] = str(d.get(k, "") or "")
    items = d.get("items") or []
    ss["n_items"] = max(1, min(len(items), MAXI))
    for i in range(MAXI):
        it = items[i] if i < len(items) else {}
        ss[f"f_ipk_{i}"] = str(it.get("packages", "") or "")
        ss[f"f_ipack_{i}"] = str(it.get("packing", "") or "")
        ss[f"f_idesc_{i}"] = str(it.get("descr", "") or "")
    ss["f_ftype"] = d.get("ftype") if d.get("ftype") in ("TBB", "To Pay", "Paid") else "TBB"
    ss["f_wunit"] = d.get("wunit") if d.get("wunit") in ("KG", "MT", "Fixed") else "KG"
    ss["f_cunit"] = d.get("cunit") if d.get("cunit") in ("KG", "MT", "Fixed") else "KG"
    ss["f_sign"] = bool(d.get("sign", True))
    try:
        ss["f_date"] = dt.date.fromisoformat(str(d.get("date")))
    except ValueError:
        ss["f_date"] = dt.date.today()
    ss["edit_lr"] = d["lr_no"]
    ss["page"] = "Naya LR"

def reset_form():
    for _pick_clear_ in ("consignor", "consignee", "frm", "to"):
        st.session_state["pick_" + _pick_clear_] = None
    st.session_state["edit_lr"] = None
    st.session_state["n_items"] = 1
    for i in range(MAXI):
        for p in ("ipk", "ipack", "idesc"):
            st.session_state[f"f_{p}_{i}"] = ""
    for k in KEYS:
        st.session_state["f_" + k] = ""
    st.session_state["f_ftype"] = "TBB"
    st.session_state["f_wunit"] = "KG"; st.session_state["f_cunit"] = "KG"
    st.session_state["spoken"] = ""
    st.session_state["last_audio"] = None

# ---------- SaaS: Draft / Finalize / Update (quota database mein check hota hai) ----------
def _saas_after_save(d):
    uncache("sub", "lr:", "lrlist", "parties")
    try:
        TS.add_parties([d.get("consignor"), d.get("consignee")])
    except Exception:
        pass

def saas_draft_cb(d):
    ss = st.session_state
    try:
        uncache("lr:", "lrlist")
        TS.save_draft(lr_pack(d))
        ss["edit_lr"] = d["lr_no"]
        ss["msg2"] = ("success", f"LR {d['lr_no']} draft mein save hua (quota count nahi hua). PDF ke liye Finalize karein.")
    except BillingError as e:
        ss["msg2"] = ("error", e.message)

def saas_finalize_cb(d):
    ss = st.session_state
    data = lr_pack(d)
    try:
        make_pdf(data)          # PDF na bane to LR count bhi nahi hota
    except Exception as e:
        ss["msg2"] = ("error", f"LR ka PDF nahi bana, isliye LR final/count nahi hua: {e}")
        return
    try:
        r = TS.finalize_lr(data)
        _saas_after_save(d)
        ss["edit_lr"] = d["lr_no"]
        ss["msg2"] = ("success", f"✅ LR {d['lr_no']} final ho gaya. Is cycle mein {r['lr_used']} / {r['total_allowance']} LR "
                                 f"({r['remaining']} bache). Ab PDF / WhatsApp karein.")
        if r.get("new_alert"):
            ss["alert_toast"] = r["new_alert"]
    except BillingError as e:
        uncache("sub", "lr:")
        ss["msg2"] = ("error", e.message)

def saas_update_cb(d):
    ss = st.session_state
    try:
        make_pdf(lr_pack(d))
        TS.update_final_lr(lr_pack(d))
        _saas_after_save(d)
        ss["msg2"] = ("success", f"LR {d['lr_no']} update ho gaya (dobara count nahi hua). Naya PDF download karein.")
    except BillingError as e:
        ss["msg2"] = ("error", e.message)
    except Exception as e:
        ss["msg2"] = ("error", f"LR update nahi hua: {e}")

def saas_wa_cb(*wa):
    if wa:
        wa_after_download(*wa)

def go_subscription(intent=None):
    st.session_state["page"] = "Subscription"
    if intent:
        st.session_state["sub_intent"] = intent

def logout():
    st.session_state.clear()

def _same_lr(a, b):
    return json.dumps(lr_pack(a), sort_keys=True, ensure_ascii=False) == json.dumps(lr_pack(b), sort_keys=True, ensure_ascii=False)

# ---------- QR viewer: QR scan karne par LR khulta hai ----------
if "lr" in st.query_params:
    try:
        _tc = st.query_params.get("t") or None
        if SAAS:
            _t = billing.tenant_public(_app_pool(), _tc)
            if not _t:
                raise ValueError("tenant nahi mila")
            TENANT_CTX["tenant"] = dict(_t)
        _d = lr_from_token(str(st.query_params["lr"]), _tc)
        st.title("🚚 " + (cfg("COMPANY_NAME") or "LR"))
        st.subheader(f"LR No: {_d['lr_no']}")
        _pdf = make_pdf(_d)
        _png = pdf_to_png(_pdf)
        if _png:
            st.image(_png, use_container_width=True)
        else:
            st.info(f"{_d['frm']} se {_d['to']} | {_d['consignor']} -> {_d['consignee']} | Truck {_d['truck']}")
        st.download_button("📄 LR PDF download karein", _pdf, file_name=pdf_name(_d), mime="application/pdf",
                           use_container_width=True, type="primary")
    except Exception:
        st.error("Ye LR link sahi nahi hai ya badal diya gaya hai. Nayi QR scan karein.")
    st.stop()

def legacy_actions(d):
    b1, b2, b3 = st.columns(3)
    editing = st.session_state.get("edit_lr")
    b1.button("💾 Update LR" if editing else "💾 Save LR", use_container_width=True, on_click=save_current, args=(d,))
    pdf = make_pdf(d)
    fname = pdf_name(d)
    wa_to = cfg("WA_TO", "918085848888")
    if wa_ready() and wa_number(wa_to):
        st.checkbox(f"📲 PDF download karte hi WhatsApp par {wa_number(wa_to)} ko bhejein", value=True, key="f_wa")
    send = wa_ready() and wa_number(wa_to) and st.session_state.get("f_wa", True)
    if send:
        summary = f"{d['lr_no']} | {d['frm']} se {d['to']} | {d['consignor']}"[:200]
        caption = f"LR No: {d['lr_no']}\n{d['frm']} to {d['to']}\nConsignor: {d['consignor']}\nConsignee: {d['consignee']}\nTruck: {d['truck']}\nGoods: {d['packages']} {d['packing']} {d['descr']}"
        b2.button("📄 PDF + WhatsApp", use_container_width=True, key='dfr988', on_click=_defer_cb, args=('dfr988',))
        _run_defer('dfr988', dl_cb, (d, pdf, fname, wa_to, caption, summary), dl=(pdf, fname))
    else:
        b2.button("📄 PDF", use_container_width=True, key='dfr991', on_click=_defer_cb, args=('dfr991',))
        _run_defer('dfr991', dl_cb, (d,), dl=(pdf, fname))
        if not wa_ready():
            st.caption("WhatsApp par apne aap bhejne ke liye secrets mein WA_TOKEN aur WA_PHONE_ID daalein.")
    try:
        b3.download_button("🔳 QR (PNG)", qr_png(lr_qr_payload(d)), file_name=f"{d['lr_no']}_QR.png", mime="image/png", use_container_width=True)
    except Exception as e:
        b3.caption(f"QR nahi bana: {e}")
    if "msg2" in st.session_state:
        kind, txt = st.session_state.pop("msg2")
        getattr(st, kind)(txt)

def _wa_bits(d):
    summary = f"{d['lr_no']} | {d['frm']} se {d['to']} | {d['consignor']}"[:200]
    caption = f"LR No: {d['lr_no']}\n{d['frm']} to {d['to']}\nConsignor: {d['consignor']}\nConsignee: {d['consignee']}\nTruck: {d['truck']}\nGoods: {d['packages']} {d['packing']} {d['descr']}"
    return caption, summary

def _wa_default():
    return "918085848888" if (not SAAS or (TENANT_CTX.get("tenant") or {}).get("inherit_secrets")) else ""

def final_lr_downloads(stored, key=""):
    """PDF / WhatsApp / QR - hamesha database mein SAVED final LR se (form se nahi), taaki bina count naya LR na bane."""
    b2, b3 = st.columns(2)
    _k = hashlib.sha1(json.dumps(lr_pack(stored), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    pdf = cached("pdf:" + _k, lambda: make_pdf(stored)) if SAAS else make_pdf(stored)
    fname = pdf_name(stored)
    wa_to = cfg("WA_TO", _wa_default())
    if wa_ready() and wa_number(wa_to):
        st.checkbox(f"📲 PDF download karte hi WhatsApp par {wa_number(wa_to)} ko bhejein", value=True, key="f_wa" + key)
    if wa_ready() and wa_number(wa_to) and st.session_state.get("f_wa" + key, True):
        caption, summary = _wa_bits(stored)
        b2.download_button("📄 PDF + WhatsApp", pdf, file_name=fname, mime="application/pdf", use_container_width=True,
                           on_click=saas_wa_cb, args=(pdf, fname, wa_to, caption, summary), key="dl" + key)
    else:
        b2.download_button("📄 PDF", pdf, file_name=fname, mime="application/pdf", use_container_width=True, key="dl" + key)
    try:
        _qr = cached("qr:" + _k, lambda: qr_png(lr_qr_payload(stored))) if SAAS else qr_png(lr_qr_payload(stored))
        b3.download_button("🔳 QR (PNG)", _qr, file_name=f"{stored['lr_no']}_QR.png",
                           mime="image/png", use_container_width=True, key="qr" + key)
    except Exception as e:
        b3.caption(f"QR nahi bana: {e}")

def saas_actions(d):
    ss = st.session_state
    no = str(d.get("lr_no", "")).strip()
    rec = None
    if no:
        try:
            rec = cached("lr:" + no, lambda: TS.lr_get(no))
        except Exception as e:
            st.error(f"LR check nahi hua: {e}")
    is_final = bool(rec and rec["status"] == "final")
    mine = ss.get("edit_lr") == no
    if is_final and not mine:
        st.warning(f"LR {no} pehle se final hai. Naya LR number lein, ya 'Saved LR' se ise kholein.")
    b1, b2 = st.columns(2)
    if is_final:
        b1.button("💾 Update LR (count nahi hoga)", use_container_width=True, on_click=saas_update_cb, args=(d,),
                  disabled=not mine)
    else:
        b1.button("📝 Draft save (count nahi hoga)", use_container_width=True, on_click=saas_draft_cb, args=(d,))
        b2.button("✅ Finalize LR (1 LR count hoga)", type="primary", use_container_width=True,
                  on_click=saas_finalize_cb, args=(d,))
    if "msg2" in ss:
        kind, txt = ss.pop("msg2")
        getattr(st, kind)(txt)
    if is_final and mine:
        stored = _from_row(rec)
        if not _same_lr(d, stored):
            st.info("Form mein badlav abhi save nahi hue - PDF pichhle saved LR ka banega. Badlav ke liye 'Update LR' dabayein.")
        final_lr_downloads(stored)
    elif not is_final:
        st.caption("PDF, WhatsApp aur QR, LR Finalize hone ke baad milenge. Draft LR quota mein count nahi hota.")

# ---------- SOFTWARE_ACCESS (Secrets): "on" / "off" - poora software chalu ya band ----------
def access_on():
    """Secrets mein SOFTWARE_ACCESS na ho to chalu. off / false / no / 0 / band = band."""
    v = next((v for k, v in S.items() if str(k).strip().upper() == "SOFTWARE_ACCESS"), "on")
    return str(v).strip().lower() not in ("off", "false", "no", "0", "band", "stop", "disabled")

def access_off_msg():
    st.error("🔒 Software ka access abhi band hai.")
    st.info(str(S.get("ACCESS_MESSAGE") or "Dobara chalu karwane ke liye SSG Softech Solution se sampark karein: 9993199719"))
    st.caption("Aapka saara data surakshit hai.")

if not SAAS and not access_on():
    st.title("🚚 " + (cfg("COMPANY_NAME") or "Voice LR"))
    access_off_msg()
    st.stop()

# ---------- SaaS: payment wapsi (Razorpay), login, SN Admin ----------
if SAAS:
    if "razorpay_payment_link_id" in st.query_params:
        saas_ui.payment_callback_page(S, _app_pool())
        st.stop()
    _auth = st.session_state.get("auth")
    if not _auth:
        try:
            saas_ui.login_page(S, _app_pool())
        except Exception as e:
            st.error(f"Database se connect nahi ho paya: {e}")
        st.stop()
    if _auth["kind"] == "admin":
        saas_ui.admin_panel(billing.AdminService(_admin_pool(), _auth["username"]), S, logout)
        st.stop()
    if not access_on():      # sab customers band; SN Admin ka login chalu rehta hai
        access_off_msg()
        st.button("🚪 Logout", on_click=logout)
        st.stop()
    TS = billing.TenantService(_app_pool(), _auth["tenant_id"], actor=_auth["username"])
    try:
        TENANT_CTX["tenant"] = cached("tenant", lambda: dict(TS.tenant() or {}))
        _sub_old = (_cache().get("sub") or (0, {}))[1]
        SUB = cached("sub", TS.state, ttl=10 if _sub_old.get("blocked") else 60)
    except Exception as e:
        st.error(f"Account load nahi hua: {e}")
        st.button("🚪 Logout", on_click=logout)
        st.stop()
    if not TENANT_CTX["tenant"].get("is_active", False):
        st.error(BillingError("TENANT_INACTIVE").message)
        st.button("🚪 Logout", on_click=logout)
        st.stop()
    with st.sidebar:
        st.markdown(f"**{billing.BRAND}**")
        st.write(cfg("COMPANY_NAME") or TENANT_CTX["tenant"].get("name"))
        if SUB.get("has_subscription"):
            _till = (f"Trial khatam {saas_ui._d(SUB['cycle_end'])}" if SUB.get("plan_code") == "TRIAL"
                     else f"valid till {saas_ui._d(SUB['expiry_date'])}")
            st.caption(f"{SUB['plan_name']} · {SUB['lr_used']}/{SUB['total_allowance']} LR · {_till}")
            st.progress(min(float(SUB["usage_pct"]) / 100, 1.0))
        saas_ui.change_password_box(TS, _auth)
        st.button("🚪 Logout", on_click=logout, use_container_width=True)
    if "welcome" in st.session_state:
        st.success(st.session_state.pop("welcome"))
    if "alert_toast" in st.session_state:
        saas_ui.toast_alert(st.session_state.pop("alert_toast"))

init()

# ---------- UI ----------
st.title("🎤 बोलकर या फॉर्म भरकर LR बनाएं")
with st.expander("📲 Mobile par icon banayein – baar baar WhatsApp mein link na dhoondhein"):
    st.markdown(
        "Ek baar ye kar lein, phir mobile ki screen par software ka **icon** ban jayega. Us par tap karte hi software seedha khulega.\n\n"
        "**Android (Chrome):**\n"
        "1. Ye software **Chrome** mein kholein (WhatsApp ke andar khula ho to upar ⋮ dabakar **Open in Chrome** chunein).\n"
        "2. Chrome mein upar daayein **⋮ (teen dot)** dabayein.\n"
        "3. **Add to Home screen** (ya *Home screen par jodein*) dabayein, naam rakhein, phir **Add**.\n\n"
        "**iPhone (Safari):**\n"
        "1. Ye software **Safari** mein kholein.\n"
        "2. Neeche **Share ⬆️** button dabayein.\n"
        "3. **Add to Home Screen** chunkar **Add** dabayein.\n\n"
        "💡 Computer par: Chrome mein upar address bar ke paas ⭐ dabakar bookmark kar lein, ya ⋮ → *Cast, save and share* → **Install page as app**."
    )
st.caption(cfg("COMPANY_NAME"))
# ===================== TURANT DELETE + "WAPAS LAAYEIN" + HAR LINE MEIN EDIT / DELETE =====================
# Ek click = delete (kuch poochha nahi jaata). Usi page par "Wapas laayein" se entry jaisi thi waisi hi laut aati hai.
def _norm_no(no):
    return str(no or "").strip().upper()

HAS_BTN = hasattr(st.column_config, "ButtonColumn")   # list ke andar button (naya Streamlit)
CLICK = "👉 Har line ke aakhir mein ✏️ Edit aur 🗑️ Delete hai (mobile par list ko side mein khiskayein)." if HAS_BTN else "👆 Line par click karein, neeche Edit aur Delete aayega."
_FULL = {"width": "stretch"} if tuple(int(x) for x in re.findall(r"\d+", st.__version__)[:2]) >= (1, 52) else {"use_container_width": True}

def _can_del():
    return not SAAS

def _row_url(sb):
    return sb[0] + "/rest/v1/lr_store"

def _row_get(key):
    """Database ki ek poori line jaisi hai waisi (na ho to None)."""
    sb = _sb(); key = str(key)
    if sb:
        import requests
        r = requests.get(_row_url(sb), headers=sb[1], params={"select": "lr_no,data,updated", "lr_no": "eq." + key}, timeout=20)
        _chk(r); j = r.json()
        return j[0] if j else None
    with db() as c:
        if key.startswith("__"):
            r = c.execute("select v from settings where k=?", (key,)).fetchone()
            return {"data": r[0]} if r else None
        c.row_factory = sqlite3.Row
        r = c.execute("select * from lr where lr_no=?", (key,)).fetchone()
        return dict(r) if r else None

def _row_put(key, row):
    sb = _sb(); key = str(key)
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        _chk(requests.post(_row_url(sb), headers=h, params={"on_conflict": "lr_no"}, json={"lr_no": key, "data": row["data"], "updated": row["updated"]}, timeout=20))
        return
    with db() as c:
        if key.startswith("__"):
            c.execute("insert or replace into settings(k, v) values(?,?)", (key, row["data"]))
        else:
            ks = list(row)
            c.execute(f"insert or replace into lr({','.join(ks)}) values({','.join('?' * len(ks))})", [row[k] for k in ks])

def _row_del(key):
    sb = _sb(); key = str(key)
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "return=representation"
        r = requests.delete(_row_url(sb), headers=h, params={"lr_no": "eq." + key}, timeout=20)
        _chk(r)
        if not r.json():
            raise RuntimeError("Supabase ne entry nahi hatayi")
        return
    with db() as c:
        c.execute("delete from settings where k=?" if key.startswith("__") else "delete from lr where lr_no=?", (key,))

def _row_edit(ops, key, fn):
    """Line ka data badlo; purani line 'Wapas laayein' ke liye yaad rakho."""
    r = _row_get(key)
    if not r or not r.get("data"):
        raise RuntimeError(f"{key} nahi mila")
    ops.append((key, r)); d = json.loads(r["data"]); fn(d)
    n = dict(r, data=json.dumps(d, ensure_ascii=False))
    if not str(key).startswith("__"):
        n["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if _sb() else dt.datetime.now().isoformat(timespec="seconds")
    _row_put(key, n)

def _row_drop(ops, key):
    r = _row_get(key)
    if not r:
        raise RuntimeError("ye entry ab list mein nahi hai")
    ops.append((key, r)); _row_del(key)

def _undo_ops(ops):
    for o in reversed(ops):
        if callable(o):
            o()
        else:
            _row_put(*o)

def _fresh():
    """Delete / wapas ke baad har list taaza ho."""
    st.cache_data.clear()
    pass

def _all_lr():
    return lr_all()

def _bill_auto(ds):
    """Bill ke wo khaane jo LR se apne aap bharte hain."""
    if not ds:
        return {}
    uniq = lambda vs: ", ".join(dict.fromkeys(str(v) for v in vs if v)); nos = ", ".join(str(x["lr_no"]) for x in ds)
    return {"dn": nos, "disp_doc": nos, "dn_date": str(ds[0].get("date", "")), "vehicle": uniq(x.get("truck", "") for x in ds), "dest": uniq(x.get("to", "") for x in ds)}

def _bill_unlink(inv, lrs, ops):
    pass

def _bill_del(rows, main, ops):
    """Bill hatao. LR rehte hain."""
    n = _norm_no(main["lr_no"]); inv = str((main.get("bill") or {}).get("inv_no", ""))
    for x in rows:
        if _norm_no((x.get("billed_in") or {}).get("lr")) == n:
            _row_edit(ops, x["lr_no"], lambda d: d.pop("billed_in", None))
    _row_edit(ops, main["lr_no"], lambda d: d.pop("bill", None))
    _bill_unlink(inv, [], ops)
    return inv

def _trim(x):
    return f"{x:.2f}".rstrip("0").rstrip(".") if x else ""

def _bill_drop(rows, main, n, ops):
    """Kai LR wale bill se ek LR nikaalo; bill baaki LR ka bana rehta hai. Bill hi hat gaya to uska number lautata hai."""
    b = json.loads(json.dumps(main["bill"])); by = {_norm_no(x["lr_no"]): x for x in rows}; m = _norm_no(main["lr_no"])
    own = "rows" if b.get("rows") else "lines"
    ls = b["rows"] if own == "rows" else bill_lines(main, b)
    keep = [x for x in ls if _norm_no(x.get("lr_no")) != n]
    left = [by[k] for k in dict.fromkeys(_norm_no(x.get("lr_no")) for x in keep) if k in by and (k == m or not by[k].get("bill"))]
    if not keep or not left:
        return _bill_del(rows, main, ops)
    head = main if m != n else left[0]
    if own == "rows":
        b["rows"] = keep
    else:
        was = _bill_auto([by[_norm_no(x.get("lr_no"))] for x in ls if _norm_no(x.get("lr_no")) in by]); now = _bill_auto(left)
        for k, v in now.items():      # haath se badla hua mat chhedo
            if k in b and str(b.get(k) or "").strip().upper() == str(was.get(k) or "").strip().upper():
                b[k] = v
        b["lines"] = keep; b["lrs"] = [str(x.get("lr_no")) for x in keep]
        for k in ("rate", "runit", "descr", "hamali", "extra", "fr", "oth", "pickup"):
            if k in b:
                b[k] = keep[0].get(k, "")
        if "qty" in b:
            b["qty"] = keep[0].get("qty", "") if len(keep) == 1 else qty_total(keep)
        b["amount"] = _trim(round(sum(num(x.get("amount")) + sum(num(x.get(k)) for k in ()) for x in keep), 2))
    h = _norm_no(head["lr_no"])
    for x in [main] if h == m else left if own == "lines" else [head]:
        def fn(d, me=_norm_no(x["lr_no"]) == h):
            if me:
                d["bill"] = b; d.pop("billed_in", None)
            else:
                d.pop("bill", None); d["billed_in"] = {"inv_no": b.get("inv_no", ""), "lr": head["lr_no"]}
        _row_edit(ops, x["lr_no"], fn)
    return ""

def _lr_unlink(n, ops):
    """LR se judi payment / kharcha / challan ka link hatao. Paisa hisab mein rehta hai."""
    return ""

def _bill_of(rows, n):
    """LR n jis bill mein hai, us bill wali LR (ya None)."""
    d = next((x for x in rows if _norm_no(x["lr_no"]) == n), None) or {}
    if (d.get("bill") or {}).get("inv_no"):
        return d
    k = _norm_no((d.get("billed_in") or {}).get("lr"))
    return next((x for x in rows if x.get("bill") and ((k and _norm_no(x["lr_no"]) == k) or
                 any(_norm_no(y.get("lr_no")) == n for y in x["bill"].get("rows") or [] if isinstance(y, dict)))), None)

def _lr_del(no, ops):
    """Ek LR hatao; bill mein ho to bill se bhi nikal jaata hai (akela LR ho to bill bhi)."""
    n = _norm_no(no); d = next((x for x in lr_all() if _norm_no(x["lr_no"]) == n), None)
    if not d:
        raise RuntimeError("ye LR ab list mein nahi hai")
    rows = _all_lr(); more = ""
    me = _row_get(d["lr_no"])
    if not me:
        raise RuntimeError("ye LR ab list mein nahi hai")
    ops.append((d["lr_no"], me))
    main = _bill_of(rows, n)
    if main:
        inv = str(main["bill"].get("inv_no", ""))
        more = f" Uska Bill {inv} bhi delete ho gaya." if _bill_drop(rows, main, n, ops) else f" Bill {inv} ab baaki LR ka hai."
    more += _lr_unlink(n, ops) or ""
    _row_del(d["lr_no"])
    return more

def _party_del(k, ops):
    p = json.loads(kv_get(PARTY_KEY) or "{}")
    if k not in p:
        raise RuntimeError("ye party ab list mein nahi hai")
    rec = p.pop(k); kv_set(PARTY_KEY, json.dumps(p, ensure_ascii=False))
    def back():
        q = json.loads(kv_get(PARTY_KEY) or "{}"); q.setdefault(k, rec); kv_set(PARTY_KEY, json.dumps(q, ensure_ascii=False))
    ops.append(back)
    return f"Party {rec.get('name', k)} delete ho gayi."

def _reg_del(v, ops):
    idx, no = v; rows = json.loads(kv_get(REG_KEY) or "[]")
    if not (0 <= idx < len(rows) and _norm_no(rows[idx].get("lr_no")) == _norm_no(no)):
        idx = next((i for i, r in enumerate(rows) if _norm_no(r.get("lr_no")) == _norm_no(no)), -1)
    if idx < 0:
        raise RuntimeError("ye entry ab register mein nahi hai")
    rec = rows.pop(idx); reg_manual_save(rows); st.session_state["rg_edit"] = None
    def back():
        rs = json.loads(kv_get(REG_KEY) or "[]"); rs.insert(min(idx, len(rs)), rec); reg_manual_save(rs)
    ops.append(back)
    return f"LR {rec.get('lr_no')} register se delete ho gayi."

def _undo_cb():
    ss = st.session_state; u = ss.pop("undo", None)
    if not u:
        return
    try:
        if u["lr"] and _row_get(u["lr"]):
            raise RuntimeError(f"LR {u['lr']} number se nayi LR ban chuki hai")
        _undo_ops(u["ops"]); ss["delmsg"] = ("success", "Wapas aa gaya.")
    except Exception as e:
        ss["undo"] = u; ss["delmsg"] = ("error", f"Wapas nahi aaya: {e}.")
    _fresh(); ss["_tbl_gen"] = ss.get("_tbl_gen", 0) + 1

def _delete_cb(kind, no):
    ss = st.session_state; ops = []; lr = ""
    try:
        if not _can_del():
            raise PermissionError("delete sirf Super Admin kar sakta hai")
        if kind == "bill":
            rows = _all_lr(); main = next((x for x in lr_all() if _norm_no(x["lr_no"]) == _norm_no(no) and x.get("bill")), None)
            if not main:
                raise RuntimeError("ye bill ab list mein nahi hai")
            msg = f"Bill {_bill_del(rows, main, ops)} delete ho gaya. Uske LR saved hain."
        elif kind == "party":
            msg = _party_del(no, ops)
            if ss.get("pt_pick") == no:
                ss["pt_pick"] = "__new__"; _pt_load_cb()
        elif kind == "reg":
            msg = _reg_del(no, ops)
        else:
            lr = str(no); msg = f"LR {no} delete ho gaya." + _lr_del(no, ops)
            if _norm_no(ss.get("edit_lr")) == _norm_no(no):
                reset_form()          # form mein khula tha - galti se dobara save na ho
    except Exception as e:
        try:   # beech mein ruka to jo badla tha use wapas karo
            _undo_ops(ops)
        except Exception:
            pass
        _fresh(); ss["delmsg"] = ("error", f"Delete nahi hua: {e}."); return
    _fresh()
    ss["undo"] = {"ops": ops, "msg": msg, "page": ss.get("page"), "lr": lr}
    ss["bill_lr"] = ss["b_for"] = None
    for k in ("b_pick", "lr_pick", "sb_pick", "b_open_no"):
        ss.pop(k, None)
    ss["lr_jump"] = ss["sb_jump"] = ""
    ss["_tbl_gen"] = ss.get("_tbl_gen", 0) + 1   # list ka purana selection hatao

def _del_msg():
    ss = st.session_state
    if "delmsg" in ss:
        k_, t_ = ss.pop("delmsg"); getattr(st, k_)(t_)
    u = ss.get("undo")
    if u and u["page"] != ss.get("page"):
        ss.pop("undo"); u = None
    if u:
        c1, c2 = st.columns([3, 1])
        c1.success("🗑️ " + u["msg"]); c2.button("↩️ Wapas laayein", key="undo_btn", on_click=_undo_cb, **_FULL)

def delete_ui(kind, no, label, note="", k=""):
    """Ek click = turant delete."""
    if _can_del():
        st.button(f"🗑️ {label} Delete karein", key=f"del_{kind}_{no}{k}", help=note or None, on_click=_delete_cb, args=(kind, no), **_FULL)

def _tbl_sig(df):
    """List badalte hi purana click hat jaaye - warna wahi line number doosri entry par lag jaata."""
    return f"{hashlib.md5(df.to_csv(index=False).encode('utf-8')).hexdigest()[:12]}_{st.session_state.get('_tbl_gen', 0)}"

def _click_wins(sel, jump, last):
    """List mein nayi line par click hua to upar likha purana number hata do."""
    ss = st.session_state
    if sel and sel != ss.get(last):
        ss[jump] = ""
    ss[last] = list(sel or [])

def _row_cb(ck, acts, which):
    c = st.session_state.get(ck)
    x = acts[c["row"]].get(which) if c and c["row"] < len(acts) else None
    if x and which == "d":
        _delete_cb(*x)
    elif x:
        x[0](*x[1])

def act_cols(df, acts, key):
    """Har line ke aakhir mein Edit aur Delete button. acts[i] = {"e": (function, args), "d": (kind, no)}, na ho to None."""
    sig = f"{key}_{_tbl_sig(df)}"
    if not HAS_BTN:
        return df, {}, sig
    df = df.copy(); cc = {}
    for w, h, lab in (("e", "Edit", "✏️ Edit"), ("d", "Delete", "🗑️ Delete")):
        if w == "d" and not _can_del() or not any(x and x.get(w) for x in acts):
            continue
        df[h] = [lab if x and x.get(w) else None for x in acts]
        cc[h] = st.column_config.ButtonColumn(h, width=92, type="secondary", key=f"{w}_{sig}", on_click=_row_cb, args=(f"{w}_{sig}", [x or {} for x in acts], w))
    return df, cc, sig

def pick_table(df, acts, key):
    acts = list(acts); d, cc, sig = act_cols(df, acts, key)
    if HAS_BTN:
        st.dataframe(d, hide_index=True, column_config=cc, key=sig, **_FULL)
        return
    try:      # purana Streamlit: chuni hui line ke button neeche
        ev = st.dataframe(d, hide_index=True, on_select="rerun", selection_mode="single-row", key=sig, **_FULL)
        s = list(ev.selection.rows) if ev is not None else []
    except TypeError:
        st.dataframe(d, hide_index=True, **_FULL); s = []
    x = acts[s[0]] if s and s[0] < len(acts) else None
    if x:
        c1, c2 = st.columns(2)
        if x.get("e"):
            c1.button("✏️ Edit", key="re_" + key, on_click=x["e"][0], args=x["e"][1], **_FULL)
        if x.get("d") and _can_del():
            c2.button("🗑️ Delete", key="rd_" + key, on_click=_delete_cb, args=x["d"], **_FULL)

def sel_table(df, acts, key):
    """Edit / Delete wali list jisme line par click karke bhi chun sakte hain. Chuni hui rows lautata hai."""
    st.caption(CLICK)
    try:
        d, cc, sig = act_cols(df, list(acts), key)
        ev = st.dataframe(d, hide_index=True, on_select="rerun", selection_mode="single-row", key=sig, column_config=cc, **_FULL)
        return list(ev.selection.rows) if ev is not None else []
    except TypeError:   # bahut purana Streamlit
        st.dataframe(df, hide_index=True, **_FULL)
        return []

def A_lr(r):
    return {"e": (edit_lr_cb, (r,)), "d": ("lr", str(r["lr_no"]))} if r else None

def A_bill(r):
    return {"e": (open_bill_cb, (r["lr_no"],)), "d": ("bill", str(r["lr_no"]))}

def _pt_edit_cb(k):
    ss = st.session_state; ss["pt_pick"] = k; _pt_load_cb()
    ss["delmsg"] = ("info", f"✏️ {ss.get('pt_name') or 'Party'}: neeche form mein khul gayi hai. Badalkar Save karein.")

def A_party(k):
    return {"e": (_pt_edit_cb, (k,)), "d": ("party", k)}

def _reg_edit_cb(r):
    ss = st.session_state; ss["rg_edit"] = r["idx"]
    try:
        ss["rg_date"] = dt.date.fromisoformat(r["date"])
    except ValueError:
        pass
    for k, f in (("rg_lr", "lr_no"), ("rg_cnor", "consignor"), ("rg_cnee", "consignee"), ("rg_frm", "frm"), ("rg_place_to", "to"), ("rg_truck", "truck")):
        ss[k] = str(r.get(f, "") or "")
    ss["delmsg"] = ("info", f"✏️ LR {r.get('lr_no')}: form mein khul gayi hai. Badalkar 'Badlav save karein' dabayein.")

def _reg_put(rows, new):
    """Edit chal raha ho to wahi entry badlo, warna nayi jodo."""
    ed = st.session_state.get("rg_edit")
    if ed is not None and 0 <= ed < len(rows):
        rows[ed] = {**rows[ed], **{k: v for k, v in new.items() if k not in ("branch", "br")}}
    else:
        rows.append(new)

def A_regs(rows):
    by = {_norm_no(x["lr_no"]): x for x in lr_all()}
    return [{"e": (_reg_edit_cb, (dict(r),)), "d": ("reg", (r["idx"], str(r["lr_no"])))} if r.get("src") == "Form" else A_lr(by.get(_norm_no(r["lr_no"]))) for r in rows]

# ===================== SAVED LR LIST: PDF + EXCEL =====================
# table = {"title", "heads": [(naam, chaudai, kism)], "rows", "total"}
# kism: t = likha hua, d = date, c = beech mein, n = ginti, r = rakam. total = True ho to n / r ka jod neeche.
_XL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

def inr(x):
    """Indian style: 1,23,456.00"""
    v = round(float(x or 0) + 1e-9, 2)
    neg = v < 0; v = abs(v)
    whole, dec = f"{v:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        whole = head + "," + tail
    return ("-" if neg else "") + whole + "." + dec

def _rk_txt(v, k):
    if v is None or v == "":
        return ""
    if isinstance(v, dt.date):
        return v.strftime("%d-%m-%Y")
    if k == "r" and isinstance(v, (int, float)):
        return inr(v)
    if k == "n" and isinstance(v, (int, float)):
        return f"{v:,.3f}".rstrip("0").rstrip(".") if v % 1 else f"{int(v)}"
    return re.sub(r"\s*\n\s*", ", ", str(v)).replace("→", "-").replace("₹", "Rs ").replace("–", "-").replace("\u200b", "").strip()

def _rk_total(t):
    out = []
    for i, (_h, _w, k) in enumerate(t["heads"]):
        vs = [r[i] for r in t["rows"] if isinstance(r[i], (int, float))]
        out.append(round(sum(vs), 2) if k in "nr" and vs and _h not in t.get("nosum", ()) else "")
    if out and out[0] == "":
        out[0] = "TOTAL"
    return out

def _rk_head():
    g = lambda k: str(cfg(k) or "").strip()
    return g("COMPANY_NAME"), re.sub(r"\s*\n\s*", ", ", g("COMPANY_ADDRESS")), " | ".join(x for x in (f"GSTIN: {g('GSTIN')}" if g("GSTIN") else "", f"Mob: {g('MOBILES')}" if g("MOBILES") else "") if x)

def _rk_uni(items):
    """Hindi / Gujarati likhawat: har alag shabd-samuh ek chhote page par, font ek hi baar. items = [(html, chaudai, unchai)]"""
    try:
        import pymupdf as mu
    except ImportError:
        import fitz as mu
    buf = io.BytesIO(); wr = mu.DocumentWriter(buf)
    for h, w, ht in items:
        rc = mu.Rect(0, 0, w, ht + 2); dev = wr.begin_page(rc); t = mu.Story(h, user_css="body{margin:0;padding:0}", em=8); t.place(mu.Rect(0, 2, w, ht + 2)); t.draw(dev); wr.end_page()
    wr.close(); d = mu.open("pdf", buf.getvalue())
    return mu, d

@st.cache_data(ttl=900, max_entries=30, show_spinner=False)
def _rk_pdf(head, title, sub, tables, metrics):
    from html import escape
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    wide = max(sum(h[1] for h in t["heads"]) for t in tables) > 560
    W, H = (842, 595) if wide else (595, 842)
    M, SZ, LH = 24, 7.8, 10.2
    buf = io.BytesIO(); C = canvas.Canvas(buf, pagesize=(W, H)); C.setTitle(title); S_ = {"y": 0.0, "n": 0}; late, wm, lm = [], {}, {}
    DARK, SOFT, ZEB, LINE = (.17, .24, .36), (.88, .91, .95), (.97, .975, .985), (.72, .75, .8)
    def lat(s):
        if s not in lm:
            lm[s] = all(ord(ch) < 256 for ch in s)
        return lm[s]
    def tw(s, sz, b):
        k = (s, sz, b)
        if k not in wm:
            wm[k] = stringWidth(s, "Helvetica-Bold" if b else "Helvetica", sz) if lat(s) else len(s) * sz * .56
        return wm[k]
    def wrap(s, w, sz, b):
        if not s or tw(s, sz, b) <= w:
            return [s]
        out, cur = [], ""
        for word in s.split(" "):
            if tw((cur + " " + word).strip(), sz, b) <= w:
                cur = (cur + " " + word).strip(); continue
            if cur:
                out.append(cur)
            while tw(word, sz, b) > w and len(word) > 1:      # lamba shabd tod do
                k = len(word) - 1
                while k > 1 and tw(word[:k], sz, b) > w:
                    k -= 1
                out.append(word[:k]); word = word[k:]
            cur = word
        return out + ([cur] if cur else [])
    def put(x, y, w, lines, sz, b=False, al="l", col=(0, 0, 0)):
        """y = pehli line ka upar"""
        if all(map(lat, lines)):
            C.setFillColorRGB(*col); C.setFont("Helvetica-Bold" if b else "Helvetica", sz)
            for i, s in enumerate(lines):
                k = tw(s, sz, b); C.drawString(x if al == "l" else x + (w - k) / 2 if al == "c" else x + w - k, H - (y + sz + i * sz * 1.3), s)
        else:
            late.append((S_["n"] - 1, x, y - 1, (f'<p style="margin:0;font-family:sans-serif;font-size:{sz}px;line-height:1.15;{"font-weight:bold;" if b else ""}text-align:{dict(l="left", c="center", r="right")[al]};color:rgb({",".join(str(int(v * 255)) for v in col)})">{escape(" ".join(lines))}</p>', round(w, 1), round(len(lines) * sz * 1.35 + 6, 1))))
    def box(x, y, w, h, fill=None, line=LINE):
        C.setStrokeColorRGB(*line); C.setLineWidth(.5)
        if fill:
            C.setFillColorRGB(*fill)
        C.rect(x, H - y - h, w, h, stroke=1, fill=1 if fill else 0)
    def close():
        if S_["n"]:
            put(M, H - 20, W - 2 * M, [f"Page {S_['n']}"], 7, al="r", col=(.4, .4, .4)); put(M, H - 20, W - 2 * M, [title], 7, col=(.4, .4, .4)); C.showPage()
    def page():
        close(); S_["n"] += 1; S_["y"] = 22
    page()
    put(M, S_["y"], W - 2 * M, [head[0].upper()], 17, True, "c", DARK); S_["y"] += 24
    for s in head[1:]:
        if s:
            ls = wrap(s, W - 2 * M, 8, False); put(M, S_["y"], W - 2 * M, ls, 8, al="c"); S_["y"] += 11 * len(ls)
    S_["y"] += 5; box(M, S_["y"], W - 2 * M, 21, DARK, DARK)
    put(M + 7, S_["y"] + 4, (W - 2 * M) * .6, [title.upper()], 11, True, col=(1, 1, 1)); put(M + (W - 2 * M) * .5, S_["y"] + 5, (W - 2 * M) * .5 - 7, wrap(sub, (W - 2 * M) * .5 - 7, 9, True)[:1], 9, True, "r", (1, 1, 1)); S_["y"] += 27
    if metrics:
        w = (W - 2 * M) / len(metrics)
        for i, (a, v) in enumerate(metrics):
            box(M + i * w, S_["y"], w, 31, SOFT); put(M + i * w, S_["y"] + 4, w, [str(a)], 7.5, al="c"); put(M + i * w, S_["y"] + 14, w, [v if isinstance(v, str) else "Rs " + inr(v)], 11, True, "c", (.72, .1, .1) if not isinstance(v, str) and v < 0 else (0, 0, 0))
        S_["y"] += 38
    for t in tables:
        hs = t["heads"]; k = (W - 2 * M) / sum(h[1] for h in hs); ws = [h[1] * k for h in hs]; sz = SZ if k >= .8 else max(5.8, SZ * k / .8); lh = sz * 1.31      # bahut column = chhote akshar
        need = [tw("00-00-0000", sz, False) + 6.5 if h[2] == "d" else 0 for h in hs]; short = sum(max(0, n - w) for n, w in zip(need, ws)); free = sum(w for n, w, h in zip(need, ws, hs) if h[2] == "t") or 1      # date ek hi line mein
        ws = [max(n, w) if n else w - short * w / free if h[2] == "t" else w for n, w, h in zip(need, ws, hs)]; al = [dict(r="r", n="r", d="c", c="c").get(h[2], "l") for h in hs]
        def header():
            ls = [wrap(h[0], w - 5, sz, True) for h, w in zip(hs, ws)]; hh = max(map(len, ls)) * lh + 6; x = M
            for l_, w in zip(ls, ws):
                box(x, S_["y"], w, hh, DARK); put(x + 2.5, S_["y"] + 2.5, w - 5, l_, sz, True, "c", (1, 1, 1)); x += w
            S_["y"] += hh
        if S_["y"] > H - 95:
            page()
        if t.get("title"):
            put(M, S_["y"], W - 2 * M, [t["title"]], 10, True, col=DARK); S_["y"] += 16
        header()
        body = [(r, False) for r in t["rows"]] + ([(_rk_total(t), True)] if t.get("total") and t["rows"] else [])
        if not t["rows"]:
            put(M, S_["y"] + 5, W - 2 * M, ["Is samay mein koi entry nahi."], 8.5); S_["y"] += 20
        for n, (r, tot) in enumerate(body):
            ls = [wrap(_rk_txt(v, h[2]), w - 5, sz, tot) for v, h, w in zip(r, hs, ws)]; hh = max(max(map(len, ls)), 1) * lh + 4.5
            if S_["y"] + hh > H - 30:
                page(); header()
            x = M
            for i, (l_, w) in enumerate(zip(ls, ws)):
                box(x, S_["y"], w, hh, SOFT if tot else ZEB if n % 2 else None)
                put(x + 2.5, S_["y"] + 1.5, w - 5, l_, sz, tot, al[i], (.72, .1, .1) if hs[i][2] == "r" and isinstance(r[i], (int, float)) and r[i] < 0 else (0, 0, 0)); x += w
            S_["y"] += hh
        S_["y"] += 13
    close(); C.save()
    if not late:
        return buf.getvalue()
    uq = list(dict.fromkeys(x[3] for x in late)); mu, src = _rk_uni(uq); ix = {u: i for i, u in enumerate(uq)}; doc = mu.open("pdf", buf.getvalue())
    for pn, x, y, it in late:
        if ix[it] < src.page_count:
            doc[pn].show_pdf_page(mu.Rect(x, y, x + it[1], y + it[2] + 2), src, ix[it])
    try:
        doc.subset_fonts()
    except Exception:
        pass
    return doc.tobytes(garbage=3, deflate=True)

@st.cache_data(ttl=900, max_entries=30, show_spinner=False)
def _rk_xlsx(head, title, sub, tables, metrics):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as GL
    s_ = Side(style="thin", color="B5BBC6"); bx = Border(left=s_, right=s_, top=s_, bottom=s_); F = lambda **k: Font(name="Arial", **k)
    wb = Workbook(); wb.remove(wb.active); used = set()
    def text(c, v):
        c.value = v
        if isinstance(v, str):
            c.data_type = "s"      # naam formula na ban jaaye
    for t in tables:
        nm = re.sub(r"[\[\]:*?/\\']", " ", t.get("sheet") or t.get("title") or title)[:28].strip() or "Report"; b, i = nm, 2
        while nm.lower() in used:
            nm = f"{b[:25]} {i}"; i += 1
        used.add(nm.lower()); ws = wb.create_sheet(nm); hs = t["heads"]; nc = max(len(hs), 2)
        top = [(head[0].upper(), 15, True), (head[1], 9, False), (head[2], 9, False), (f"{title.upper()}   ({sub})" if sub else title.upper(), 11.5, True)] + ([(t["title"], 10.5, True)] if t.get("title") and t["title"].upper() != title.upper() else [])
        for r, (v, sz, bold) in enumerate(top, 1):
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=nc); c = ws.cell(r, 1); text(c, v); c.font = F(size=sz, bold=bold); c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.row_dimensions[r].height = 24 if r == 1 else 17
        r0 = len(top) + 1
        for i, (h, w, _k) in enumerate(hs, 1):
            c = ws.cell(r0, i); text(c, h); c.font = F(size=10, bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="2B3D5C"); c.border = bx; c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.column_dimensions[GL(i)].width = max(9, w / 5.2)
        ws.row_dimensions[r0].height = 30
        n = r0
        for row in t["rows"]:
            n += 1
            for i, v in enumerate(row, 1):
                k = hs[i - 1][2]; c = ws.cell(n, i); text(c, None if v == "" else v); c.border = bx; c.font = F(size=10)
                c.alignment = Alignment(vertical="center", wrap_text=k == "t", horizontal="center" if k in "cd" else "right" if k in "nr" else None)
                c.number_format = {"r": "#,##0.00", "n": "#,##0.###", "d": "dd-mm-yyyy"}.get(k, "@")
                if k == "n" and isinstance(v, (int, float)) and not v % 1:
                    c.number_format = "#,##0"
        if t.get("total") and t["rows"]:
            for i, v in enumerate(_rk_total(t), 1):
                c = ws.cell(n + 1, i); c.border = bx; c.font = F(size=10, bold=True); c.fill = PatternFill("solid", fgColor="E1E7F0")
                if isinstance(v, (int, float)):
                    c.value = f"=SUM({GL(i)}{r0 + 1}:{GL(i)}{n})"; c.number_format = "#,##0.00" if hs[i - 1][2] == "r" else "#,##0.###" if v % 1 else "#,##0"
                elif v:
                    text(c, v)
        ws.freeze_panes = f"A{r0 + 1}"; ws.page_setup.paperSize = 9; ws.page_setup.orientation = "landscape" if len(hs) > 7 else "portrait"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0; ws.sheet_properties.pageSetUpPr.fitToPage = True; ws.print_title_rows = f"{r0}:{r0}"
        if t["rows"]:
            ws.auto_filter.ref = f"A{r0}:{GL(len(hs))}{n}"
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()

def rk_buttons(title, sub, tables, metrics=(), key="rk", xl=True):
    """PDF + Excel download button."""
    fn = re.sub(r"[\s\\/:*?\"<>|&%#.,()=]+", "_", f"{title}_{sub}").strip("_")[:90]; cs = st.columns(2) if xl else [st]
    a = (_rk_head(), title, sub, tables, tuple(metrics))
    try:
        cs[0].download_button("📄 PDF download karein", _rk_pdf(*a), file_name=fn + ".pdf", mime="application/pdf", type="primary", key=key + "_pdf", **_FULL)
    except Exception as e:
        cs[0].error(f"PDF nahi bani: {e}")
    if xl:
        cs[1].download_button("📥 Excel download karein", _rk_xlsx(*a), file_name=fn + ".xlsx", mime=_XL, key=key + "_xl", **_FULL)

def rk_df_table(df, title="", total=True):
    """DataFrame se report table: number wale khaane = rakam."""
    hs = []
    for c in df.columns:
        num_ = pd.api.types.is_numeric_dtype(df[c]); ln = max([len(str(c))] + [min(len(_rk_txt(v, "r" if num_ else "t")), 34) for v in df[c]])
        hs.append((str(c), max(38, ln * 4.6), ("n" if pd.api.types.is_integer_dtype(df[c]) else "r") if num_ else "t"))
    return {"title": title, "nosum": ("Din",), "heads": hs, "rows": [[None if v is None or v != v else v.item() if hasattr(v, "item") else v for v in r] for r in df.itertuples(index=False)], "total": total and any(h[2] in "nr" for h in hs)}

MENU = ["Naya LR", "Saved LR", "Subscription", "Company Details"] if SAAS else ["Naya LR", "Saved LR", "Company Details"]
if st.session_state.get("_open_bill_next"):
    open_bill_cb(st.session_state.pop("_open_bill_next"))
page = st.radio("Menu", MENU, horizontal=True, key="page", label_visibility="collapsed")
if page not in ("Naya LR", "🧾 Bill", "Company Details", "💾 Backup", "🔐 Password", "🚚 Challan", "Subscription"):   # list wale page chaude, taaki Edit / Delete dikhe
    st.markdown("<style>[data-testid='stMainBlockContainer'], .block-container {max-width: 1500px !important;}</style>", unsafe_allow_html=True)
_del_msg()   # kisi bhi page par delete ka jawab

if SAAS and page == "Naya LR" and SUB.get("blocked"):
    saas_ui.blocked_screen(SUB, S, go_subscription)
    page = None      # naya LR / edit band; Saved LR, print, reports chalu

if page == "Naya LR":
    if SAAS:
        saas_ui.usage_banner(SUB)
    if st.session_state.get("edit_lr"):
        if SAAS:
            st.info(f"✏️ LR {st.session_state['edit_lr']} khula hai - badlav ke baad 'Update LR' (final) ya 'Finalize LR' (draft) dabayein.")
        else:
            st.info(f"✏️ Edit mode: LR {st.session_state['edit_lr']} - badlav karke PDF download karein, LR apne aap update ho jaayega.")
    st.audio_input("🎤 Mic dabake bolein, phir rok dein", key="mic")
    st.file_uploader("📁 Ya voice file upload karein (WhatsApp voice note, mp3, m4a, wav, ogg, opus)",
                     type=["wav", "mp3", "m4a", "aac", "ogg", "opus", "oga", "flac"], key="upl")
    st.text_area("Ya yahan type karein / bola hua text edit karein", key="spoken", height=80)
    st.button("🤖 Form bharein", type="primary", use_container_width=True, on_click=do_fill)
    if "msg" in st.session_state:
        kind, txt = st.session_state.pop("msg")
        getattr(st, kind)(txt)

    st.subheader("LR Form")
    plist = parties()
    c1, c2 = st.columns(2)
    c1.text_input("LR No.", key="f_lr_no")
    c2.date_input("Date", key="f_date")
    st.text_input("Consignor", key="f_consignor")
    st.text_input("Consignee", key="f_consignee")
    c1, c2 = st.columns(2)
    c1.text_input("From", key="f_frm"); c2.text_input("To", key="f_to")
    st.text_input("Truck No.", key="f_truck")
    st.markdown("**Items** (Packages · Method of Packing · Description)")
    for i in range(int(st.session_state["n_items"])):
        a, b, c = st.columns([1, 2, 4])
        hide = "visible" if i == 0 else "collapsed"
        a.text_input("Packages", key=f"f_ipk_{i}", label_visibility=hide, placeholder="Pkgs")
        b.text_input("Method of Packing", key=f"f_ipack_{i}", label_visibility=hide, placeholder="Packing")
        c.text_input("Description (said to contain)", key=f"f_idesc_{i}", label_visibility=hide, placeholder="Description")
    i1, i2 = st.columns(2)
    i1.button("➕ Item jodein", use_container_width=True, on_click=add_item, disabled=st.session_state["n_items"] >= MAXI)
    i2.button("➖ Aakhri item hatayein", use_container_width=True, on_click=del_item, disabled=st.session_state["n_items"] <= 1)
    w1, w2, w3, w4 = st.columns([1.3, 1, 1.3, 1])
    w1.text_input("Weight Actual", key="f_weight", disabled=st.session_state["f_wunit"] == "Fixed")
    w2.selectbox("Unit", ["KG", "MT", "Fixed"], key="f_wunit")
    w3.text_input("Weight Charged", key="f_cweight", disabled=st.session_state["f_cunit"] == "Fixed")
    w4.selectbox("Unit ", ["KG", "MT", "Fixed"], key="f_cunit")
    c1, c2, c3 = st.columns(3)
    c1.selectbox("Freight", ["TBB", "To Pay", "Paid"], key="f_ftype")
    c2.text_input("Freight Rs.", key="f_freight"); c3.text_input("Advance Rs.", key="f_advance")
    c1, c2 = st.columns(2)
    c1.text_input("Value", key="f_value")
    c2.text_input("Invoice Number (ek se zyada ho to comma se alag karein)", key="f_invoice")
    tot = num(st.session_state["f_freight"])
    st.write(f"**Total: Rs {tot:g}  |  Balance: Rs {tot - num(st.session_state['f_advance']):g}**")

    st.checkbox("✍️ Digital signature lagayein", value=True, key="f_sign")
    d = {k: st.session_state["f_" + k] for k in KEYS}
    d["items"] = get_items(st.session_state)
    d["packages"], d["packing"], d["descr"] = items_summary(d["items"])
    d["sign"] = st.session_state["f_sign"]
    d["wunit"] = st.session_state["f_wunit"]; d["cunit"] = st.session_state["f_cunit"]
    d["ftype"] = st.session_state["f_ftype"]; d["date"] = str(st.session_state["f_date"])
    if SAAS:
        saas_actions(d)
    else:
        legacy_actions(d)
    st.button("➕ Naya LR (form saaf)", use_container_width=True, on_click=reset_form)



def _lr_table(df, acts):
    """List: line par click karke LR chunein; aakhri mein Edit / Delete."""
    st.caption("👇 List mein kisi bhi LR ki line par click karein, neeche uske Edit / Bill / Print button aa jayenge.")
    return sel_table(df, acts, "lr_table")


def _lr_pick_ui(shown, sel):
    """List click ya LR number se ek LR chunein; kuch na chuna ho to None."""
    _click_wins(sel, "lr_jump", "_lr_last")
    j1, _j2 = st.columns([3, 1])
    jn = j1.text_input("Ya LR number likhein", key="lr_jump", placeholder="LR number").strip().upper()
    if jn:
        hit = [i for i, r in enumerate(shown) if str(r.get("lr_no", "")).strip().upper() == jn]
        if hit:
            pick = hit[0]
        else:
            j1.caption("Ye LR number list mein nahi mila.")
            return None
    elif sel and sel[0] < len(shown):
        pick = sel[0]
    else:
        st.info("Upar list mein LR par click karein (ya LR number likhein).")
        return None
    r_ = shown[pick]
    st.markdown(f"**Chuna gaya LR: {r_.get('lr_no', '')}** | {r_.get('date', '')} | {r_.get('consignor', '')} ➜ {r_.get('consignee', '')}")
    return pick


if page == "Saved LR":
    st.caption("Storage: " + ("SN Softech Solutions cloud (surakshit)" if SAAS else storage_mode()))
    try:
        rows = lr_all()
    except Exception as e:
        rows = []
        st.error(f"Saved LR nahi mil paye: {e}")
    if not rows:
        st.info("Abhi koi LR save nahi hua. " + ("Naya LR Finalize karte hi yahan dikhega." if SAAS else "PDF download karte hi LR apne aap save ho jaata hai."))
    else:
        q = st.text_input("🔎 Khojein (LR number, party, truck, city...)", key="lr_q").strip().lower()
        def _line(r):
            return " ".join(str(r.get(k, "")) for k in ("lr_no", "consignor", "consignee", "frm", "to", "truck", "invoice")).lower()
        shown = [r for r in rows if q in _line(r)] if q else rows
        def _dd(x):
            try:
                return dt.date.fromisoformat(str(x)).strftime("%d-%m-%Y")
            except ValueError:
                return str(x)
        df = pd.DataFrame([{"LR No": r["lr_no"], "Date": _dd(r["date"]), "Consignor": r["consignor"], "Consignee": r["consignee"],
                            "From": r["frm"], "To": r["to"], "Truck": r["truck"], "Weight": wtxt(r), "Freight": r["freight"],
                            "Advance": r["advance"], "Invoice": r["invoice"]} for r in shown])
        if SAAS:
            df.insert(1, "Status", ["Draft" if r["_status"] == "draft" else "Final" for r in shown])
        _sel_rows = _lr_table(df, [None if SAAS and SUB.get("blocked") else A_lr(r) for r in shown])
        if shown and SAAS:
            idx = _lr_pick_ui(shown, _sel_rows)
            if idx is not None:
                sel = shown[idx]
                if sel["_status"] == "final":
                    final_lr_downloads(sel, key="_saved")      # dekhna / print hamesha chalu
                st.button("✏️ Edit karein" if sel["_status"] == "final" else "✏️ Draft kholein / Finalize karein",
                          type="primary", use_container_width=True, on_click=edit_lr_cb, args=(sel,),
                          disabled=bool(SUB.get("blocked")))
                if SUB.get("blocked"):
                    st.caption("Limit poori / subscription khatam: purane LR sirf dekh, print aur export kar sakte hain. Renew ke baad edit.")
                if "msg2" in st.session_state:
                    _k, _t = st.session_state.pop("msg2")
                    getattr(st, _k)(_t)
        elif shown:
            idx = _lr_pick_ui(shown, _sel_rows)
            if idx is not None:
                st.button("✏️ Ye LR edit karein / PDF dobara banayein", type="primary", use_container_width=True,
                          on_click=edit_lr_cb, args=(shown[idx],))
                delete_ui("lr", shown[idx]["lr_no"], f"LR {shown[idx]['lr_no']}")
        else:
            st.warning("Koi LR nahi mila.")
        st.markdown("**📑 LR Report**")
        rk_buttons("LR Report", f"{len(shown)} LR", [{"title": "", "sheet": "LR list", "total": True, "heads": [("LR No", 52, "t"), ("Date", 54, "d"), ("Consignor", 130, "t"), ("Consignee", 130, "t"), ("From", 70, "t"), ("To", 70, "t"), ("Truck", 72, "t"), ("Weight", 52, "t"), ("Freight Rs", 66, "r"), ("Advance Rs", 62, "r")] + ([("Status", 44, "c")] if SAAS else []),
                    "rows": [[str(r["lr_no"]), dt.date.fromisoformat(str(r["date"])[:10]) if re.fullmatch(r"\d{4}-\d\d-\d\d.*", str(r["date"])) else str(r["date"] or ""), r["consignor"], r["consignee"], r["frm"], r["to"], r["truck"], wtxt(r), num(r["freight"]), num(r["advance"])] + (["Draft" if r["_status"] == "draft" else "Final"] if SAAS else []) for r in shown]}] if shown else [rk_df_table(df)], (), "lrl")
        st.download_button("⬇️ Excel/CSV", df.to_csv(index=False).encode("utf-8-sig"), "lr_list.csv", "text/csv")

if page == "Subscription":
    uncache("sub")
    SUB = cached("sub", TS.state, ttl=60)
    saas_ui.subscription_page(TS, SUB, S, TENANT_CTX["tenant"], qr_png)

if page == "Company Details":
    st.caption("Ye details LR ke PDF mein upar chhapti hain. Badalkar Save karein.")
    FIELDS = [("COMPANY_NAME", "Company ka naam", ""), ("TAGLINE", "Tagline (naam ke neeche wali line)", "FLEET OWNER, TRANSPORT CONTRACTORS & COMMISSION AGENT"),
              ("COMPANY_ADDRESS", "Poora address", ""), ("GSTIN", "GSTIN", ""),
              ("MOBILES", "Mobile numbers (comma se alag, max 3)", ""), ("EMAIL", "Email", ""),
              ("JURISDICTION", "Jurisdiction (jaise Raipur)", ""),
              ("APP_URL", "App ka online link (QR scan par LR isi se khulega, jaise https://xxxx.streamlit.app)", ""), ("LR_PREFIX", "LR number ka prefix (jaise JB)", "LR"),
              ("WA_TO", "WhatsApp number jis par LR PDF jaana hai (country code ke saath)", _wa_default())]
    if SAAS:   # app ka link sab customers ke liye ek hi hai (SN Softech secrets mein)
        FIELDS = [f for f in FIELDS if f[0] not in GLOBAL_KEYS]
    with st.form("company"):
        vals = {k: st.text_input(lab, value=cfg(k, dflt), key="cfg_" + k) for k, lab, dflt in FIELDS}
        logo = st.file_uploader("Logo (png/jpg) - LR ke upar-baayen kone mein lagega", type=["png", "jpg", "jpeg"])
        sign_up = st.file_uploader("Digital signature (png/jpg) - LR ke neeche Signature of Booking Official par lagega", type=["png", "jpg", "jpeg"])
        if st.form_submit_button("💾 Save Company Details", use_container_width=True):
            if SAAS:
                TS.save_settings({k: v.strip() for k, v in vals.items()})
                uncache("tenant", "pdf:", "qr:")
                TENANT_CTX["tenant"] = cached("tenant", lambda: dict(TS.tenant() or {}))
            else:
                with db() as c:
                    for k, v in vals.items():
                        c.execute("insert or replace into settings values(?,?)", (k, v.strip()))
            try:
                if logo is not None:
                    png = prep_png(logo.getvalue(), max_w=420)
                    TS.save_asset("logo", png) if SAAS else open(LOGO, "wb").write(png)
                if sign_up is not None:
                    png = prep_png(sign_up.getvalue(), ink=(20, 50, 200), max_w=700)
                    TS.save_asset("signature", png) if SAAS else open(SIGN, "wb").write(png)
                TENANT_CTX.pop("assets", None)
                st.session_state.pop("_assets", None)
                uncache("pdf:")
            except Exception as e:
                st.error(f"Image process nahi hui: {e}")
            st.success("Save ho gaya. Ab se PDF mein ye details aayengi.")
    cc1, cc2 = st.columns(2)
    _lg, _sg = asset_bytes("logo"), asset_bytes("signature")
    if _lg:
        cc1.image(_lg, width=90, caption="Current logo")
    if _sg:
        cc2.image(_sg, width=140, caption="Current signature")

st.session_state.pop("_defer", None)   # na chala ho to agli baar mat chalao
