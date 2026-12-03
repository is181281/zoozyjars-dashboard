#!/usr/bin/env python3
"""
ZoozyJars Subscriptions Dashboard
Generates a self-contained HTML report from Stripe.
Run: ~/zoozy-tools/.venv/bin/python ~/zoozy-tools/subs_dashboard.py
"""

import os, sys, json, base64, datetime as dt
from pathlib import Path
from collections import defaultdict, Counter

import stripe
import urllib.request
import urllib.parse

# ------------------------------------------------------------
# CONFIG
# ------------------------------------------------------------
# Output directory: ./public/ in CI (for GitHub Pages), ~/zoozy-tools/reports/ locally
ENV = Path.home() / ".zoozyjars_env"
if os.environ.get("CI"):
    OUT_DIR = Path("public")
else:
    OUT_DIR = Path(os.environ.get("OUT_DIR", str(Path.home() / "zoozy-tools" / "reports")))
OUT_DIR.mkdir(parents=True, exist_ok=True)

# Manual FX (1 unit native -> EUR). Update when needed.
FX_TO_EUR = {
    "eur": 1.0,
    "pln": 0.235,
    "usd": 0.92,
    "gbp": 1.18,
    "uah": 0.022,
}

# How far back to pull invoices for cohort/payback analysis
INVOICE_LOOKBACK_DAYS = 720

# Hard cutoff: ignore everything (subs + invoices) created before this date.
# Old data from previous business model — not relevant to current analytics.
CUTOFF_DATE = "2026-04-12"
CUTOFF_TS = int(dt.datetime.fromisoformat(CUTOFF_DATE).timestamp())

# Exclude specific subscriptions (e.g. duplicates, test data) from analytics.
EXCLUDE_SUB_IDS = {
    "sub_1TNu3cFTFpBXf4s3uXlKafw6",  # Igor test sub
    "sub_1TOvG6FTFpBXf4s3q32zlQFY",  # Fedya — canceled the old one and made a new one (sub_1TR9xY...)
    "sub_1Tau2iFTFpBXf4s3lABoJeVu",  # Dmytro Matsalyshenko — incomplete (failed payment link attempt)
    "sub_1TZR4kFTFpBXf4s3Pn3wpQu3",  # s.samorajczyk — duplicate sub (canceled, keep sub_1TZR4E)
}

# Exclude customers entirely (their subs AND invoices won't show up anywhere).
EXCLUDE_CUSTOMER_IDS = {
    "cus_UMcyIVM20sY0nm",  # Igor (cielo8008@gmail.com) — test account
}

# Manual LTV adjustments for pre-Stripe payments (customer_id → EUR amount).
# These are added to per-sub LTV display AND cohort LTV/CAC.
MANUAL_LTV_EUR = {}
# LTV-only adjustments: added to per-sub LTV display but NOT to cohort LTV/CAC.
# Legacy Shopify orders — shows real customer value but doesn't inflate cohort ROI.
MANUAL_LTV_DISPLAY_ONLY_EUR = {
    "cus_UO6hFjyjsshOOD": 611.12,  # Oleksandr Pavlichuk
    "cus_UNh5ofJStsLJjc": 380.73,  # Andrii Halynskyi
    "cus_UcNxXGbpTa08f3": 329.19,  # Danylo Babak
    "cus_UOAIvp5RlJIIip": 228.81,  # Andrii (foresttalion)
    "cus_UT1Kptc1oTIdUf": 202.00,  # Iryna Kortyak
    "cus_Ua4d2ap07MBveG": 175.40,  # Dmytro Matsalyshenko
    "cus_USKheMnmwKVIx8": 145.10,  # Anna Jarzyna
    "cus_USKh1ydAgjqSST": 120.42,  # Iwona Klepacka
    "cus_UOOsoBE9d4ZtZC": 31.17,   # Aleksandra Rachfalska-Grabowska
}

# ------------------------------------------------------------
# ENV LOADER
# ------------------------------------------------------------
def load_env():
    """Load env from ~/.zoozyjars_env if exists. In CI, env is already set via Secrets."""
    if not ENV.exists():
        return  # CI / fresh setup — env should come from process env
    for line in ENV.read_text().splitlines():
        l = line.strip()
        if not l or l.startswith("#"):
            continue
        if l.startswith("export "):
            l = l[7:]
        if "=" in l:
            k, v = l.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_env()
key = os.environ.get("STRIPE_API_KEY")
if not key:
    sys.exit("STRIPE_API_KEY missing in ~/.zoozyjars_env")
stripe.api_key = key

# ------------------------------------------------------------
# FETCH HELPERS
# ------------------------------------------------------------
def fetch_all(method, **kw):
    out = []
    for x in method(limit=100, **kw).auto_paging_iter():
        out.append(x)
        if len(out) % 200 == 0:
            print(f"   ...{len(out)}", flush=True)
    return out

def to_eur(amount_minor, currency):
    if amount_minor is None:
        return 0.0
    cur = (currency or "eur").lower()
    return (amount_minor / 100.0) * FX_TO_EUR.get(cur, 1.0)

def period_days(rec):
    if not rec:
        return None
    n = (rec.get("interval_count") if isinstance(rec, dict) else rec.interval_count) or 1
    i = rec.get("interval") if isinstance(rec, dict) else rec.interval
    base = {"day": 1, "week": 7, "month": 30, "year": 365}.get(i, 0)
    return base * n if base else None

def normalize_status(s):
    status = s.status
    if status == "canceled":
        return "canceled"
    try:
        # pause_collection with resumes_at = one skipped period, still active
        if s.pause_collection and not _attr(s.pause_collection, "resumes_at"):
            return "paused"
    except AttributeError:
        pass
    try:
        if s.cancel_at_period_end:
            return "canceling"
    except AttributeError:
        pass
    if status in ("active", "trialing"):
        return "active"
    if status in ("past_due", "unpaid"):
        return "at_risk"
    if status in ("incomplete", "incomplete_expired"):
        return "incomplete"
    return status

def _attr(obj, name, default=None):
    """Safe attribute access on StripeObject."""
    try:
        return getattr(obj, name)
    except AttributeError:
        return default

def _md(md_obj):
    """Convert Stripe metadata object to plain dict safely."""
    if not md_obj:
        return {}
    if isinstance(md_obj, dict):
        return md_obj
    try:
        return md_obj.to_dict()
    except Exception:
        try:
            return {k: md_obj[k] for k in list(md_obj.keys())}
        except Exception:
            return {}

def detect_lang(customer):
    if not customer or isinstance(customer, str):
        return None
    md = _md(_attr(customer, "metadata"))
    lang = md.get("lang") or md.get("language") or md.get("locale")
    if lang:
        return str(lang).lower()[:2]
    locales = _attr(customer, "preferred_locales") or []
    if locales:
        return locales[0].lower()[:2]
    addr = _attr(customer, "address")
    country = _attr(addr, "country") if addr else None
    if country:
        return {
            "PL": "pl", "UA": "uk", "UK": "en", "GB": "en",
            "US": "en", "DE": "de", "FR": "fr", "ES": "es",
        }.get(country, country.lower())
    return None

# ------------------------------------------------------------
# FETCH
# ------------------------------------------------------------
print("→ products...", flush=True)
products = fetch_all(stripe.Product.list, active=True)
inactive = fetch_all(stripe.Product.list, active=False)
products.extend(inactive)
PRODUCT_NAME = {p.id: p.name for p in products}
print(f"   {len(products)} products")

print(f"→ subscriptions (created >= {CUTOFF_DATE})...", flush=True)
subs_all = fetch_all(
    stripe.Subscription.list,
    status="all",
    expand=["data.customer", "data.items.data.price"],
    created={"gte": CUTOFF_TS},
)
subs = [
    s for s in subs_all
    if s.created >= CUTOFF_TS
    and s.id not in EXCLUDE_SUB_IDS
    and (s.customer if isinstance(s.customer, str) else s.customer.id) not in EXCLUDE_CUSTOMER_IDS
]
n_excluded = len(subs_all) - len(subs)
print(f"   {len(subs)} subscriptions (excluded {n_excluded} of {len(subs_all)})")

# Load cancel_reasons.json (committed by frontend auto-save) so we can apply
# "error + replacement" exclusion: a sub canceled with reason='Error' AND
# the same customer has a newer non-canceled sub → drop the canceled one
# from analytics entirely (it was a mistake, not real churn).
REASONS_FILE = Path(__file__).parent / "data" / "cancel_reasons.json"
cancel_reasons_data = {}
if REASONS_FILE.exists():
    try:
        cancel_reasons_data = json.loads(REASONS_FILE.read_text())
    except Exception as e:
        print(f"   (warning: could not parse {REASONS_FILE}: {e})")

def _reason_text(entry):
    if not entry: return ""
    if isinstance(entry, str): return entry
    if isinstance(entry, dict): return str(entry.get("reason", ""))
    return ""

def _is_error_reason(text):
    return bool(text) and text.strip().lower().startswith("error")

# Build map: customer_email → latest non-canceled sub created_at
def _cust_email_lower(s):
    cust = s.customer if not isinstance(s.customer, str) else None
    e = (_attr(cust, "email") if cust else None) or ""
    return e.lower()

latest_alive_by_email = {}
for s in subs:
    status = normalize_status(s)
    if status in ("canceled", "canceling"):
        continue
    email = _cust_email_lower(s)
    if not email:
        continue
    prev = latest_alive_by_email.get(email)
    if not prev or s.created > prev.created:
        latest_alive_by_email[email] = s

def _is_error_replaced(s):
    reason = _reason_text(cancel_reasons_data.get(s.id))
    if not _is_error_reason(reason):
        return False
    email = _cust_email_lower(s)
    if not email:
        return False
    newer = latest_alive_by_email.get(email)
    return newer is not None and newer.created > s.created and newer.id != s.id

error_replaced_ids = {s.id for s in subs if _is_error_replaced(s)}
# Map successor_sub_id → predecessor sub objects, so we can transfer their order
# counts onto the successor (the customer really did receive those boxes).
predecessor_subs_for_successor = {}  # successor_id → list of excluded predecessor sub objects
for s in subs:
    if s.id not in error_replaced_ids:
        continue
    successor = latest_alive_by_email.get(_cust_email_lower(s))
    if successor:
        predecessor_subs_for_successor.setdefault(successor.id, []).append(s)
if error_replaced_ids:
    print(f"   excluding {len(error_replaced_ids)} 'error+replacement' sub(s) from analytics")
    subs = [s for s in subs if s.id not in error_replaced_ids]

print(f"→ paid invoices (created >= {CUTOFF_DATE})...", flush=True)
invoices_all = fetch_all(stripe.Invoice.list, status="paid", created={"gte": CUTOFF_TS})
invoices = [
    i for i in invoices_all
    if i.created >= CUTOFF_TS
    and i.customer not in EXCLUDE_CUSTOMER_IDS
]
print(f"   {len(invoices)} paid invoices (excluded {len(invoices_all) - len(invoices)})")

# For monthly revenue display we want to match Stripe Dashboard exactly,
# so we pull ALL PaymentIntents from the start of the calendar month containing
# CUTOFF_DATE (e.g. all of April even if cutoff is Apr 12). This way the
# "April" column matches Stripe's "April 1-30" view.
REVENUE_FETCH_FROM = dt.datetime(
    int(CUTOFF_DATE[:4]), int(CUTOFF_DATE[5:7]), 1
)
REVENUE_FETCH_TS = int(REVENUE_FETCH_FROM.timestamp())

print(f"→ payment intents (created >= {REVENUE_FETCH_FROM.date()})...", flush=True)
pis_all = fetch_all(stripe.PaymentIntent.list, created={"gte": REVENUE_FETCH_TS})
# For monthly revenue we DON'T exclude Igor / old subs — those are still real
# cash transactions and must match Stripe Dashboard. Cohort/sub analytics use
# their own exclusion logic.
payment_intents = [pi for pi in pis_all if pi.status == "succeeded"]
print(f"   {len(payment_intents)} succeeded PIs (out of {len(pis_all)})")

print(f"→ refunds (created >= {REVENUE_FETCH_FROM.date()})...", flush=True)
refunds_all = fetch_all(stripe.Refund.list, created={"gte": REVENUE_FETCH_TS})
refunds = [r for r in refunds_all if r.status == "succeeded"]
print(f"   {len(refunds)} successful refunds")

# ------------------------------------------------------------
# FACEBOOK ADS SPEND (for CAC per cohort)
# ------------------------------------------------------------
fb_spend_by_month = {}  # "2026-04" → spend in EUR (total)
fb_spend_by_week = {}   # "2026-MM:YYYY-Wnn" → spend in EUR (total)
# Per-market ad spend: campaign names starting with "NL" or "BE" → NL-BE, rest → PL
fb_spend_market_month = {"PL": {}, "NL-BE": {}}  # market → month → EUR
fb_spend_market_week = {"PL": {}, "NL-BE": {}}   # market → week → EUR
fb_token = os.environ.get("FB_ACCESS_TOKEN", "")
fb_ad_account = os.environ.get("FB_AD_ACCOUNT_ID", "")

def _campaign_market(campaign_name):
    """Detect market from campaign name. NL*/BE* → NL-BE, rest → PL."""
    if not campaign_name:
        return "PL"
    name = campaign_name.upper().strip()
    if name.startswith(("NL", "BE")):
        return "NL-BE"
    return "PL"

if fb_token and fb_ad_account:
    print("→ Facebook Ads spend...", flush=True)
    try:
        # Fetch daily spend at campaign level to split by market.
        params = urllib.parse.urlencode({
            "access_token": fb_token,
            "time_range": json.dumps({
                "since": CUTOFF_DATE,
                "until": dt.date.today().isoformat(),
            }),
            "time_increment": "1",
            "fields": "spend,date_start,campaign_name",
            "level": "campaign",
            "limit": "1000",
        })
        url = f"https://graph.facebook.com/v21.0/{fb_ad_account}/insights?{params}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=30) as resp:
            fb_data = json.loads(resp.read())
        # Handle pagination
        fb_rows = fb_data.get("data", [])
        while fb_data.get("paging", {}).get("next"):
            req = urllib.request.Request(fb_data["paging"]["next"])
            with urllib.request.urlopen(req, timeout=30) as resp:
                fb_data = json.loads(resp.read())
            fb_rows.extend(fb_data.get("data", []))
        fb_spend_by_week = {}
        for row in fb_rows:
            day = row["date_start"]
            if day < CUTOFF_DATE:
                continue
            month = day[:7]
            week = month + ":" + dt.date.fromisoformat(day).strftime("%G-W%V")
            spend_eur = float(row.get("spend", 0))
            spend_eur *= FX_TO_EUR.get("pln", 0.235)
            campaign = row.get("campaign_name", "")
            mkt = _campaign_market(campaign)
            # Total
            fb_spend_by_month[month] = fb_spend_by_month.get(month, 0) + spend_eur
            fb_spend_by_week[week] = fb_spend_by_week.get(week, 0) + spend_eur
            # Per market
            fb_spend_market_month[mkt][month] = fb_spend_market_month[mkt].get(month, 0) + spend_eur
            fb_spend_market_week[mkt][week] = fb_spend_market_week[mkt].get(week, 0) + spend_eur
        print(f"   {len(fb_spend_by_month)} months of ad spend data")
        for m in sorted(fb_spend_by_month):
            pl = fb_spend_market_month["PL"].get(m, 0)
            nlbe = fb_spend_market_month["NL-BE"].get(m, 0)
            print(f"     {m}: €{fb_spend_by_month[m]:.0f} (PL €{pl:.0f}, NL-BE €{nlbe:.0f})")
    except Exception as e:
        print(f"   (warning: could not fetch FB ads spend: {e})")
else:
    print("   (FB_ACCESS_TOKEN or FB_AD_ACCOUNT_ID not set — skipping ad spend)")

# Try to fetch subscription update events to find when each sub was paused.
# Requires the Stripe restricted key to have "Events: read" permission.
# If it doesn't, we fall back to current_period_start as an approximation.
paused_at_map = {}
try:
    print(f"→ subscription events (created >= {CUTOFF_DATE})...", flush=True)
    sub_events = fetch_all(
        stripe.Event.list,
        types=["customer.subscription.updated"],
        created={"gte": CUTOFF_TS},
    )
    print(f"   {len(sub_events)} sub-update events")
    for ev in sorted(sub_events, key=lambda e: -e.created):
        obj = ev.data.object
        prev = _md(_attr(ev.data, "previous_attributes"))
        sub_id = obj.get("id") if isinstance(obj, dict) else _attr(obj, "id")
        if not sub_id or sub_id in paused_at_map:
            continue
        cur_pause = obj.get("pause_collection") if isinstance(obj, dict) else _attr(obj, "pause_collection")
        if not cur_pause:
            continue
        if "pause_collection" in prev and prev["pause_collection"] is None:
            paused_at_map[sub_id] = ev.created
    # For subs paused since creation (no event with pause_collection change),
    # use sub.created as the pause date
    for s in subs:
        sid = s.id
        if sid in paused_at_map:
            continue
        pc = _attr(s, "pause_collection")
        if pc:
            paused_at_map[sid] = s.created
except stripe.error.PermissionError:
    print("   (no event-read permission — pause date will fall back to sub.created)")

# ------------------------------------------------------------
# NORMALIZE SUBSCRIPTIONS
# ------------------------------------------------------------
def detect_market(country, currency):
    """Determine market segment: PL, NL-BE, or Other."""
    if country:
        c = country.upper()
        if c == "PL":
            return "PL"
        if c in ("NL", "BE"):
            return "NL-BE"
        return "Other"
    # Fallback: PLN currency → PL, everything else → Other
    if currency and currency.lower() == "pln":
        return "PL"
    return "Other"

def sub_row(s):
    cust = s.customer if not isinstance(s.customer, str) else None
    items = []
    mrr_eur = 0.0
    period_d = None
    item_period_start = None
    item_period_end = None
    for it in s["items"]["data"]:
        rec = it.price.recurring
        d = period_days(rec)
        if d:
            period_d = d  # last wins; usually all items same cycle
            amt = (it.price.unit_amount or 0) * (it.quantity or 1)
            mrr_eur += to_eur(amt, it.price.currency) * (30.0 / d)
        # In newer Stripe API versions period dates are on the item, not the sub
        item_period_start = item_period_start or _attr(it, "current_period_start")
        item_period_end = item_period_end or _attr(it, "current_period_end")
        prod_id = it.price.product if isinstance(it.price.product, str) else (it.price.product.id if it.price.product else None)
        items.append({
            "product_id": prod_id,
            "product_name": PRODUCT_NAME.get(prod_id, prod_id or "?"),
            "qty": it.quantity or 1,
            "currency": it.price.currency,
            "unit_amount": it.price.unit_amount,
            "interval": (rec.get("interval") if isinstance(rec, dict) else (rec.interval if rec else None)),
            "interval_count": (rec.get("interval_count") if isinstance(rec, dict) else (rec.interval_count if rec else None)),
        })

    pause = None
    pc = _attr(s, "pause_collection")
    if pc:
        pause = {
            "behavior": _attr(pc, "behavior"),
            "resumes_at": _attr(pc, "resumes_at"),
        }

    cust_addr = _attr(cust, "address") if cust else None
    country = _attr(cust_addr, "country") if cust_addr else None
    # Determine currency from first item (for market fallback)
    item_currency = items[0]["currency"] if items else None
    market = detect_market(country, item_currency)
    # phase: are they still in their initial trial (haven't been charged a renewal yet)
    # or have they passed trial and started paying? Independent of cancel/pause intent.
    phase = "trial" if s.status == "trialing" else "paid"
    return {
        "id": s.id,
        "customer_id": _attr(cust, "id") if cust else s.customer,
        "email": _attr(cust, "email") if cust else None,
        "name": _attr(cust, "name") if cust else None,
        "country": country,
        "market": market,
        "lang": detect_lang(cust) if cust else None,
        "phase": phase,
        "raw_status": s.status,
        "status": normalize_status(s),
        "created": s.created,
        "current_period_start": _attr(s, "current_period_start") or item_period_start,
        # A skip voids the invoice at period end, so the next bill is one period later.
        "current_period_end": (_attr(s, "current_period_end") or item_period_end or 0)
        + (period_d * 86400 if pause and pause["resumes_at"] and period_d else 0) or None,
        "trial_end": _attr(s, "trial_end"),
        "canceled_at": _attr(s, "canceled_at"),
        "cancel_at": _attr(s, "cancel_at"),
        "cancel_at_period_end": _attr(s, "cancel_at_period_end") or False,
        # Exact pause date if we have event-read permission, else fall back to
        # current_period_start (when sub last billed — pause likely set after that)
        "paused_at": (paused_at_map.get(s.id) or (item_period_start if pause else None))
        if pause and not pause["resumes_at"] else None,
        "paused_at_exact": s.id in paused_at_map,
        "pause_collection": pause,
        "mrr_eur": round(mrr_eur, 2),
        "period_days": period_d,
        "items": items,
        "n_jars": sum(it["qty"] for it in items if it["interval"]),
    }

print("→ normalize subscriptions...", flush=True)
sub_rows = [sub_row(s) for s in subs]

# ------------------------------------------------------------
# RENEWALS PER SUBSCRIPTION
# Step 1 = sub created (test box, subscribed)
# Step 2+ = paid `subscription_cycle` invoices (real renewals)
# `subscription_create` (€0) = trial setup, NOT a renewal
# `subscription_update` = sub modified (plan/qty change), NOT a renewal
# ------------------------------------------------------------
def invoice_sub_id(inv):
    """Get the subscription ID this invoice belongs to (new Stripe API structure)."""
    parent = _attr(inv, "parent")
    if not parent:
        return None
    sd = _attr(parent, "subscription_details")
    if not sd:
        return None
    return _attr(sd, "subscription")

# Build customer_id → subscription_id map for manual invoice fallback
customer_to_sub = {}
for s in sub_rows:
    cid = s["customer_id"]
    # Prefer the most recent (highest created) sub per customer
    if cid and (cid not in customer_to_sub or s["created"] > customer_to_sub[cid][1]):
        customer_to_sub[cid] = (s["id"], s["created"])

renewals_per_sub = defaultdict(int)
revenue_per_sub = defaultdict(float)
for inv in invoices:
    if (inv.amount_paid or 0) <= 0:
        continue
    if inv.billing_reason in ("subscription_create", "subscription_update"):
        # skip zero-amount trial creation and plan changes; count cycle + manual
        continue
    sid = invoice_sub_id(inv)
    if not sid and inv.billing_reason == "manual" and inv.customer:
        # Manual invoices (e.g. mid-cycle charge after plan change) — attribute
        # to the customer's subscription if we can find one
        entry = customer_to_sub.get(inv.customer if isinstance(inv.customer, str) else inv.customer.id)
        if entry:
            sid = entry[0]
    if not sid:
        continue
    renewals_per_sub[sid] += 1
    revenue_per_sub[sid] += to_eur(inv.amount_paid, inv.currency)

# Annotate each sub with age, actual funnel step, and expected funnel step
# Step 1 = test box (everyone), Step 2 = 1st renewal billed, Step 3 = 2nd renewal, etc.
# Expected step = which step they SHOULD be on by now, based on subscription age.
TRIAL_DAYS = 9
NOW_TS = dt.datetime.utcnow().timestamp()

def compute_expected_step(age_days, cycle_days):
    if age_days < TRIAL_DAYS:
        return 1
    return 2 + int((age_days - TRIAL_DAYS) // (cycle_days or 28))

for s in sub_rows:
    age = (NOW_TS - s["created"]) / 86400
    s["age_days"] = round(age, 1)
    _created_dt = dt.datetime.utcfromtimestamp(s["created"])
    s["week"] = _created_dt.strftime("%Y-%m") + ":" + _created_dt.strftime("%G-W%V")
    s["actual_step"] = 1 + renewals_per_sub.get(s["id"], 0)
    s["expected_step"] = compute_expected_step(age, s["period_days"] or 28)

    # If this sub is a successor of error-replaced predecessors, the customer
    # actually received those boxes too. Carry them into a customer-level order
    # count for display in the Orders column. Cohort math stays on actual_step
    # (subscription-internal) — display uses display_orders.
    predecessors = predecessor_subs_for_successor.get(s["id"], [])
    extra_orders = 0
    for pred in predecessors:
        # 1 (test box) + N (renewals on predecessor)
        extra_orders += 1 + renewals_per_sub.get(pred.id, 0)
    s["predecessor_orders"] = extra_orders
    s["display_orders"] = s["actual_step"] + extra_orders

# Per-customer order history (kept for payback analysis — tracks ALL paid invoices)
by_customer = defaultdict(list)
for inv in invoices:
    if (inv.amount_paid or 0) <= 0:
        continue
    by_customer[inv.customer].append({
        "id": inv.id,
        "created": inv.created,
        "amount_eur": round(to_eur(inv.amount_paid, inv.currency), 2),
        "currency": inv.currency,
        "billing_reason": inv.billing_reason,
        "sub_id": invoice_sub_id(inv),
    })
for cid in by_customer:
    by_customer[cid].sort(key=lambda x: x["created"])

# ------------------------------------------------------------
# COHORT FUNNEL — time-aware retention
# For each step S (1..5+):
#   due     = subs that should have reached step S by now (based on age)
#   reached = subs that actually reached step S (paid S-1 renewals)
#   pending = subs that haven't yet had time to reach S (still in pipeline, not canceled)
#   lost    = subs that should have but didn't (canceled/canceling without paying enough)
# Conversion % = reached / due (only counts mature data).
# ------------------------------------------------------------
def funnel_for(subs_list):
    """Step-by-step funnel: each step is conditional on reaching the previous.
      reached = actual_step >= S (paid through this step)
      lost    = reached step S-1 but canceled/canceling before reaching S
      pending = reached step S-1 but didn't reach S yet, still alive
    Subs that dropped before step S-1 are NOT counted in this step's funnel.
    Conversion % = reached / (reached + lost) — % among those who decided
    after reaching the previous step.
    """
    steps = []
    for S in (1, 2, 3, 4, 5):
        due = reached = lost = pending = 0
        for s in subs_list:
            if s["actual_step"] >= S:
                reached += 1
            elif S == 1 or s["actual_step"] >= S - 1:
                # Reached the previous step; in this step's denominator
                if s["status"] in ("canceled", "canceling", "paused"):
                    lost += 1
                else:
                    pending += 1
            # else: dropped out before reaching prior step — not in this funnel
            if s["expected_step"] >= S:
                due += 1
        decided = reached + lost
        conv = round(reached / decided * 100, 1) if decided else None
        steps.append({
            "step": S,
            "due": due, "reached": reached, "pending": pending, "lost": lost,
            "conversion": conv,
        })
    return steps

total_funnel_steps = funnel_for(sub_rows)

# Per-cohort: group subs by creation month
subs_by_cohort = defaultdict(list)
for s in sub_rows:
    cohort = dt.datetime.utcfromtimestamp(s["created"]).strftime("%Y-%m")
    subs_by_cohort[cohort].append(s)

# Revenue BILLED during each calendar month — gross PaymentIntents minus refunds.
# Group by Warsaw timezone (Stripe account TZ) to match Stripe Dashboard exactly.
# Covers all payment methods (cards, BLIK, Klarna, etc.).
import zoneinfo
WARSAW = zoneinfo.ZoneInfo("Europe/Warsaw")
def month_warsaw(unix_ts):
    return dt.datetime.fromtimestamp(unix_ts, tz=WARSAW).strftime("%Y-%m")

revenue_by_calendar_month = defaultdict(float)
for pi in payment_intents:
    month = month_warsaw(pi.created)
    revenue_by_calendar_month[month] += to_eur(pi.amount, pi.currency)
# Subtract refunds (attributed to the month the refund was issued)
for r in refunds:
    month = month_warsaw(r.created)
    revenue_by_calendar_month[month] -= to_eur(r.amount, r.currency)

# LTV per cohort: map customer_id → cohort month + week, then sum payments
customer_cohort = {}       # customer_id → "YYYY-MM"
customer_cohort_week = {}  # customer_id → "YYYY-MM:YYYY-Wnn" (month-scoped)
for s in sub_rows:
    cid = s["customer_id"]
    created_dt = dt.datetime.utcfromtimestamp(s["created"])
    cohort = created_dt.strftime("%Y-%m")
    week = cohort + ":" + created_dt.strftime("%G-W%V")
    if cid not in customer_cohort or cohort < customer_cohort[cid]:
        customer_cohort[cid] = cohort
        customer_cohort_week[cid] = week

# LTV from PaymentIntents (includes test box one-off payments + subscription renewals)
# minus refunds. Grouped by customer's signup cohort month/week.
ltv_by_cohort = defaultdict(float)
ltv_by_week = defaultdict(float)
_pi_by_customer = defaultdict(float)
_pi_to_customer = {}  # PI id → customer id (for refund attribution)
_first_pi_date = {}   # customer_id → earliest PaymentIntent timestamp
for pi in payment_intents:
    cid = pi.customer if isinstance(pi.customer, str) else _attr(pi.customer, "id")
    if cid and cid not in EXCLUDE_CUSTOMER_IDS:
        _pi_by_customer[cid] += to_eur(pi.amount, pi.currency)
        _pi_to_customer[pi.id] = cid
        if cid not in _first_pi_date or pi.created < _first_pi_date[cid]:
            _first_pi_date[cid] = pi.created
# Subtract refunds
for r in refunds:
    pi_id = _attr(r, "payment_intent")
    cid = _pi_to_customer.get(pi_id)
    if cid:
        _pi_by_customer[cid] -= to_eur(r.amount, r.currency)
# Add manual pre-Stripe LTV adjustments
for cid, adj in MANUAL_LTV_EUR.items():
    _pi_by_customer[cid] += adj
for cid, total in _pi_by_customer.items():
    cohort = customer_cohort.get(cid)
    week = customer_cohort_week.get(cid)
    if not cohort:
        continue
    ltv_by_cohort[cohort] += total
    if week:
        ltv_by_week[week] += total

# Snapshot cohort-eligible LTV before adding display-only adjustments
_pi_by_customer_cohort = dict(_pi_by_customer)

# Add display-only LTV (shown on sub row but excluded from cohort LTV/CAC)
for cid, adj in MANUAL_LTV_DISPLAY_ONLY_EUR.items():
    _pi_by_customer[cid] += adj

# Annotate each sub with per-customer LTV (includes display-only)
for s in sub_rows:
    s["ltv_eur"] = round(_pi_by_customer.get(s["customer_id"], 0), 2)
    first_pi = _first_pi_date.get(s["customer_id"])
    if first_pi and first_pi < s["created"]:
        s["created"] = first_pi
        # Recalculate age and week key based on real start date
        age = (NOW_TS - first_pi) / 86400
        s["age_days"] = round(age, 1)
        _created_dt = dt.datetime.utcfromtimestamp(first_pi)
        s["week"] = _created_dt.strftime("%Y-%m") + ":" + _created_dt.strftime("%G-W%V")

# Rebuild cohort mapping after start date correction
customer_cohort.clear()
customer_cohort_week.clear()
for s in sub_rows:
    cid = s["customer_id"]
    created_dt = dt.datetime.utcfromtimestamp(s["created"])
    cohort = created_dt.strftime("%Y-%m")
    week = cohort + ":" + created_dt.strftime("%G-W%V")
    if cid not in customer_cohort or cohort < customer_cohort[cid]:
        customer_cohort[cid] = cohort
        customer_cohort_week[cid] = week

# Rebuild LTV by cohort/week with corrected dates (using cohort-eligible LTV only)
ltv_by_cohort.clear()
ltv_by_week.clear()
for cid, total in _pi_by_customer_cohort.items():
    cohort = customer_cohort.get(cid)
    week = customer_cohort_week.get(cid)
    if not cohort:
        continue
    ltv_by_cohort[cohort] += total
    if week:
        ltv_by_week[week] += total

# Rebuild cohort groupings after start date correction
subs_by_cohort = defaultdict(list)
for s in sub_rows:
    cohort = dt.datetime.utcfromtimestamp(s["created"]).strftime("%Y-%m")
    subs_by_cohort[cohort].append(s)
total_funnel_steps = funnel_for(sub_rows)

# Group subs by month-scoped week (using s["week"] which is "YYYY-MM:YYYY-Wnn")
subs_by_week = defaultdict(list)
for s in sub_rows:
    subs_by_week[s["week"]].append(s)

def _week_label(scoped_week):
    """Convert '2026-04:2026-W16' → 'W16 (Apr 14)'"""
    iso_week = scoped_week.split(":")[-1]  # extract "2026-W16"
    year, wn = int(iso_week[:4]), int(iso_week[6:])
    monday = dt.date.fromisocalendar(year, wn, 1)
    return f"W{wn} ({monday.strftime('%b %d')})"

def _build_cohort_entry(key, subs_list, ad_spend_raw, ltv_raw, label=None):
    size = len(subs_list)
    ad_spend = round(ad_spend_raw, 0)
    cohort_ltv = round(ltv_raw, 0)
    cac = round(ad_spend / size, 2) if size and ad_spend else 0
    ltv_cac = round(cohort_ltv / ad_spend, 2) if ad_spend > 0 else 0
    active_mrrs = [s["mrr_eur"] for s in subs_list if s["status"] == "active"]
    avg_mrr = round(sum(active_mrrs) / len(active_mrrs), 2) if active_mrrs else 0
    return {
        "cohort": key,
        "label": label or key,
        "size": size,
        "steps": funnel_for(subs_list),
        "revenue_eur": 0,  # only set for monthly
        "ad_spend_eur": ad_spend,
        "cac_eur": cac,
        "cohort_ltv_eur": cohort_ltv,
        "ltv_cac": ltv_cac,
        "avg_mrr_eur": avg_mrr,
        "active_count": len(active_mrrs),
    }

cohort_table = []
for k in sorted(subs_by_cohort.keys()):
    cs = subs_by_cohort[k]
    revenue = revenue_by_calendar_month.get(k, 0.0)
    ad_spend = fb_spend_by_month.get(k, 0)
    cohort_ltv = ltv_by_cohort.get(k, 0)
    size = len(cs)

    # Weekly sub-cohorts for this month (keys are "YYYY-MM:YYYY-Wnn")
    month_weeks = sorted(set(s["week"] for s in cs))
    weeks = []
    for w in month_weeks:
        ws = subs_by_week.get(w, [])
        if ws:
            weeks.append(_build_cohort_entry(
                w, ws,
                fb_spend_by_week.get(w, 0),
                ltv_by_week.get(w, 0),
                label=_week_label(w),
            ))

    entry = _build_cohort_entry(k, cs, ad_spend, cohort_ltv)
    entry["revenue_eur"] = round(revenue, 0)
    entry["weeks"] = weeks
    cohort_table.append(entry)

# ------------------------------------------------------------
# PER-MARKET COHORTS, FUNNEL, KPIs
# ------------------------------------------------------------
MARKETS = ["All", "PL", "NL-BE"]

def _build_kpi(rows):
    sc = Counter(s["status"] for s in rows)
    pc = Counter()
    for s in rows:
        if s["status"] in ("active", "paused", "canceling"):
            pc[(s["status"], s["phase"])] += 1
    mrr = round(sum(s["mrr_eur"] for s in rows if s["status"] == "active"), 2)
    mrr_p = round(sum(s["mrr_eur"] for s in rows if s["status"] == "active" and s["phase"] == "paid"), 2)
    na = max(sc.get("active", 0), 1)
    n30 = sum(1 for s in rows if s["created"] >= d30)
    c30 = sum(1 for s in rows if s["canceled_at"] and s["canceled_at"] >= d30)
    return {
        "active": sc.get("active", 0),
        "active_trial": pc.get(("active", "trial"), 0),
        "active_paid": pc.get(("active", "paid"), 0),
        "paused": sc.get("paused", 0),
        "paused_trial": pc.get(("paused", "trial"), 0),
        "paused_paid": pc.get(("paused", "paid"), 0),
        "canceling": sc.get("canceling", 0),
        "canceling_trial": pc.get(("canceling", "trial"), 0),
        "canceling_paid": pc.get(("canceling", "paid"), 0),
        "canceled": sc.get("canceled", 0),
        "at_risk": sc.get("at_risk", 0),
        "incomplete": sc.get("incomplete", 0),
        "mrr_eur": mrr,
        "mrr_paid_only": mrr_p,
        "arr_eur": round(mrr * 12, 2),
        "avg_mrr": round(mrr / na, 2),
        "new_30d": n30,
        "churned_30d": c30,
    }

def _build_cohort_table_for(rows, mkt_revenue_month, mkt_spend_month, mkt_spend_week):
    # Group by month
    by_cohort = defaultdict(list)
    for s in rows:
        cohort = dt.datetime.utcfromtimestamp(s["created"]).strftime("%Y-%m")
        by_cohort[cohort].append(s)
    # Group by week
    by_week = defaultdict(list)
    for s in rows:
        by_week[s["week"]].append(s)
    # LTV per cohort/week for this market subset (cohort-eligible only, no display-only)
    cust_ids = {s["customer_id"] for s in rows}
    m_ltv_by_cohort = defaultdict(float)
    m_ltv_by_week = defaultdict(float)
    for cid in cust_ids:
        total = _pi_by_customer_cohort.get(cid, 0)
        cohort = customer_cohort.get(cid)
        week = customer_cohort_week.get(cid)
        if cohort:
            m_ltv_by_cohort[cohort] += total
        if week:
            m_ltv_by_week[week] += total
    table = []
    for k in sorted(by_cohort.keys()):
        cs = by_cohort[k]
        revenue = mkt_revenue_month.get(k, 0.0)
        ad_spend = mkt_spend_month.get(k, 0)
        cohort_ltv = m_ltv_by_cohort.get(k, 0)
        month_weeks = sorted(set(s["week"] for s in cs))
        weeks = []
        for w in month_weeks:
            ws = by_week.get(w, [])
            if ws:
                weeks.append(_build_cohort_entry(
                    w, ws,
                    mkt_spend_week.get(w, 0),
                    m_ltv_by_week.get(w, 0),
                    label=_week_label(w),
                ))
        entry = _build_cohort_entry(k, cs, ad_spend, cohort_ltv)
        entry["revenue_eur"] = round(revenue, 0)
        entry["weeks"] = weeks
        table.append(entry)
    return table

now_ts = dt.datetime.utcnow().timestamp()
d30 = now_ts - 30 * 86400

# Per-market revenue: attribute each PaymentIntent to its customer's market
_cust_market = {}  # customer_id → market
for s in sub_rows:
    _cust_market[s["customer_id"]] = s["market"]

revenue_by_market_month = defaultdict(lambda: defaultdict(float))  # market → month → EUR
for pi in payment_intents:
    cid = pi.customer if isinstance(pi.customer, str) else _attr(pi.customer, "id")
    mkt = _cust_market.get(cid, "Other")
    month = month_warsaw(pi.created)
    revenue_by_market_month[mkt][month] += to_eur(pi.amount, pi.currency)
    revenue_by_market_month["All"][month] += to_eur(pi.amount, pi.currency)
for r in refunds:
    pi_id = _attr(r, "payment_intent")
    cid = _pi_to_customer.get(pi_id)
    if cid:
        mkt = _cust_market.get(cid, "Other")
        month = month_warsaw(r.created)
        revenue_by_market_month[mkt][month] -= to_eur(r.amount, r.currency)
        revenue_by_market_month["All"][month] -= to_eur(r.amount, r.currency)

# Ad spend per market (from campaign-level FB data)
fb_spend_by_market_month = {
    "All": fb_spend_by_month,
    "PL": fb_spend_market_month.get("PL", {}),
    "NL-BE": fb_spend_market_month.get("NL-BE", {}),
    "Other": {},
}
fb_spend_by_market_week = {
    "All": fb_spend_by_week,
    "PL": fb_spend_market_week.get("PL", {}),
    "NL-BE": fb_spend_market_week.get("NL-BE", {}),
    "Other": {},
}

cohorts_by_market = {}
funnel_by_market = {}
kpi_by_market = {}
for mkt in MARKETS:
    if mkt == "All":
        mkt_subs = sub_rows
    else:
        mkt_subs = [s for s in sub_rows if s["market"] == mkt]
    cohorts_by_market[mkt] = _build_cohort_table_for(
        mkt_subs,
        revenue_by_market_month[mkt],
        fb_spend_by_market_month.get(mkt, {}),
        fb_spend_by_market_week.get(mkt, {}),
    )
    funnel_by_market[mkt] = funnel_for(mkt_subs)
    kpi_by_market[mkt] = _build_kpi(mkt_subs)

print(f"   market breakdown: " + ", ".join(f"{m}={kpi_by_market[m]['active']}active" for m in MARKETS))

# ------------------------------------------------------------
# PRODUCTION FORECAST (active subs only, project upcoming charges)
# ------------------------------------------------------------
def forecast_window(days):
    now = dt.datetime.utcnow().timestamp()
    horizon = now + days * 86400
    by_product = defaultdict(lambda: {"jars": 0, "subs": set()})
    total_jars = 0
    total_subs = set()
    for s in sub_rows:
        if s["status"] != "active":
            continue
        if not s["current_period_end"] or not s["period_days"]:
            continue
        next_charge = s["current_period_end"]
        period_secs = s["period_days"] * 86400
        # walk forward; cap at 25 cycles to avoid runaway
        for _ in range(25):
            if next_charge > horizon:
                break
            if next_charge >= now:
                for it in s["items"]:
                    by_product[it["product_name"]]["jars"] += it["qty"]
                    by_product[it["product_name"]]["subs"].add(s["id"])
                total_jars += s["n_jars"]
                total_subs.add(s["id"])
            next_charge += period_secs

    products = sorted(
        [{"product": p, "jars": v["jars"], "subs": len(v["subs"])} for p, v in by_product.items()],
        key=lambda x: -x["jars"],
    )
    return {
        "products": products,
        "total_jars": total_jars,
        "total_subs": len(total_subs),
    }

forecast = {n: forecast_window(n) for n in (7, 14, 30, 60, 90)}

# ------------------------------------------------------------
# PAYBACK TIMELINE (per-customer cumulative revenue)
# ------------------------------------------------------------
ltv_data = []
for cid, orders in by_customer.items():
    if not orders:
        continue
    first = orders[0]["created"]
    cumulative = 0.0
    timeline = []
    for o in orders:
        cumulative += o["amount_eur"]
        days_since_first = (o["created"] - first) / 86400
        timeline.append({"days": round(days_since_first, 1), "cum": round(cumulative, 2)})
    ltv_data.append({
        "customer_id": cid,
        "first_order": first,
        "n_orders": len(orders),
        "total_eur": round(cumulative, 2),
        "timeline": timeline,
    })

# ------------------------------------------------------------
# KPIs (use pre-computed from market loop above)
# ------------------------------------------------------------
kpi_all = kpi_by_market["All"]

# Language breakdown of active MRR
mrr_by_lang = defaultdict(float)
for s in sub_rows:
    if s["status"] == "active":
        mrr_by_lang[s["lang"] or "?"] += s["mrr_eur"]
mrr_by_lang = {k: round(v, 2) for k, v in sorted(mrr_by_lang.items(), key=lambda x: -x[1])}

# Cycle breakdown of active subs
cycle_count = Counter()
for s in sub_rows:
    if s["status"] == "active":
        d = s["period_days"]
        if d == 14: cycle_count["14d"] += 1
        elif d == 28: cycle_count["28d"] += 1
        elif d == 30: cycle_count["1mo"] += 1
        elif d in (7 * n for n in (4, 6, 8)): cycle_count[f"{d//7}w"] += 1
        else: cycle_count[f"{d}d"] += 1

# ------------------------------------------------------------
# ASSEMBLE PAYLOAD
# ------------------------------------------------------------
data = {
    "generated_at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
    "cutoff_date": CUTOFF_DATE,
    "fx_rates": FX_TO_EUR,
    "kpi": kpi_all,
    "mrr_by_lang": mrr_by_lang,
    "cycle_count": dict(cycle_count),
    "subs": sub_rows,
    "cohorts": cohorts_by_market["All"],
    "total_funnel_steps": total_funnel_steps,
    "trial_days": TRIAL_DAYS,
    "forecast": forecast,
    "ltv": ltv_data,
    "markets": MARKETS,
    "cohorts_by_market": cohorts_by_market,
    "funnel_by_market": funnel_by_market,
    "kpi_by_market": kpi_by_market,
}

# ------------------------------------------------------------
# RENDER HTML
# ------------------------------------------------------------
HTML_TEMPLATE = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>ZoozyJars · Subscriptions Dashboard</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><rect width='100' height='100' rx='20' fill='%239B7D35'/><path d='M20 70 L35 45 L50 55 L65 30 L80 40' stroke='white' stroke-width='6' fill='none' stroke-linecap='round' stroke-linejoin='round'/><circle cx='75' cy='22' r='5' fill='white'/><circle cx='65' cy='22' r='5' fill='white'/><circle cx='70' cy='15' r='5' fill='white'/><circle cx='70' cy='26' r='3.5' fill='white'/></svg>">
<style>
* { box-sizing: border-box; }
body { font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif; color: #1a1a1a; background: #faf8f3; margin: 0; }
header { padding: 20px 28px; background: white; border-bottom: 1px solid #e8e4d8; display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; }
h1 { margin: 0; font-size: 19px; font-weight: 600; letter-spacing: -0.2px; }
h1 .accent { color: #5d6f3d; }
.meta { color: #8b8775; font-size: 12px; font-variant-numeric: tabular-nums; text-align: right; }
.meta .updated { display: inline-block; padding: 4px 10px; border-radius: 12px; background: #e6efdc; color: #4a7c4a; font-weight: 500; font-size: 12px; }
.meta .updated .age { font-weight: 400; opacity: 0.7; }
.meta .refresh-btn { margin-left: 6px; padding: 4px 10px; border-radius: 12px; background: white; border: 1px solid #d6d2c5; color: #5d6f3d; font-size: 11px; cursor: pointer; font-weight: 500; }
.meta .refresh-btn:hover { background: #f3efe4; }
.meta .refresh-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.container { padding: 20px 28px 60px; max-width: 1500px; margin: 0 auto; }

/* KPI strip */
.kpi-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-bottom: 20px; }
.kpi { background: white; border: 1px solid #e8e4d8; border-radius: 10px; padding: 14px 16px; }
.kpi .label { font-size: 10px; text-transform: uppercase; color: #8b8775; letter-spacing: 0.7px; font-weight: 500; }
.kpi .value { font-size: 24px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; letter-spacing: -0.5px; }
.kpi .delta { font-size: 11px; color: #8b8775; margin-top: 2px; font-variant-numeric: tabular-nums; }
.kpi.active .value { color: #4a7c4a; }
.kpi.paused .value { color: #b58a30; }
.kpi.canceled .value { color: #a04540; }
.kpi.mrr .value { color: #5d6f3d; }

/* Tabs */
.tabs { display: flex; gap: 0; border-bottom: 1px solid #e8e4d8; margin-bottom: 18px; background: white; border-radius: 10px 10px 0 0; padding: 0 8px; overflow-x: auto; }
.tab { padding: 12px 18px; cursor: pointer; border-bottom: 2px solid transparent; font-weight: 500; color: #8b8775; white-space: nowrap; font-size: 13px; }
.tab:hover { color: #1a1a1a; }
.tab.active { color: #1a1a1a; border-color: #5d6f3d; }
.panel { display: none; }
.panel.active { display: block; }

/* Cards */
.card { background: white; border: 1px solid #e8e4d8; border-radius: 10px; padding: 18px; margin-bottom: 14px; }
.card h3 { margin: 0 0 12px; font-size: 13px; font-weight: 600; text-transform: uppercase; color: #6b6b6b; letter-spacing: 0.5px; }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
.grid-3 { display: grid; grid-template-columns: 2fr 1fr 1fr; gap: 14px; }
@media (max-width: 900px) { .grid-2, .grid-3 { grid-template-columns: 1fr; } }

/* Table */
table { width: 100%; border-collapse: collapse; background: white; border: 1px solid #e8e4d8; border-radius: 10px; overflow: hidden; font-size: 13px; }
th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid #f3efe4; }
th { background: #f7f4eb; font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: #8b8775; cursor: pointer; user-select: none; font-weight: 600; }
th:hover { background: #efebde; }
th.sorted::after { content: " ↓"; color: #5d6f3d; }
th.sorted.asc::after { content: " ↑"; }
tbody tr:hover { background: #fcfaf3; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
.muted { color: #8b8775; }

/* Pills */
.pill { display: inline-block; padding: 2px 9px; border-radius: 12px; font-size: 11px; font-weight: 500; }
.pill.active { background: #e6efdc; color: #4a7c4a; }
.pill.paused { background: #faecc8; color: #8a6a25; }
.pill.canceled { background: #f6d8d4; color: #8b3530; }
.pill.canceling { background: #fde6cf; color: #9a5a25; }
.pill.at_risk { background: #ffd9c5; color: #9a3820; }
.pill.incomplete { background: #e8e8e8; color: #555; }
.pill.trial { background: #e8eef5; color: #4a6585; border: 1px dashed #a8b8c8; }
.pill.paid { background: #f0ede4; color: #6b6b6b; }

/* Filter bar */
.filters { display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; align-items: center; background: white; padding: 10px 12px; border: 1px solid #e8e4d8; border-radius: 10px; }
.filters input, .filters select { padding: 6px 10px; border: 1px solid #d6d2c5; border-radius: 6px; background: white; font: inherit; outline: none; }
.filters input:focus, .filters select:focus { border-color: #5d6f3d; }
.filter-pill { padding: 4px 12px; border-radius: 20px; border: 1px solid #d6d2c5; background: white; cursor: pointer; font-size: 12px; user-select: none; transition: all 0.1s; }
.filter-pill:hover { border-color: #5d6f3d; }
.filter-pill.on { background: #5d6f3d; color: white; border-color: #5d6f3d; }
.filters .sep { color: #d6d2c5; padding: 0 4px; }
.filters .label { font-size: 11px; color: #8b8775; text-transform: uppercase; letter-spacing: 0.5px; font-weight: 500; }

/* Heatmap */
.heat td { text-align: center; }
.heat .hb { display: inline-block; padding: 4px 10px; border-radius: 4px; font-variant-numeric: tabular-nums; font-weight: 500; min-width: 60px; }

/* Forecast */
.window-tabs { display: flex; gap: 6px; margin-bottom: 10px; }
.window-tab { padding: 6px 14px; border: 1px solid #d6d2c5; border-radius: 20px; background: white; cursor: pointer; font-size: 12px; }
.window-tab.on { background: #5d6f3d; color: white; border-color: #5d6f3d; }
.big-num { font-size: 32px; font-weight: 600; color: #5d6f3d; font-variant-numeric: tabular-nums; }

/* Status pie (simple SVG) */
.legend { display: flex; flex-direction: column; gap: 6px; font-size: 12px; }
.legend .row { display: flex; align-items: center; gap: 8px; }
.legend .sw { width: 10px; height: 10px; border-radius: 2px; }

/* Subscription detail row */
.detail { background: #fcfaf3; padding: 12px 16px; font-size: 12px; }
.detail .items { display: flex; gap: 12px; flex-wrap: wrap; }
.detail .item { background: white; padding: 6px 10px; border-radius: 6px; border: 1px solid #e8e4d8; }
.detail .item .qty { color: #5d6f3d; font-weight: 600; }

/* Inputs section */
.input-row { display: flex; align-items: center; gap: 12px; margin-bottom: 14px; }
.input-row input { padding: 8px 12px; border: 1px solid #d6d2c5; border-radius: 6px; font: inherit; width: 120px; }
.input-row label { font-size: 12px; color: #8b8775; text-transform: uppercase; letter-spacing: 0.5px; font-weight: 500; }

a.email { color: #5d6f3d; text-decoration: none; }
a.email:hover { text-decoration: underline; }
.copy { cursor: pointer; opacity: 0.5; font-size: 10px; margin-left: 4px; }
.copy:hover { opacity: 1; }

/* Password lock screen */
#lock-screen { position: fixed; inset: 0; background: #faf8f3; display: none; align-items: center; justify-content: center; z-index: 9999; }
#lock-screen.show { display: flex; }
#lock-box { background: white; padding: 32px 40px; border: 1px solid #e8e4d8; border-radius: 12px; max-width: 360px; width: 90%; text-align: center; }
#lock-box h2 { margin: 0 0 6px; font-size: 18px; }
#lock-box p { margin: 0 0 20px; color: #8b8775; font-size: 13px; }
#lock-input { width: 100%; padding: 10px 14px; border: 1px solid #d6d2c5; border-radius: 6px; font: inherit; outline: none; }
#lock-input:focus { border-color: #5d6f3d; }
#lock-btn { margin-top: 12px; width: 100%; padding: 10px; background: #5d6f3d; color: white; border: 0; border-radius: 6px; font: inherit; font-weight: 500; cursor: pointer; }
#lock-btn:hover { background: #4d5e30; }
#lock-error { color: #a04540; font-size: 12px; margin-top: 10px; min-height: 16px; }
#app { display: none; }
#app.show { display: block; }
</style>
</head>
<body>

<!-- Password lock (shown only if data is encrypted) -->
<div id="lock-screen">
  <div id="lock-box">
    <h2>ZoozyJars Dashboard</h2>
    <p>Enter the access password</p>
    <input type="password" id="lock-input" autofocus autocomplete="current-password">
    <button id="lock-btn">Unlock</button>
    <div id="lock-error"></div>
  </div>
</div>

<div id="app">
<header>
  <h1>ZoozyJars · <span class="accent">Subscriptions</span></h1>
  <div class="meta" id="meta"></div>
</header>

<div class="container">
  <!-- KPI strip -->
  <div class="kpi-row" id="kpi-strip"></div>

  <!-- Tabs -->
  <div class="tabs">
    <div class="tab active" data-panel="overview">Overview</div>
    <div class="tab" data-panel="subs">Subscriptions</div>
    <div class="tab" data-panel="forecast">Production</div>
    <div class="tab" data-panel="cohorts">Cohorts</div>
    <div class="tab" data-panel="payback">Payback</div>
    <div class="tab" data-panel="forecast2">Forecast</div>
  </div>

  <!-- Overview -->
  <div class="panel active" id="panel-overview">
    <div class="filters" id="market-filter-overview">
      <span class="label">Market</span>
      <span class="filter-pill market-pill on" data-market="All">All</span>
      <span class="filter-pill market-pill" data-market="PL">PL</span>
      <span class="filter-pill market-pill" data-market="NL-BE">NL-BE</span>
    </div>
    <div class="grid-3">
      <div class="card">
        <h3>Status breakdown</h3>
        <div style="display:flex; gap:20px; align-items:center;">
          <svg id="status-pie" width="160" height="160" viewBox="0 0 160 160"></svg>
          <div class="legend" id="status-legend"></div>
        </div>
      </div>
      <div class="card">
        <h3>MRR by language (€)</h3>
        <table style="border:0;">
          <tbody id="lang-mrr"></tbody>
        </table>
      </div>
      <div class="card">
        <h3>Billing cycles (active)</h3>
        <table style="border:0;">
          <tbody id="cycle-table"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h3>FX rates (1 → EUR)</h3>
      <div id="fx-rates" class="muted" style="font-size:12px;"></div>
    </div>
  </div>

  <!-- Subscriptions -->
  <div class="panel" id="panel-subs">
    <div class="filters">
      <span class="label">Market</span>
      <select id="filter-market">
        <option value="">all</option>
        <option value="PL">PL</option>
        <option value="NL-BE">NL-BE</option>
      </select>
      <span class="sep">|</span>
      <span class="label">Status</span>
      <span class="filter-pill on" data-status="all">All</span>
      <span class="filter-pill" data-status="active">Active</span>
      <span class="filter-pill" data-status="paused">Paused</span>
      <span class="filter-pill" data-status="canceling">Canceling</span>
      <span class="filter-pill" data-status="canceled">Canceled</span>
      <span class="filter-pill" data-status="at_risk">At risk</span>
      <span class="sep">|</span>
      <span class="label">Lang</span>
      <select id="filter-lang"><option value="">all</option></select>
      <span class="sep">|</span>
      <span class="label">Cycle</span>
      <select id="filter-cycle">
        <option value="">all</option>
        <option value="14">14d</option>
        <option value="28">28d</option>
      </select>
      <span class="sep">|</span>
      <span class="label">Phase</span>
      <select id="filter-phase">
        <option value="">all</option>
        <option value="trial">trial</option>
        <option value="paid">paid</option>
      </select>
      <span class="sep">|</span>
      <span class="label">Orders</span>
      <select id="filter-orders-op" style="padding:6px 8px; border:1px solid #d6d2c5; border-radius:6px;">
        <option value="">any</option>
        <option value=">=">≥</option>
        <option value=">">&gt;</option>
        <option value="=">=</option>
        <option value="<">&lt;</option>
        <option value="<=">≤</option>
      </select>
      <input type="number" id="filter-orders-val" min="0" step="1" placeholder="N" style="width:60px; padding:6px 8px; border:1px solid #d6d2c5; border-radius:6px;">
      <span class="sep">|</span>
      <input id="search" placeholder="email, name, sub_id..." style="flex:1; min-width:200px;">
      <span id="cohort-badge" style="display:none; padding:4px 10px; border-radius:12px; background:#e6efdc; color:#4a7c4a; font-size:12px; font-weight:500;"></span>
      <span class="muted" id="filter-count" style="font-size:12px;"></span>
      <span id="sync-status" style="font-size:12px; padding:4px 10px; border-radius:6px; background:#f3efe4; color:#8b8775;" title="GitHub sync status">⊙ Local only</span>
      <button id="sync-setup" style="padding:4px 10px; border:1px solid #d6d2c5; border-radius:6px; background:white; cursor:pointer; font-size:12px;">⚙ Sync</button>
    </div>
    <table id="subs-table">
      <thead><tr>
        <th data-key="status">Status</th>
        <th data-key="email">Customer</th>
        <th data-key="lang">Lang</th>
        <th class="num" data-key="actual_step" title="Total orders including test box. Refund-after-test counts as 1.">Orders</th>
        <th class="num" data-key="n_jars">Jars</th>
        <th class="num" data-key="period_days">Cycle</th>
        <th class="num" data-key="mrr_eur">MRR €</th>
        <th class="num" data-key="ltv_eur">LTV €</th>
        <th data-key="created">Started</th>
        <th data-key="current_period_end">Next bill</th>
        <th data-key="status_change_at" title="When the sub was canceled (canceled/canceling) or paused (paused)">Canceled / Paused</th>
        <th data-key="cancel_reason" title="Free text. Special: type 'refund' (or 'refund: ...') to mark as refund — orders count drops by 1 and sub rolls back one step in cohort stats. Synced via GitHub.">Cancel reason</th>
      </tr></thead>
      <tbody></tbody>
    </table>
    <datalist id="reason-options"></datalist>
  </div>

  <!-- Forecast -->
  <div class="panel" id="panel-forecast">
    <div class="card">
      <h3>Production forecast — jars needed</h3>
      <div style="display:flex; gap:14px; align-items:end; margin-bottom:14px; flex-wrap: wrap;">
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase; margin-bottom:4px;">From</div>
          <input type="date" id="fc-from" style="padding:8px 10px; border:1px solid #d6d2c5; border-radius:6px; font:inherit;">
        </div>
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase; margin-bottom:4px;">To</div>
          <input type="date" id="fc-to" style="padding:8px 10px; border:1px solid #d6d2c5; border-radius:6px; font:inherit;">
        </div>
        <div style="display:flex; gap:6px; flex-wrap: wrap;">
          <span class="window-tab" data-preset="7">7d</span>
          <span class="window-tab" data-preset="14">14d</span>
          <span class="window-tab on" data-preset="30">30d</span>
          <span class="window-tab" data-preset="60">60d</span>
          <span class="window-tab" data-preset="90">90d</span>
          <span class="window-tab" data-preset="month">This month</span>
          <span class="window-tab" data-preset="next-month">Next month</span>
        </div>
      </div>
      <div style="display:flex; gap:32px; align-items:baseline; margin: 14px 0;">
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase;">Total jars</div>
          <div class="big-num" id="forecast-jars">—</div>
        </div>
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase;">Subscriptions</div>
          <div class="big-num" id="forecast-subs">—</div>
        </div>
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase;">Days in window</div>
          <div class="big-num" id="forecast-days">—</div>
        </div>
        <div class="muted" style="font-size:12px; max-width:340px;">
          Only <b>active</b> subscriptions. Each scheduled billing within the window = one delivery with the same line items.
        </div>
      </div>
      <table>
        <thead><tr>
          <th>Product</th>
          <th class="num">Jars</th>
          <th class="num">Subs</th>
          <th class="num">Avg per sub</th>
        </tr></thead>
        <tbody id="forecast-table"></tbody>
      </table>
    </div>
  </div>

  <!-- Cohorts -->
  <div class="panel" id="panel-cohorts">
    <div class="filters" id="market-filter-bar">
      <span class="label">Market</span>
      <span class="filter-pill market-pill on" data-market="All">All</span>
      <span class="filter-pill market-pill" data-market="PL">PL</span>
      <span class="filter-pill market-pill" data-market="NL-BE">NL-BE</span>
    </div>
    <div class="card">
      <h3>Funnel — retention</h3>
      <div class="muted" style="font-size:12px; margin-bottom: 14px;">
        Conversion = <b>reached / (reached + lost)</b>, i.e. % among subs that already decided.
        <span style="color:#4a6585;">Pipeline</span> = still alive, undecided (in trial or paused). They might still convert or churn.
        Always: <b>reached + lost + pipeline = cohort size</b>.
      </div>
      <div id="total-funnel" style="display:flex; gap:14px; align-items:stretch; padding: 4px 0 8px;"></div>
    </div>
    <div class="card">
      <h3>Cohorts by signup month</h3>
      <div class="muted" style="font-size:12px; margin-bottom:10px;">
        Each cell: <b>reached / decided</b> · <b>%</b> · <span style="color:#4a6585;">+ pipeline</span>. "—" means no one decided yet (all in pipeline).
      </div>
      <table class="heat" id="cohort-table-wrap">
        <thead><tr>
          <th>Cohort</th>
          <th class="num">Size</th>
          <th class="num" title="Currently active (paying) subscriptions">Active</th>
          <th class="num" title="Size - Active">Lost</th>
          <th class="num">2nd (1st renewal)</th>
          <th class="num">3rd (2nd renewal)</th>
          <th class="num">4th</th>
          <th class="num">5+</th>
          <th class="num" title="All renewal revenue billed during this calendar month, regardless of which cohort the subscription belongs to.">Revenue €</th>
          <th class="num" title="Average MRR of active subscriptions in this cohort">Avg MRR €</th>
          <th class="num" title="Facebook Ads spend in this month (EUR)">Ad Spend €</th>
          <th class="num" title="Cost per acquisition = Ad Spend / Cohort Size">CAC €</th>
          <th class="num" title="Total lifetime value of all customers in this cohort">LTV €</th>
          <th class="num" title="Total LTV / Total Ad Spend">LTV/CAC</th>
        </tr></thead>
        <tbody id="cohort-table"></tbody>
      </table>
    </div>
  </div>

  <!-- Payback -->
  <div class="panel" id="panel-payback">
    <div class="card">
      <h3>Payback period</h3>
      <div class="input-row">
        <label>CAC (€)</label>
        <input type="number" id="cac-input" value="25" step="1" min="1">
        <span class="muted" style="font-size:12px;">Average cost to acquire one customer (Meta ads + other). Edit and everything recalculates.</span>
      </div>
      <div class="grid-3" style="margin-top:14px;">
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase;">Recovered (total)</div>
          <div class="big-num" id="pb-recovered">—</div>
          <div class="muted" id="pb-recovered-pct" style="font-size:12px;">—</div>
        </div>
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase;">Median days to payback</div>
          <div class="big-num" id="pb-median">—</div>
          <div class="muted" style="font-size:12px;">only among those who recovered</div>
        </div>
        <div>
          <div class="muted" style="font-size:11px; text-transform:uppercase;">Avg LTV €</div>
          <div class="big-num" id="pb-ltv">—</div>
          <div class="muted" id="pb-ltv-cac" style="font-size:12px;">—</div>
        </div>
      </div>
      <div style="margin-top:18px;">
        <h3 style="margin-bottom:8px;">% of customers recovered by...</h3>
        <table>
          <thead><tr>
            <th>Period</th>
            <th class="num">Customers</th>
            <th class="num">% of cohort</th>
          </tr></thead>
          <tbody id="pb-buckets"></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- Forecast -->
  <div class="panel" id="panel-forecast2">
    <div class="card">
      <h3>Forecast — adjustable parameters</h3>
      <div class="muted" style="font-size:12px; margin-bottom:14px;">
        Edit any parameter — table recalculates live. Defaults pulled from current data and assumptions you've shared.
      </div>
      <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px;">
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Daily acquisition rate</label>
          <input type="number" id="fc2-acq" step="0.1" min="0" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
          <div class="muted" style="font-size:11px; margin-top:3px;" id="fc2-acq-hint"></div>
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Trial → 1st renewal (r1)</label>
          <input type="number" id="fc2-r1" step="0.05" min="0" max="1" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
          <div class="muted" style="font-size:11px; margin-top:3px;">% past trial</div>
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Per-cycle retention (r2)</label>
          <input type="number" id="fc2-r2" step="0.05" min="0" max="1" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
          <div class="muted" style="font-size:11px; margin-top:3px;">% renewal-to-renewal</div>
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">CAC €</label>
          <input type="number" id="fc2-cac" step="1" min="0" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Renewal margin %</label>
          <input type="number" id="fc2-margin" step="0.05" min="0" max="1" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Test box price €</label>
          <input type="number" id="fc2-tbprice" step="1" min="0" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Test box jars</label>
          <input type="number" id="fc2-tbjars" step="1" min="0" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Cycle days</label>
          <input type="number" id="fc2-cycle" step="1" min="1" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Trial days</label>
          <input type="number" id="fc2-trial" step="1" min="0" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
        <div>
          <label class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:block; margin-bottom:4px;">Months forward</label>
          <input type="number" id="fc2-months" step="1" min="1" max="12" style="width:100%; padding:8px; border:1px solid #d6d2c5; border-radius:6px;">
        </div>
      </div>
    </div>

    <div class="card">
      <h3>Forecast results</h3>
      <table id="fc2-table">
        <thead><tr>
          <th>Month</th>
          <th class="num" title="All subs alive at end of month (incl. trial)">Active (end)</th>
          <th class="num" title="Subs past trial actually paying">Paying (end)</th>
          <th class="num">MRR €</th>
          <th class="num">New acq</th>
          <th class="num" title="Test boxes shipped this month × jars per box">TB jars</th>
          <th class="num" title="Renewal jars shipped">Ren jars</th>
          <th class="num" title="Total jars">Total jars</th>
          <th class="num" title="Test box revenue this month">TB rev €</th>
          <th class="num" title="Renewal revenue this month">Ren rev €</th>
          <th class="num">Revenue €</th>
          <th class="num" title="CAC × new acquisitions this month">CAC spend €</th>
          <th class="num" title="Revenue − CAC (no COGS)">Cashflow €</th>
          <th class="num" title="Renewal margin − CAC (with COGS)">P&L €</th>
          <th class="num" title="Cumulative P&L">P&L cum €</th>
        </tr></thead>
        <tbody></tbody>
      </table>
      <div id="fc2-summary" class="muted" style="margin-top:12px; font-size:12px;"></div>
    </div>
  </div>

</div><!-- /#app -->

<script>
let DATA = __DATA__;
const ENCRYPTED = __ENCRYPTED__;

// ============ utilities ============
const fmt = {
  eur: n => "€" + (n || 0).toLocaleString("en-US", {maximumFractionDigits: 0}),
  eur2: n => "€" + (n || 0).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2}),
  num: n => (n || 0).toLocaleString("en-US"),
  pct: n => (n || 0).toFixed(1) + "%",
  date: ts => ts ? new Date(ts * 1000).toISOString().slice(0, 10) : "—",
  daysAgo: ts => ts ? Math.round((Date.now()/1000 - ts) / 86400) + "d" : "—",
};

// ============ KPI strip ============
function renderKPI() {
  const k = getMarketData().kpi;
  // "Last updated" with relative age
  const gen = new Date(DATA.generated_at);
  const ageMs = Date.now() - gen.getTime();
  const ageMin = Math.floor(ageMs / 60000);
  const ageHr = Math.floor(ageMin / 60);
  const ageStr = ageMin < 1 ? "just now"
    : ageMin < 60 ? `${ageMin} min ago`
    : ageHr < 24 ? `${ageHr}h ago`
    : `${Math.floor(ageHr/24)}d ago`;
  const genLocal = gen.toLocaleString("en-GB", {
    year: "numeric", month: "short", day: "2-digit",
    hour: "2-digit", minute: "2-digit", timeZone: "Europe/Warsaw"
  });
  document.getElementById("meta").innerHTML =
    `<div><span class="updated">⟳ Updated ${genLocal} <span class="age">· ${ageStr}</span></span>` +
    `<button id="refresh-btn" class="refresh-btn" title="Force a fresh rebuild from Stripe (requires PAT with Actions permission)">↻ Refresh now</button></div>` +
    `<div style="margin-top:6px; font-size:11px;">Data from <b>${DATA.cutoff_date}</b> · ${DATA.subs.length} subs · ${DATA.ltv.length} customers</div>`;
  document.getElementById("refresh-btn").onclick = triggerRebuild;
  const cards = [
    {cls: "active", label: "Active", value: fmt.num(k.active), delta: `${k.active_paid} paying · ${k.active_trial} in trial`},
    {cls: "paused", label: "Paused", value: fmt.num(k.paused), delta: `${k.paused_paid} paid · ${k.paused_trial} in trial`},
    {cls: "", label: "Canceling", value: fmt.num(k.canceling), delta: `${k.canceling_paid} paid · ${k.canceling_trial} in trial`},
    {cls: "canceled", label: "Canceled", value: fmt.num(k.canceled), delta: `−${k.churned_30d} in 30d`},
    {cls: "mrr", label: "MRR €", value: fmt.eur(k.mrr_eur), delta: `paid-only €${fmt.num(k.mrr_paid_only)}`},
    {cls: "mrr", label: "ARR €", value: fmt.eur(k.arr_eur), delta: ""},
    {cls: "", label: "Avg sub", value: fmt.eur2(k.avg_mrr), delta: "MRR / active"},
    {cls: "", label: "New 30d", value: fmt.num(k.new_30d), delta: "new subs"},
  ];
  document.getElementById("kpi-strip").innerHTML = cards.map(c =>
    `<div class="kpi ${c.cls}">
       <div class="label">${c.label}</div>
       <div class="value">${c.value}</div>
       <div class="delta">${c.delta || "&nbsp;"}</div>
     </div>`
  ).join("");
}

// ============ Status pie (SVG) ============
function renderStatusPie() {
  const k = getMarketData().kpi;
  const data = [
    {label: "Active", value: k.active, color: "#5d8a3d"},
    {label: "Paused", value: k.paused, color: "#d4a843"},
    {label: "Canceling", value: k.canceling, color: "#c87830"},
    {label: "Canceled", value: k.canceled, color: "#b85450"},
    {label: "At risk", value: k.at_risk, color: "#9a3820"},
    {label: "Incomplete", value: k.incomplete, color: "#999"},
  ].filter(d => d.value > 0);
  const total = data.reduce((s, d) => s + d.value, 0) || 1;
  const cx = 80, cy = 80, r = 70;
  let angle = -Math.PI / 2;
  const arcs = data.map(d => {
    const slice = (d.value / total) * 2 * Math.PI;
    const x1 = cx + r * Math.cos(angle), y1 = cy + r * Math.sin(angle);
    angle += slice;
    const x2 = cx + r * Math.cos(angle), y2 = cy + r * Math.sin(angle);
    const large = slice > Math.PI ? 1 : 0;
    return `<path d="M ${cx} ${cy} L ${x1} ${y1} A ${r} ${r} 0 ${large} 1 ${x2} ${y2} Z" fill="${d.color}"/>`;
  }).join("");
  document.getElementById("status-pie").innerHTML = arcs;
  document.getElementById("status-legend").innerHTML = data.map(d =>
    `<div class="row"><div class="sw" style="background:${d.color}"></div>
       <span>${d.label}</span>
       <span class="muted">${d.value} · ${(d.value/total*100).toFixed(0)}%</span>
     </div>`
  ).join("");
}

// ============ Lang & cycle tables ============
function renderSecondaryTables() {
  const lang = Object.entries(DATA.mrr_by_lang);
  const total = lang.reduce((s, [_, v]) => s + v, 0) || 1;
  document.getElementById("lang-mrr").innerHTML = lang.map(([k, v]) =>
    `<tr><td>${k}</td><td class="num">${fmt.eur(v)}</td><td class="num muted">${(v/total*100).toFixed(0)}%</td></tr>`
  ).join("");
  const cycles = Object.entries(DATA.cycle_count);
  const cTotal = cycles.reduce((s, [_, v]) => s + v, 0) || 1;
  document.getElementById("cycle-table").innerHTML = cycles.map(([k, v]) =>
    `<tr><td>${k}</td><td class="num">${v}</td><td class="num muted">${(v/cTotal*100).toFixed(0)}%</td></tr>`
  ).join("");
  document.getElementById("fx-rates").textContent =
    Object.entries(DATA.fx_rates).map(([k, v]) => `${k.toUpperCase()} → ${v}`).join("  ·  ");
}

// ============ Subscriptions table ============
let marketFilter = "All";  // global market filter: "All", "PL", "NL-BE"
let subsState = {status: "all", lang: "", cycle: "", phase: "", search: "", ordersOp: "", ordersVal: null, cohort: "", week: "", market: "", sortKey: "mrr_eur", sortDir: -1};

function subCohortKey(s) {
  return new Date(s.created * 1000).toISOString().slice(0, 7); // YYYY-MM
}

// ----- Cancel-reason store with GitHub sync -----
const REASON_KEY = "zj_cancel_reasons";
const PAT_KEY = "zj_github_pat";
const DEFAULT_PAT = "__GITHUB_PAT__";
const REPO = "is181281/zoozyjars-dashboard";
// Cancel reasons live in Supabase, reached through an edge function. They used
// to be a JSON file pushed from the browser with a GitHub token baked into this
// page: the token expired in June, the failure showed as a small "Bad PAT"
// label, and four months of reasons never left the browser that typed them.
// The analytics key below opens nothing but these two calls.
const REASONS_URL = "__SUPABASE_URL__/functions/v1/cancel-reasons";
const ANALYTICS_KEY = "__ANALYTICS_KEY__";
function reasonHeaders() {
  return {"x-analytics-key": ANALYTICS_KEY, "Content-Type": "application/json"};
}
let saveDebounce = null;

function loadReasons() {
  try {
    const raw = JSON.parse(localStorage.getItem(REASON_KEY) || "{}");
    // Migrate old format (string values) → new format ({reason: string})
    const out = {};
    for (const [k, v] of Object.entries(raw)) {
      out[k] = (typeof v === "string") ? {reason: v} : (v || {});
    }
    return out;
  } catch { return {}; }
}
function setReasons(obj) {
  localStorage.setItem(REASON_KEY, JSON.stringify(obj));
}
function getAnnotation(subId) {
  return loadReasons()[subId] || {};
}
function setAnnotationField(subId, field, value) {
  const all = loadReasons();
  all[subId] = all[subId] || {};
  if (value === null || value === false || value === "" || value === undefined) {
    delete all[subId][field];
    if (Object.keys(all[subId]).length === 0) delete all[subId];
  } else {
    all[subId][field] = value;
  }
  setReasons(all);
  scheduleGithubSave(subId);
}
function saveReason(subId, text) {
  setAnnotationField(subId, "reason", text && text.trim() ? text.trim() : null);
  refreshReasonOptions();
}
function saveRefundFlag(subId, flag) {
  setAnnotationField(subId, "refund", flag ? true : null);
}
function refreshReasonOptions() {
  const all = loadReasons();
  const unique = [...new Set(Object.values(all).map(v => v.reason).filter(Boolean))].sort();
  document.getElementById("reason-options").innerHTML =
    unique.map(v => `<option value="${v.replace(/"/g, '&quot;')}"></option>`).join("");
}
// Apply annotations to DATA.subs.
// Special: if cancel_reason starts with "refund" (case-insensitive), the sub
// is statistically treated as having one fewer order → rolls back one cohort
// step and contributes 0 to MRR (because that order's money was returned).
function isRefundReason(text) {
  return !!(text && /^\s*refund\b/i.test(text));
}
function annotateReasons() {
  const all = loadReasons();
  for (const s of DATA.subs) {
    const ann = all[s.id] || {};
    s.cancel_reason = ann.reason || "";
    s.refund_after_test = isRefundReason(s.cancel_reason);
    // display_orders comes from Python (includes predecessor's boxes for
    // error+replacement successors). Fall back to actual_step.
    const base = (s.display_orders != null ? s.display_orders : s.actual_step);
    if (s.refund_after_test) {
      s._effective_step = Math.max(1, base - 1);
      s._effective_status = s.status;
      s._effective_mrr = 0;
    } else {
      s._effective_step = base;
      s._effective_status = s.status;
      s._effective_mrr = s.mrr_eur;
    }
    // Unified sort key for the Canceled / Paused column:
    // pause date for paused subs, cancel date otherwise.
    s.status_change_at = s.status === "paused" ? (s.paused_at || null) : (s.canceled_at || null);
  }
}

function setSyncStatus(text, color) {
  const el = document.getElementById("sync-status");
  el.textContent = text;
  el.style.background = color === "ok" ? "#e6efdc" :
                        color === "err" ? "#f6d8d4" :
                        color === "busy" ? "#faecc8" : "#f3efe4";
  el.style.color = color === "ok" ? "#4a7c4a" :
                   color === "err" ? "#a04540" :
                   color === "busy" ? "#8a6a25" : "#8b8775";
}

async function fetchReasonsRemote() {
  try {
    const r = await fetch(REASONS_URL + "?t=" + Date.now(), {headers: reasonHeaders()});
    if (!r.ok) return null;
    const d = await r.json();
    return d.reasons || null;
  } catch (e) {
    return null;
  }
}

// ----- Lovable subscription_exits (structured exit reasons from cancel/pause flow) -----
const EXIT_REASON_LABELS = {
  not_eating: "Nie je (not eating)",
  want_to_test_first: "Chce przetestować (test first)",
  didnt_realize_subscription: "Nie wiedział o subskrypcji",
  too_expensive: "Za drogo",
  dog_health_issues: "Problemy zdrowotne psa",
  switching_food: "Zmiana karmy",
  other: "Inne",
  quality_issue: "Jakość / opakowanie / dostawa",
  found_alternative: "Inna karma",
  health_change: "Zmiana potrzeb zdrowotnych",
  have_stock: "Pauza: zapas",
  vacation: "Pauza: urlop",
  dog_sick: "Pauza: pies choruje",
  tight_budget: "Pauza: budżet",
  dog_refused: "Pauza: pies nie je",
};
// Exits are read from the site's current Supabase project; the old Lovable one stopped getting exits on 2026-09-04.
const LOVABLE_ANALYTICS_URL = "__SUPABASE_URL__/functions/v1/get-analytics-data";
const SUPABASE_ANON_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InBkb3VwdGRteGZobWd6dHZkdmxvIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODIzOTkxNjcsImV4cCI6MjA5Nzk3NTE2N30.fdQVaFGlnWWKWDITZIrc1pA716-QVZOdEick8zQYlrs";

async function fetchSubscriptionExits() {
  try {
    const r = await fetch(LOVABLE_ANALYTICS_URL + "?table=subscription_exits&limit=1000", {
      headers: {"x-analytics-key": ANALYTICS_KEY, "Authorization": "Bearer " + SUPABASE_ANON_KEY, "apikey": SUPABASE_ANON_KEY}
    });
    if (!r.ok) return [];
    const j = await r.json();
    return j.data || [];
  } catch (e) {
    console.warn("Failed to fetch subscription_exits:", e);
    return [];
  }
}

function mergeExitReasons(exits) {
  // Build map: subscription_id → reason label (from Lovable exit survey)
  // These serve as auto-populated defaults; manual reasons in localStorage take precedence.
  const all = loadReasons();
  let added = 0;
  for (const exit of exits) {
    const subId = exit.subscription_id;
    if (!subId) continue;
    const base = EXIT_REASON_LABELS[exit.reason_code] || exit.reason_code || "";
    const label = exit.reason_text && exit.reason_text.trim() ? `${base}: ${exit.reason_text.trim()}` : base;
    if (!label) continue;
    // Only set if no manual reason exists yet
    if (!all[subId] || !all[subId].reason) {
      all[subId] = all[subId] || {};
      all[subId].reason = label;
      all[subId].source = "lovable";
      added++;
    }
  }
  if (added > 0) {
    setReasons(all);
    console.log(`Merged ${added} exit reasons from Lovable`);
  }
  return added;
}

async function saveReasonRemote(subId) {
  const ann = loadReasons()[subId] || {};
  setSyncStatus("⟳ Saving...", "busy");
  try {
    const r = await fetch(REASONS_URL, {
      method: "POST",
      headers: reasonHeaders(),
      // Sent one subscription at a time, so two people editing different rows
      // can no longer overwrite each other the way a whole-file PUT did.
      body: JSON.stringify({
        subscription_id: subId,
        reason: ann.reason ?? null,
        source: ann.source ?? null,
      }),
    });
    setSyncStatus(r.ok ? "✓ Synced" : "✗ Sync failed", r.ok ? "ok" : "err");
  } catch (e) {
    setSyncStatus("✗ Sync failed", "err");
  }
}

let pendingSaves = new Set();

function scheduleGithubSave(subId) {
  if (subId) pendingSaves.add(subId);
  setSyncStatus("⟳ Pending...", "busy");
  if (saveDebounce) clearTimeout(saveDebounce);
  saveDebounce = setTimeout(async () => {
    const ids = [...pendingSaves];
    pendingSaves.clear();
    for (const id of ids) await saveReasonRemote(id);
  }, 1500);
}

// ----- Force rebuild (workflow_dispatch) -----
async function triggerRebuild() {
  const btn = document.getElementById("refresh-btn");
  const pat = localStorage.getItem(PAT_KEY) || DEFAULT_PAT;
  btn.disabled = true;
  btn.textContent = "⟳ Triggering...";
  try {
    const r = await fetch(
      `https://api.github.com/repos/${REPO}/actions/workflows/build.yml/dispatches`,
      {
        method: "POST",
        headers: {Authorization: `token ${pat}`, "Content-Type": "application/json"},
        body: JSON.stringify({ref: "main"}),
      }
    );
    if (r.status === 204) {
      btn.textContent = "⟳ Building...";
      pollRebuildStatus(btn);
    } else if (r.status === 401) {
      btn.disabled = false;
      btn.textContent = "↻ Refresh now";
      alert("GitHub rejected the token (401): it has expired or been revoked. Issue a new one and paste it via the Sync button. The dashboard still rebuilds itself every 2 hours regardless.");
    } else if (r.status === 403) {
      btn.disabled = false;
      btn.textContent = "↻ Refresh now";
      alert("PAT lacks 'Actions: Read and write' permission. Edit your token on GitHub and re-paste via Sync button.");
    } else {
      btn.disabled = false;
      btn.textContent = "↻ Refresh now";
      alert("Failed to trigger rebuild: HTTP " + r.status);
    }
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "↻ Refresh now";
    alert("Network error: " + e.message);
  }
}

async function pollRebuildStatus(btn) {
  const pat = localStorage.getItem(PAT_KEY) || DEFAULT_PAT;
  const startedAt = Date.now();
  for (let i = 0; i < 60; i++) {  // up to ~5 min
    await new Promise(r => setTimeout(r, 5000));
    try {
      const r = await fetch(
        `https://api.github.com/repos/${REPO}/actions/runs?per_page=3`,
        {headers: {Authorization: `token ${pat}`}}
      );
      const data = await r.json();
      // Find the most recent run that started after we triggered
      const recent = (data.workflow_runs || [])
        .filter(w => new Date(w.created_at).getTime() >= startedAt - 30000)
        .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0];
      if (recent && recent.status === "completed") {
        if (recent.conclusion === "success") {
          btn.textContent = "✓ Done";
          if (confirm("Rebuild complete. Reload page now to see fresh data?")) {
            window.location.href = location.pathname + "?t=" + Date.now();
          } else {
            btn.disabled = false;
            btn.textContent = "↻ Refresh now";
          }
        } else {
          btn.disabled = false;
          btn.textContent = "✗ Failed";
          setTimeout(() => { btn.textContent = "↻ Refresh now"; }, 3000);
        }
        return;
      }
      const elapsed = Math.round((Date.now() - startedAt) / 1000);
      btn.textContent = `⟳ Building... ${elapsed}s`;
    } catch (e) {
      // ignore polling errors
    }
  }
  btn.disabled = false;
  btn.textContent = "↻ Refresh now";
  alert("Build is taking longer than expected. Check Actions tab on GitHub.");
}

async function initReasonSync() {
  // 0. Pull structured exit reasons from Lovable (auto-populated baseline)
  const exits = await fetchSubscriptionExits();
  if (exits.length > 0) {
    mergeExitReasons(exits);
  }
  // 1. Pull from GitHub on load and merge with localStorage (GitHub wins on conflict)
  const remote = await fetchReasonsRemote();
  if (remote) {
    const local = loadReasons();
    // Merge: for each sub, prefer remote fields but keep any local-only fields
    const merged = {...local};
    for (const [k, v] of Object.entries(remote)) {
      const remoteAnn = (typeof v === "string") ? {reason: v} : (v || {});
      merged[k] = {...(merged[k] || {}), ...remoteAnn};
    }
    setReasons(merged);
  }
  // 2. Re-apply all reasons to DATA.subs and re-render
  annotateReasons();
  refreshReasonOptions();
  if (typeof renderSubs === "function") renderSubs();
  if (typeof recomputeFunnels === "function") recomputeFunnels();
  // 3. Mark sync status. Saving no longer depends on a token anyone has to
  // keep alive, so the only question is whether the store answered.
  setSyncStatus(remote ? "✓ Synced" : "✗ Offline", remote ? "ok" : "err");
}

function populateLangFilter() {
  const langs = [...new Set(DATA.subs.map(s => s.lang).filter(Boolean))].sort();
  const sel = document.getElementById("filter-lang");
  sel.innerHTML = '<option value="">all</option>' + langs.map(l => `<option>${l}</option>`).join("");
}

function filterSubs() {
  const q = subsState.search.toLowerCase();
  return DATA.subs.filter(s => {
    if (subsState.market && s.market !== subsState.market) return false;
    if (subsState.status !== "all" && s.status !== subsState.status) return false;
    if (subsState.lang && s.lang !== subsState.lang) return false;
    if (subsState.cycle && String(s.period_days) !== subsState.cycle) return false;
    if (subsState.phase && s.phase !== subsState.phase) return false;
    if (subsState.cohort && subCohortKey(s) !== subsState.cohort) return false;
    if (subsState.week && s.week !== subsState.week) return false;
    if (subsState.ordersOp && subsState.ordersVal != null) {
      const orders = s._effective_step ?? s.actual_step;
      const v = subsState.ordersVal;
      if (subsState.ordersOp === ">=" && !(orders >= v)) return false;
      if (subsState.ordersOp === ">" && !(orders > v)) return false;
      if (subsState.ordersOp === "=" && !(orders === v)) return false;
      if (subsState.ordersOp === "<" && !(orders < v)) return false;
      if (subsState.ordersOp === "<=" && !(orders <= v)) return false;
    }
    if (q) {
      const hay = `${s.email||""} ${s.name||""} ${s.id} ${s.customer_id}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderSubs() {
  const rows = filterSubs();
  rows.sort((a, b) => {
    const av = a[subsState.sortKey], bv = b[subsState.sortKey];
    if (av == null) return 1; if (bv == null) return -1;
    return (av < bv ? -1 : av > bv ? 1 : 0) * subsState.sortDir;
  });
  const ltvSum = rows.reduce((sum, s) => sum + (s.ltv_eur || 0), 0);
  const mrrSum = rows.filter(s => s.status === "active").reduce((sum, s) => sum + (s.mrr_eur || 0), 0);
  document.getElementById("filter-count").innerHTML = `${rows.length} / ${DATA.subs.length} · LTV ${fmt.eur(ltvSum)} · MRR ${fmt.eur2(mrrSum)}`;
  // Cohort filter badge
  const badge = document.getElementById("cohort-badge");
  const filterLabel = subsState.week || subsState.cohort;
  if (filterLabel) {
    badge.style.display = "inline-block";
    badge.innerHTML = `cohort ${filterLabel} <span style="cursor:pointer; margin-left:6px; opacity:0.6;" id="cohort-badge-clear">✕</span>`;
    document.getElementById("cohort-badge-clear").onclick = (e) => {
      e.stopPropagation();
      subsState.cohort = "";
      subsState.week = "";
      renderSubs();
    };
  } else {
    badge.style.display = "none";
  }
  document.querySelectorAll("#subs-table th").forEach(th => {
    th.classList.remove("sorted", "asc");
    if (th.dataset.key === subsState.sortKey) {
      th.classList.add("sorted");
      if (subsState.sortDir > 0) th.classList.add("asc");
    }
  });
  const tbody = document.querySelector("#subs-table tbody");
  tbody.innerHTML = rows.map(s => {
    const cycle = s.period_days ? `${s.period_days}d` : "—";
    const itemsHtml = s.items.map(it =>
      `<span class="item"><span class="qty">${it.qty}×</span> ${it.product_name}</span>`
    ).join("");
    const phasePill = s.phase === "trial" ? `<span class="pill trial" title="in 9-day trial, no renewal paid yet">trial</span>` : "";
    const effStep = s._effective_step ?? s.actual_step;
    const ordersBadge = s.refund_after_test
      ? `<span style="text-decoration: line-through; color:#a04540;">${s.actual_step}</span> <b style="color:#5d6f3d;">${effStep}</b>`
      : (effStep >= 2
        ? `<b style="color:#5d6f3d;">${effStep}</b>`
        : `<span class="muted">${effStep}</span>`);
    const reasonVal = (s.cancel_reason || "").replace(/"/g, '&quot;');
    const rowStyle = s.refund_after_test ? 'style="background:#fcf2f0;"' : "";
    return `
      <tr class="row" data-id="${s.id}" ${rowStyle}>
        <td><span class="pill ${s.status}">${s.status}</span> ${phasePill}</td>
        <td>
          <div>${s.name || "<span class='muted'>—</span>"}</div>
          <div class="muted" style="font-size:11px;">${s.email ? `<a class="email" href="mailto:${s.email}">${s.email}</a>` : ""}</div>
        </td>
        <td>${s.lang || "<span class='muted'>—</span>"}</td>
        <td class="num">${ordersBadge}</td>
        <td class="num">${s.n_jars}</td>
        <td class="num">${cycle}</td>
        <td class="num">${fmt.eur2(s.mrr_eur)}</td>
        <td class="num">${fmt.eur2(s.ltv_eur)}</td>
        <td>${fmt.date(s.created)} <span class="muted" style="font-size:11px;">(${fmt.daysAgo(s.created)})</span></td>
        <td>${fmt.date(s.current_period_end)}</td>
        <td>${
          s.status === "paused" && s.paused_at
            ? `<span style="color:#b58a30;">${fmt.date(s.paused_at)}${s.paused_at_exact ? "" : "~"}</span> <span class="muted" style="font-size:11px;">(paused ${fmt.daysAgo(s.paused_at)}${s.paused_at_exact ? "" : ", approx."})</span>`
            : s.canceled_at
              ? `<span style="color:#a04540;">${fmt.date(s.canceled_at)}</span> <span class="muted" style="font-size:11px;">(${fmt.daysAgo(s.canceled_at)})</span>`
              : "<span class='muted'>—</span>"
        }</td>
        <td onclick="event.stopPropagation()">
          <input type="text" list="reason-options" data-sub="${s.id}" value="${reasonVal}"
            placeholder="add reason..."
            class="reason-input"
            style="width:160px; padding:4px 8px; border:1px solid #d6d2c5; border-radius:4px; font:inherit; font-size:12px; background:white;">
        </td>
      </tr>
      <tr class="detail-row" style="display:none;"><td colspan="12" class="detail">
        <div><b>${s.id}</b> · cust ${s.customer_id} · raw_status: <code>${s.raw_status}</code>
          ${s.cancel_at_period_end ? "· cancel_at_period_end" : ""}
          ${s.pause_collection ? `· paused (${s.pause_collection.behavior || ""})` : ""}
        </div>
        <div class="items" style="margin-top:8px;">${itemsHtml}</div>
      </td></tr>`;
  }).join("");

  // expand/collapse on row click
  document.querySelectorAll("#subs-table tr.row").forEach(r => {
    r.onclick = (e) => {
      // ignore clicks inside inputs / links
      if (e.target.tagName === "INPUT" || e.target.tagName === "A") return;
      const next = r.nextElementSibling;
      if (next && next.classList.contains("detail-row")) {
        next.style.display = next.style.display === "none" ? "table-row" : "none";
      }
    };
  });
  // Bind cancel-reason inputs (any change recomputes funnels in case it's a refund reason)
  document.querySelectorAll(".reason-input").forEach(inp => {
    inp.onchange = (e) => {
      const subId = e.target.dataset.sub;
      saveReason(subId, e.target.value);
      annotateReasons();
      recomputeFunnels();
      renderSubs();
    };
  });
}

// Recompute total funnel + cohort steps using effective values (overrides applied)
function recomputeFunnels() {
  function bucketsFor(subsList) {
    const steps = [];
    for (let S = 1; S <= 5; S++) {
      let due = 0, reached = 0, lost = 0, pending = 0;
      for (const s of subsList) {
        const aStep = s._effective_step ?? s.actual_step;
        const status = s._effective_status ?? s.status;
        if (aStep >= S) reached++;
        else if (S === 1 || aStep >= S - 1) {
          if (status === "canceled" || status === "canceling" || status === "paused") lost++;
          else pending++;
        }
        if ((s.expected_step ?? 0) >= S) due++;
      }
      const decided = reached + lost;
      const conv = decided > 0 ? Math.round(reached / decided * 1000) / 10 : null;
      steps.push({step: S, due, reached, lost, pending, conversion: conv});
    }
    return steps;
  }
  // Recompute funnels for all market views
  function recomputeForSubset(subs, cohorts) {
    const byCohort = {};
    for (const s of subs) {
      const cohort = new Date(s.created * 1000).toISOString().slice(0, 7);
      (byCohort[cohort] = byCohort[cohort] || []).push(s);
    }
    const byWeek = {};
    for (const s of subs) {
      if (s.week) (byWeek[s.week] = byWeek[s.week] || []).push(s);
    }
    for (const c of cohorts) {
      if (byCohort[c.cohort]) c.steps = bucketsFor(byCohort[c.cohort]);
      if (c.weeks) {
        for (const w of c.weeks) {
          if (byWeek[w.cohort]) w.steps = bucketsFor(byWeek[w.cohort]);
        }
      }
    }
    return bucketsFor(subs);
  }
  // Total (All)
  DATA.total_funnel_steps = recomputeForSubset(DATA.subs, DATA.cohorts);
  DATA.funnel_by_market["All"] = DATA.total_funnel_steps;
  // Per market
  for (const mkt of (DATA.markets || [])) {
    if (mkt === "All") continue;
    const mktSubs = DATA.subs.filter(s => s.market === mkt);
    DATA.funnel_by_market[mkt] = recomputeForSubset(mktSubs, DATA.cohorts_by_market[mkt] || []);
  }
  // Re-render dependent views
  renderCohorts();
  renderKPI();
}

function bindSyncSetup() {
  document.getElementById("sync-setup").onclick = () => {
    const cur = localStorage.getItem(PAT_KEY) || DEFAULT_PAT || "";
    const masked = cur ? cur.slice(0, 8) + "\u2026" + cur.slice(-4) : "(not set)";
    // The token is only the force-refresh button now. Cancel reasons save
    // themselves to Supabase and need nothing from GitHub.
    const msg = `GitHub token (force-refresh button only)\n\n` +
      `Current: ${masked}\n\n` +
      `Cancel reasons no longer use this \u2014 they save straight to our own\n` +
      `database and are visible from any device.\n\n` +
      `The dashboard also rebuilds itself every 2 hours, so this button only\n` +
      `saves you the wait.\n\n` +
      `To set it: github.com \u2192 Settings \u2192 Developer settings \u2192\n` +
      `Personal access tokens \u2192 Fine-grained, scope to "${REPO}",\n` +
      `permission Actions \u2192 Read and write.\n\n` +
      `Leave empty to clear.`;
    const newPat = prompt(msg, "");
    if (newPat === null) return;
    if (newPat.trim() === "") {
      localStorage.removeItem(PAT_KEY);
      return;
    }
    localStorage.setItem(PAT_KEY, newPat.trim());
  };
}

function bindMarketFilter() {
  document.querySelectorAll(".market-pill").forEach(p => {
    p.onclick = () => {
      document.querySelectorAll(".market-pill").forEach(x => x.classList.remove("on"));
      p.classList.add("on");
      marketFilter = p.dataset.market;
      // Sync subs market dropdown
      const sel = document.getElementById("filter-market");
      sel.value = marketFilter === "All" ? "" : marketFilter;
      subsState.market = marketFilter === "All" ? "" : marketFilter;
      renderKPI();
      renderStatusPie();
      renderCohorts();
      renderPayback();
      renderSubs();
    };
  });
  // Subs market dropdown syncs with global filter
  document.getElementById("filter-market").onchange = e => {
    subsState.market = e.target.value;
    renderSubs();
  };
}

function bindSubsFilters() {
  document.querySelectorAll(".filter-pill[data-status]").forEach(p => {
    p.onclick = () => {
      document.querySelectorAll(".filter-pill[data-status]").forEach(x => x.classList.remove("on"));
      p.classList.add("on");
      subsState.status = p.dataset.status;
      renderSubs();
    };
  });
  document.getElementById("filter-lang").onchange = e => { subsState.lang = e.target.value; renderSubs(); };
  document.getElementById("filter-cycle").onchange = e => { subsState.cycle = e.target.value; renderSubs(); };
  document.getElementById("filter-phase").onchange = e => { subsState.phase = e.target.value; renderSubs(); };
  document.getElementById("filter-orders-op").onchange = e => { subsState.ordersOp = e.target.value; renderSubs(); };
  document.getElementById("filter-orders-val").oninput = e => {
    const v = e.target.value;
    subsState.ordersVal = v === "" ? null : parseInt(v);
    renderSubs();
  };
  document.getElementById("search").oninput = e => { subsState.search = e.target.value; renderSubs(); };
  document.querySelectorAll("#subs-table th").forEach(th => {
    th.onclick = () => {
      const k = th.dataset.key;
      if (subsState.sortKey === k) subsState.sortDir *= -1;
      else { subsState.sortKey = k; subsState.sortDir = -1; }
      renderSubs();
    };
  });
}

// ============ Forecast (client-side, free date range) ============
function computeForecast(fromTs, toTs) {
  // For each active sub, walk forward through billing cycles within [from, to]
  const byProduct = {};
  let totalJars = 0;
  const subSet = new Set();
  for (const s of DATA.subs) {
    if (s.status !== "active") continue;
    if (!s.current_period_end || !s.period_days) continue;
    let nextCharge = s.current_period_end;
    const periodSecs = s.period_days * 86400;
    for (let i = 0; i < 100 && nextCharge <= toTs; i++) {
      if (nextCharge >= fromTs) {
        for (const it of s.items) {
          if (!byProduct[it.product_name]) byProduct[it.product_name] = {jars: 0, subs: new Set()};
          byProduct[it.product_name].jars += it.qty;
          byProduct[it.product_name].subs.add(s.id);
        }
        totalJars += s.n_jars;
        subSet.add(s.id);
      }
      nextCharge += periodSecs;
    }
  }
  const products = Object.entries(byProduct)
    .map(([p, v]) => ({product: p, jars: v.jars, subs: v.subs.size}))
    .sort((a, b) => b.jars - a.jars);
  return {products, total_jars: totalJars, total_subs: subSet.size};
}

function fcDates() {
  const fromEl = document.getElementById("fc-from");
  const toEl = document.getElementById("fc-to");
  const fromDate = new Date(fromEl.value);
  const toDate = new Date(toEl.value);
  toDate.setHours(23, 59, 59);
  return {
    from: fromDate.getTime() / 1000,
    to: toDate.getTime() / 1000,
    days: Math.max(1, Math.ceil((toDate - fromDate) / 86400000)),
  };
}

function renderForecast() {
  const {from, to, days} = fcDates();
  if (!from || !to || from > to) return;
  const f = computeForecast(from, to);
  document.getElementById("forecast-jars").textContent = fmt.num(f.total_jars);
  document.getElementById("forecast-subs").textContent = fmt.num(f.total_subs);
  document.getElementById("forecast-days").textContent = days;
  document.getElementById("forecast-table").innerHTML = f.products.length === 0
    ? `<tr><td colspan="4" class="muted" style="text-align:center; padding:24px;">No deliveries scheduled in this window</td></tr>`
    : f.products.map(p =>
        `<tr>
           <td>${p.product}</td>
           <td class="num">${fmt.num(p.jars)}</td>
           <td class="num">${fmt.num(p.subs)}</td>
           <td class="num muted">${(p.jars / Math.max(p.subs, 1)).toFixed(1)}</td>
         </tr>`
      ).join("");
}

function setForecastDates(fromDate, toDate) {
  document.getElementById("fc-from").value = fromDate.toISOString().slice(0, 10);
  document.getElementById("fc-to").value = toDate.toISOString().slice(0, 10);
  renderForecast();
}

function bindForecast() {
  // Initialize: today → today+30
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const plus30 = new Date(today);
  plus30.setDate(plus30.getDate() + 30);
  setForecastDates(today, plus30);

  document.getElementById("fc-from").onchange = () => {
    document.querySelectorAll("[data-preset]").forEach(x => x.classList.remove("on"));
    renderForecast();
  };
  document.getElementById("fc-to").onchange = () => {
    document.querySelectorAll("[data-preset]").forEach(x => x.classList.remove("on"));
    renderForecast();
  };

  document.querySelectorAll("[data-preset]").forEach(t => {
    t.onclick = () => {
      document.querySelectorAll("[data-preset]").forEach(x => x.classList.remove("on"));
      t.classList.add("on");
      const today = new Date(); today.setHours(0,0,0,0);
      const preset = t.dataset.preset;
      let from = today, to = today;
      if (preset === "month") {
        from = new Date(today.getFullYear(), today.getMonth(), 1);
        to = new Date(today.getFullYear(), today.getMonth() + 1, 0);
      } else if (preset === "next-month") {
        from = new Date(today.getFullYear(), today.getMonth() + 1, 1);
        to = new Date(today.getFullYear(), today.getMonth() + 2, 0);
      } else {
        const days = +preset;
        to = new Date(today); to.setDate(to.getDate() + days);
      }
      setForecastDates(from, to);
    };
  });
}

// ============ Cohorts ============
function heatColor(pct) {
  // 0% = pale, 100% = green
  const t = Math.min(pct / 100, 1);
  const r = Math.round(247 + (93 - 247) * t);
  const g = Math.round(244 + (111 - 244) * t);
  const b = Math.round(235 + (61 - 235) * t);
  const fg = t > 0.4 ? "white" : "#1a1a1a";
  return `background:rgb(${r},${g},${b}); color:${fg};`;
}
const STEP_LABELS = {
  1: "1st (test box)",
  2: "2nd (1st renewal)",
  3: "3rd (2nd renewal)",
  4: "4th (3rd renewal)",
  5: "5+ (4+ renewals)",
};

// Compute conversion among DECIDED subs (reached + lost). Pending = uncertain.
// reached + lost + pending = cohort size (always).
function decidedConv(st) {
  const decided = st.reached + st.lost;
  return decided > 0 ? (st.reached / decided * 100) : null;
}

function getMarketData() {
  const m = marketFilter || "All";
  return {
    cohorts: DATA.cohorts_by_market[m] || DATA.cohorts,
    funnel: DATA.funnel_by_market[m] || DATA.total_funnel_steps,
    kpi: DATA.kpi_by_market[m] || DATA.kpi,
  };
}

function renderCohorts() {
  const md = getMarketData();
  const steps = md.funnel;
  document.getElementById("total-funnel").innerHTML = steps.map(s => {
    const conv = decidedConv(s);
    const decided = s.reached + s.lost;
    const convDisplay = conv == null ? "—" : conv.toFixed(0) + "%";
    const convColor = conv == null ? "#8b8775" : (conv >= 50 ? "#5d8a3d" : conv >= 25 ? "#b58a30" : "#a04540");
    return `
      <div class="card" style="flex:1; padding:14px; margin:0; min-width:0;">
        <div class="muted" style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px;">${STEP_LABELS[s.step]}</div>
        <div style="display:flex; align-items:baseline; gap:8px; margin-top:6px;">
          <div style="font-size:26px; font-weight:600; color:${convColor}; font-variant-numeric:tabular-nums;">${convDisplay}</div>
          <div class="muted" style="font-size:12px;">${s.reached} / ${decided}</div>
        </div>
        <div style="margin-top:10px; display:flex; flex-direction:column; gap:3px; font-size:11px;">
          <div>✓ Reached: <b>${s.reached}</b></div>
          <div style="color:#a04540;">✗ Lost: <b>${s.lost}</b></div>
          <div style="color:#4a6585;">⏳ Pipeline: <b>${s.pending}</b></div>
        </div>
      </div>`;
  }).join("");

  function cohortCells(c, isWeek) {
    const lostCount = c.size - c.active_count;
    const funnelCells = [2, 3, 4, 5].map(S => {
      const st = c.steps.find(x => x.step === S);
      if (!st) return `<td class="num"><span class="muted">—</span></td>`;
      const decided = st.reached + st.lost;
      const conv = decidedConv(st);
      const pendingTxt = st.pending ? ` <span style="color:#4a6585; font-size:11px;" title="still in pipeline (could still go either way)">+${st.pending}</span>` : "";
      if (decided === 0) {
        return `<td class="num"><span class="muted">—</span>${pendingTxt}</td>`;
      }
      return `<td class="num">
        <span class="hb" style="${heatColor(conv)}">${st.reached}/${decided} · ${conv.toFixed(0)}%</span>${pendingTxt}
      </td>`;
    }).join("");
    const ltvCacColor = c.ltv_cac >= 3 ? "#5d8a3d" : c.ltv_cac >= 1 ? "#b58a30" : c.ltv_cac > 0 ? "#a04540" : "#8b8775";
    return `
       <td class="num">${c.size}</td>
       <td class="num" style="color:#5d8a3d;">${c.active_count}</td>
       <td class="num" style="color:#a04540;">${lostCount || "—"}</td>
       ${funnelCells}
       <td class="num">${isWeek ? '<span class="muted">—</span>' : fmt.eur(c.revenue_eur)}</td>
       <td class="num">${c.avg_mrr_eur ? fmt.eur2(c.avg_mrr_eur) : '<span class="muted">—</span>'}</td>
       <td class="num">${c.ad_spend_eur ? fmt.eur(c.ad_spend_eur) : '<span class="muted">—</span>'}</td>
       <td class="num">${c.cac_eur ? fmt.eur2(c.cac_eur) : '<span class="muted">—</span>'}</td>
       <td class="num">${c.cohort_ltv_eur ? fmt.eur(c.cohort_ltv_eur) : '<span class="muted">—</span>'}</td>
       <td class="num" style="color:${ltvCacColor}; font-weight:600;">${c.ltv_cac ? c.ltv_cac.toFixed(2) + 'x' : '<span class="muted" style="font-weight:normal;">—</span>'}</td>`;
  }

  document.getElementById("cohort-table").innerHTML = md.cohorts.map(c => {
    const hasWeeks = c.weeks && c.weeks.length > 0;
    const toggle = hasWeeks ? `<span class="week-toggle" style="cursor:pointer; font-size:11px; color:#8b8775; margin-left:4px;">▸</span>` : "";
    const monthRow = `<tr class="cohort-row" data-cohort="${c.cohort}" style="cursor:pointer;">
       <td><span class="cohort-label" data-cohort="${c.cohort}" title="Click to filter Subscriptions by this month"><b>${c.cohort}</b></span>${toggle}</td>
       ${cohortCells(c, false)}
     </tr>`;
    if (!hasWeeks) return monthRow;
    const weekRows = c.weeks.map(w =>
      `<tr class="week-row week-of-${c.cohort}" data-week="${w.cohort}" style="display:none; background:#faf9f5; cursor:pointer;" title="Click to filter Subscriptions by this week">
         <td style="padding-left:24px; color:#8b8775; font-size:12px;">${w.label}</td>
         ${cohortCells(w, true)}
       </tr>`
    ).join("");
    return monthRow + weekRows;
  }).join("");

  // Click month label → filter Subscriptions by that month
  document.querySelectorAll(".cohort-label").forEach(label => {
    label.onclick = (e) => {
      e.stopPropagation();
      const cohort = label.dataset.cohort;
      subsState.cohort = cohort;
      subsState.week = "";
      subsState.status = "all";
      document.querySelectorAll(".filter-pill[data-status]").forEach(p => {
        p.classList.toggle("on", p.dataset.status === "all");
      });
      document.querySelectorAll(".tab").forEach(x => x.classList.remove("active"));
      document.querySelectorAll(".panel").forEach(x => x.classList.remove("active"));
      const subTab = document.querySelector('.tab[data-panel="subs"]');
      if (subTab) subTab.classList.add("active");
      document.getElementById("panel-subs").classList.add("active");
      renderSubs();
      window.scrollTo({top: document.getElementById("panel-subs").offsetTop - 20, behavior: "smooth"});
    };
  });

  // Click anywhere else on month row → toggle weekly rows
  document.querySelectorAll(".cohort-row").forEach(row => {
    row.onclick = (e) => {
      if (e.target.closest(".cohort-label")) return; // handled above
      const cohort = row.dataset.cohort;
      const weekRows = document.querySelectorAll(`.week-of-${cohort}`);
      if (weekRows.length === 0) return;
      const isVisible = weekRows[0].style.display !== "none";
      weekRows.forEach(r => r.style.display = isVisible ? "none" : "");
      const tog = row.querySelector(".week-toggle");
      if (tog) tog.textContent = isVisible ? "▸" : "▾";
    };
  });

  // Click week row → filter Subscriptions tab by that week
  document.querySelectorAll(".week-row").forEach(row => {
    row.onclick = (e) => {
      e.stopPropagation();
      const week = row.dataset.week;
      subsState.week = week;
      subsState.cohort = "";
      subsState.status = "all";
      document.querySelectorAll(".filter-pill[data-status]").forEach(p => {
        p.classList.toggle("on", p.dataset.status === "all");
      });
      document.querySelectorAll(".tab").forEach(x => x.classList.remove("active"));
      document.querySelectorAll(".panel").forEach(x => x.classList.remove("active"));
      const subTab = document.querySelector('.tab[data-panel="subs"]');
      if (subTab) subTab.classList.add("active");
      document.getElementById("panel-subs").classList.add("active");
      renderSubs();
      window.scrollTo({top: document.getElementById("panel-subs").offsetTop - 20, behavior: "smooth"});
    };
  });
}

// ============ Payback ============
function renderPayback() {
  const cac = +document.getElementById("cac-input").value || 0;
  // Filter LTV data by market
  let data = DATA.ltv;
  if (marketFilter && marketFilter !== "All") {
    const marketCustIds = new Set(DATA.subs.filter(s => s.market === marketFilter).map(s => s.customer_id));
    data = data.filter(c => marketCustIds.has(c.customer_id));
  }
  let recovered = 0, totalLtv = 0;
  const daysToPayback = [];
  const buckets = {30: 0, 60: 0, 90: 0, 180: 0, 365: 0};
  const bucketTotal = data.length || 1;

  for (const c of data) {
    totalLtv += c.total_eur;
    let dRecovered = null;
    for (const t of c.timeline) {
      if (t.cum >= cac) { dRecovered = t.days; break; }
    }
    if (dRecovered != null) {
      recovered++;
      daysToPayback.push(dRecovered);
      for (const k of Object.keys(buckets)) {
        if (dRecovered <= +k) buckets[k]++;
      }
    }
  }
  daysToPayback.sort((a, b) => a - b);
  const median = daysToPayback.length ? daysToPayback[Math.floor(daysToPayback.length / 2)] : null;
  const avgLtv = data.length ? totalLtv / data.length : 0;

  document.getElementById("pb-recovered").textContent = fmt.num(recovered);
  document.getElementById("pb-recovered-pct").textContent =
    `${(recovered / bucketTotal * 100).toFixed(1)}% з ${bucketTotal} клієнтів`;
  document.getElementById("pb-median").textContent = median != null ? Math.round(median) + "d" : "—";
  document.getElementById("pb-ltv").textContent = fmt.eur2(avgLtv);
  document.getElementById("pb-ltv-cac").textContent = `LTV/CAC = ${(avgLtv / Math.max(cac, 1)).toFixed(2)}`;

  document.getElementById("pb-buckets").innerHTML = Object.entries(buckets).map(([k, v]) =>
    `<tr><td>≤ ${k} днів</td><td class="num">${v}</td><td class="num">${(v/bucketTotal*100).toFixed(1)}%</td></tr>`
  ).join("");
}
function bindPayback() {
  document.getElementById("cac-input").oninput = renderPayback;
}

// ============ Tabs ============
function bindTabs() {
  document.querySelectorAll(".tab").forEach(t => {
    t.onclick = () => {
      document.querySelectorAll(".tab").forEach(x => x.classList.remove("active"));
      document.querySelectorAll(".panel").forEach(x => x.classList.remove("active"));
      t.classList.add("active");
      document.getElementById("panel-" + t.dataset.panel).classList.add("active");
    };
  });
}

// ============ Forecast tab ============
function fc2RecentDailyAcq() {
  // average new subs per day over last 7 days
  const now = Date.now() / 1000;
  const sevenAgo = now - 7 * 86400;
  const recent = DATA.subs.filter(s => s.created >= sevenAgo).length;
  return recent / 7;
}

function fc2AverageMrrJars() {
  const active = DATA.subs.filter(s => s.status === "active");
  if (!active.length) return {mrr: 125, jars: 23};
  const mrr = active.reduce((a, b) => a + b.mrr_eur, 0) / active.length;
  const jars = active.reduce((a, b) => a + b.n_jars, 0) / active.length;
  return {mrr, jars};
}

function fc2BuildCohorts(p) {
  const today = new Date(); today.setHours(0,0,0,0);
  const todayTs = today.getTime() / 1000;
  const cohorts = [];
  // Existing alive subs
  for (const s of DATA.subs) {
    if (s.status === "canceled") continue;
    const ageNow = (todayTs - s.created) / 86400;
    cohorts.push({
      startTs: s.created,
      count: 1,
      ageNow,
      isExisting: true,
      mrr: s.mrr_eur,
      jars: s.n_jars,
      status: s.status,
      phase: s.phase,
    });
  }
  // New cohorts (one per future day) up to end of horizon
  const horizonEnd = new Date(today.getFullYear(), today.getMonth() + p.months + 1, 0); // last day of last forecast month
  horizonEnd.setHours(23, 59, 59);
  const lastDay = Math.ceil((horizonEnd - today) / 86400000);
  const avg = fc2AverageMrrJars();
  for (let d = 1; d <= lastDay; d++) {
    const startDt = new Date(today); startDt.setDate(startDt.getDate() + d);
    cohorts.push({
      startTs: startDt.getTime() / 1000,
      count: p.acq,
      ageNow: -d,
      isExisting: false,
      mrr: avg.mrr,
      jars: avg.jars,
      status: "active",
      phase: "trial",
    });
  }
  return cohorts;
}

function fc2Survival(age, p) {
  if (age < p.trialDays) return 1.0;
  const nRenewals = 1 + Math.floor((age - p.trialDays) / p.cycleDays);
  if (nRenewals === 1) return p.r1;
  return p.r1 * Math.pow(p.r2, nRenewals - 1);
}

function fc2SnapshotAt(cohorts, targetTs, p) {
  let active = 0, paying = 0, mrrSum = 0;
  for (const c of cohorts) {
    const daysSince = (targetTs - c.startTs) / 86400;
    if (daysSince < 0) continue;
    let s;
    if (c.isExisting) {
      const sNow = fc2Survival(c.ageNow, p);
      s = sNow > 0 ? fc2Survival(daysSince, p) / sNow : 0;
    } else {
      s = fc2Survival(daysSince, p);
    }
    if (c.status === "canceling" && daysSince - c.ageNow > p.cycleDays) s = 0;
    const isPaying = daysSince >= p.trialDays && c.phase !== "paused" && c.status !== "paused";
    active += c.count * s;
    if (isPaying) {
      paying += c.count * s;
      mrrSum += c.count * s * c.mrr;
    }
  }
  return {active, paying, mrr: mrrSum};
}

function fc2Period(cohorts, startTs, endTs, p) {
  let testBoxes = 0, renewalRev = 0, renewalJars = 0, newAcq = 0;
  for (const c of cohorts) {
    const maxAge = (endTs - c.startTs) / 86400;
    // Test box at age 0
    if (c.startTs >= startTs && c.startTs <= endTs) {
      testBoxes += c.count;
      if (!c.isExisting) newAcq += c.count;
    }
    // Renewals
    let age = p.trialDays;
    while (age <= maxAge + 1) {
      const shipTs = c.startTs + age * 86400;
      if (shipTs >= startTs && shipTs <= endTs) {
        let prob;
        if (c.isExisting) {
          const sNow = fc2Survival(c.ageNow, p);
          if (sNow <= 0 || age < c.ageNow - 0.5) { age += p.cycleDays; continue; }
          prob = fc2Survival(age, p) / sNow;
        } else {
          prob = fc2Survival(age, p);
        }
        const skipCanceling = c.status === "canceling" && age - c.ageNow > p.cycleDays;
        const skipPaused = (c.phase === "paused" || c.status === "paused") && age > p.trialDays;
        if (!skipCanceling && !skipPaused) {
          renewalRev += c.count * prob * c.mrr * p.cycleDays / 30;
          renewalJars += c.count * prob * c.jars;
        }
      }
      age += p.cycleDays;
    }
  }
  return {testBoxes, renewalRev, renewalJars, newAcq};
}

function renderFC2() {
  const p = {
    acq: parseFloat(document.getElementById("fc2-acq").value) || 0,
    r1: parseFloat(document.getElementById("fc2-r1").value) || 0,
    r2: parseFloat(document.getElementById("fc2-r2").value) || 0,
    cac: parseFloat(document.getElementById("fc2-cac").value) || 0,
    margin: parseFloat(document.getElementById("fc2-margin").value) || 0,
    tbPrice: parseFloat(document.getElementById("fc2-tbprice").value) || 0,
    tbJars: parseFloat(document.getElementById("fc2-tbjars").value) || 0,
    cycleDays: parseInt(document.getElementById("fc2-cycle").value) || 28,
    trialDays: parseInt(document.getElementById("fc2-trial").value) || 9,
    months: parseInt(document.getElementById("fc2-months").value) || 2,
  };
  const cohorts = fc2BuildCohorts(p);
  const today = new Date(); today.setHours(0,0,0,0);
  const rows = [];
  let cum = {revenue: 0, cashflow: 0, pnl: 0, jars: 0, newAcq: 0};
  for (let m = 0; m <= p.months; m++) {
    const monthStart = new Date(today.getFullYear(), today.getMonth() + m, 1);
    const monthEnd = new Date(today.getFullYear(), today.getMonth() + m + 1, 0);
    monthEnd.setHours(23, 59, 59);
    const startTs = monthStart.getTime() / 1000;
    const endTs = monthEnd.getTime() / 1000;
    const snap = fc2SnapshotAt(cohorts, endTs, p);
    const fin = fc2Period(cohorts, startTs, endTs, p);
    const tbRev = fin.testBoxes * p.tbPrice;
    const tbJarsTotal = fin.testBoxes * p.tbJars;
    const totalRev = tbRev + fin.renewalRev;
    const totalJars = tbJarsTotal + fin.renewalJars;
    const cacOut = fin.newAcq * p.cac;
    const cashflow = totalRev - cacOut;
    const pnl = fin.renewalRev * p.margin - cacOut;
    cum.revenue += totalRev;
    cum.cashflow += cashflow;
    cum.pnl += pnl;
    cum.jars += totalJars;
    cum.newAcq += fin.newAcq;
    rows.push({
      label: monthStart.toLocaleDateString("en-GB", {month:"short", year:"numeric"}),
      ...snap,
      newAcq: fin.newAcq,
      tbJars: tbJarsTotal,
      renewalJars: fin.renewalJars,
      totalJars,
      tbRev, renewalRev: fin.renewalRev, totalRev,
      cacSpend: cacOut,
      cashflow, pnl, pnlCum: cum.pnl,
    });
  }

  const tbody = document.querySelector("#fc2-table tbody");
  tbody.innerHTML = rows.map(r => `
    <tr>
      <td><b>${r.label}</b></td>
      <td class="num">${fmt.num(Math.round(r.active))}</td>
      <td class="num">${fmt.num(Math.round(r.paying))}</td>
      <td class="num">${fmt.eur(r.mrr)}</td>
      <td class="num">${fmt.num(Math.round(r.newAcq))}</td>
      <td class="num">${fmt.num(Math.round(r.tbJars))}</td>
      <td class="num">${fmt.num(Math.round(r.renewalJars))}</td>
      <td class="num"><b>${fmt.num(Math.round(r.totalJars))}</b></td>
      <td class="num">${fmt.eur(r.tbRev)}</td>
      <td class="num">${fmt.eur(r.renewalRev)}</td>
      <td class="num"><b>${fmt.eur(r.totalRev)}</b></td>
      <td class="num" style="color:#a04540; font-weight:600;">${fmt.eur(r.cacSpend)}</td>
      <td class="num" style="color:${r.cashflow>=0?'#4a7c4a':'#a04540'}; font-weight:600;">${r.cashflow>=0?'+':''}${fmt.eur(r.cashflow)}</td>
      <td class="num" style="color:${r.pnl>=0?'#4a7c4a':'#a04540'}; font-weight:600;">${r.pnl>=0?'+':''}${fmt.eur(r.pnl)}</td>
      <td class="num" style="color:${r.pnlCum>=0?'#4a7c4a':'#a04540'}; font-weight:600;">${r.pnlCum>=0?'+':''}${fmt.eur(r.pnlCum)}</td>
    </tr>
  `).join("");
  // Cumulative footer
  tbody.innerHTML += `
    <tr style="background:#f7f4eb; font-weight:600;">
      <td>Cumulative</td>
      <td class="num muted">—</td>
      <td class="num muted">—</td>
      <td class="num muted">—</td>
      <td class="num">${fmt.num(Math.round(cum.newAcq))}</td>
      <td class="num muted">—</td>
      <td class="num muted">—</td>
      <td class="num">${fmt.num(Math.round(cum.jars))}</td>
      <td class="num muted">—</td>
      <td class="num muted">—</td>
      <td class="num">${fmt.eur(cum.revenue)}</td>
      <td class="num" style="color:#a04540;">${fmt.eur(cum.newAcq * p.cac)}</td>
      <td class="num" style="color:${cum.cashflow>=0?'#4a7c4a':'#a04540'};">${cum.cashflow>=0?'+':''}${fmt.eur(cum.cashflow)}</td>
      <td class="num muted">—</td>
      <td class="num" style="color:${cum.pnl>=0?'#4a7c4a':'#a04540'};">${cum.pnl>=0?'+':''}${fmt.eur(cum.pnl)}</td>
    </tr>`;
}

function initFC2() {
  // Defaults from data + assumptions
  const acq = fc2RecentDailyAcq();
  const def = {
    acq: acq.toFixed(2),
    r1: 0.6, r2: 0.9, cac: 45, margin: 0.45,
    tbPrice: 14, tbJars: 3, cycleDays: 28, trialDays: 9, months: 2,
  };
  document.getElementById("fc2-acq").value = def.acq;
  document.getElementById("fc2-acq-hint").textContent = `recent 7d avg: ${acq.toFixed(2)}/day`;
  document.getElementById("fc2-r1").value = def.r1;
  document.getElementById("fc2-r2").value = def.r2;
  document.getElementById("fc2-cac").value = def.cac;
  document.getElementById("fc2-margin").value = def.margin;
  document.getElementById("fc2-tbprice").value = def.tbPrice;
  document.getElementById("fc2-tbjars").value = def.tbJars;
  document.getElementById("fc2-cycle").value = def.cycleDays;
  document.getElementById("fc2-trial").value = def.trialDays;
  document.getElementById("fc2-months").value = def.months;
  // Bind
  document.querySelectorAll("[id^=fc2-]").forEach(el => {
    if (el.tagName === "INPUT") el.oninput = renderFC2;
  });
  renderFC2();
}

// ============ Init ============
function initApp() {
  document.getElementById("app").classList.add("show");
  document.getElementById("lock-screen").classList.remove("show");
  renderKPI();
  renderStatusPie();
  renderSecondaryTables();
  populateLangFilter();
  annotateReasons();
  refreshReasonOptions();
  recomputeFunnels();  // apply any overrides from localStorage to cohort stats
  renderSubs();
  renderForecast();
  renderCohorts();
  renderPayback();
  bindTabs();
  bindMarketFilter();
  bindSubsFilters();
  bindSyncSetup();
  bindForecast();
  bindPayback();
  initFC2();
  // Pull latest reasons from GitHub (async, will re-render if changed)
  initReasonSync();
}

// ============ Password gate (AES-GCM via Web Crypto) ============
function b64ToBytes(b64) {
  return Uint8Array.from(atob(b64), c => c.charCodeAt(0));
}

async function decryptPayload(password, payload) {
  const enc = new TextEncoder();
  const baseKey = await crypto.subtle.importKey(
    "raw", enc.encode(password), {name: "PBKDF2"}, false, ["deriveKey"]
  );
  const key = await crypto.subtle.deriveKey(
    {name: "PBKDF2", salt: b64ToBytes(payload.salt), iterations: payload.iter, hash: "SHA-256"},
    baseKey,
    {name: "AES-GCM", length: 256},
    false, ["decrypt"]
  );
  const plaintextBuf = await crypto.subtle.decrypt(
    {name: "AES-GCM", iv: b64ToBytes(payload.iv)},
    key,
    b64ToBytes(payload.ct)
  );
  return JSON.parse(new TextDecoder().decode(plaintextBuf));
}

async function tryUnlock() {
  const input = document.getElementById("lock-input");
  const errEl = document.getElementById("lock-error");
  const btn = document.getElementById("lock-btn");
  errEl.textContent = "";
  btn.disabled = true;
  btn.textContent = "Unlocking...";
  try {
    DATA = await decryptPayload(input.value, ENCRYPTED);
    sessionStorage.setItem("zj_pwd", input.value);  // remember within tab session
    initApp();
  } catch (e) {
    errEl.textContent = "Wrong password";
    btn.disabled = false;
    btn.textContent = "Unlock";
    input.select();
  }
}

if (ENCRYPTED) {
  document.getElementById("lock-screen").classList.add("show");
  document.getElementById("lock-btn").onclick = tryUnlock;
  document.getElementById("lock-input").onkeydown = e => { if (e.key === "Enter") tryUnlock(); };
  // Auto-unlock if password was cached this session
  const cached = sessionStorage.getItem("zj_pwd");
  if (cached) {
    document.getElementById("lock-input").value = cached;
    tryUnlock();
  }
} else {
  initApp();
}
</script>
</body>
</html>
"""

ts = dt.datetime.utcnow().strftime("%Y-%m-%d_%H%M")
print("→ render HTML...", flush=True)
data_json = json.dumps(data, default=str)

# Optional AES-GCM encryption gate. If DASHBOARD_PASSWORD is set,
# the data is encrypted with PBKDF2(SHA-256, 250k iter) + AES-GCM,
# and decrypted in-browser via Web Crypto API on password entry.
PBKDF2_ITERATIONS = 250_000
password = os.environ.get("DASHBOARD_PASSWORD")
if password:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    salt = os.urandom(16)
    iv = os.urandom(12)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    key = kdf.derive(password.encode())
    ciphertext = AESGCM(key).encrypt(iv, data_json.encode(), None)
    encrypted_payload = {
        "salt": base64.b64encode(salt).decode(),
        "iv": base64.b64encode(iv).decode(),
        "ct": base64.b64encode(ciphertext).decode(),
        "iter": PBKDF2_ITERATIONS,
    }
    html_out = (HTML_TEMPLATE
        .replace("__DATA__", "null")
        .replace("__ENCRYPTED__", json.dumps(encrypted_payload)))
    print("   (encrypted with DASHBOARD_PASSWORD)")
else:
    html_out = (HTML_TEMPLATE
        .replace("__DATA__", data_json)
        .replace("__ENCRYPTED__", "null"))

# Inject GitHub PAT for refresh button (stored in env, not in source code)
github_pat = os.environ.get("GH_DASHBOARD_PAT") or os.environ.get("GITHUB_PAT", "")
html_out = html_out.replace("__GITHUB_PAT__", github_pat)

# Cancel reasons read and write through our own edge function. The key is
# scoped to that one function — unlike the GitHub token it replaces, which
# could write to the repository.
supabase_url = os.environ.get("SUPABASE_URL", "https://pdouptdmxfhmgztvdvlo.supabase.co").rstrip("/")
analytics_key = os.environ.get("ANALYTICS_KEY", "")
if not analytics_key:
    print("   ! ANALYTICS_KEY not set — cancel reasons will be read-only", flush=True)
html_out = html_out.replace("__SUPABASE_URL__", supabase_url)
html_out = html_out.replace("__ANALYTICS_KEY__", analytics_key)

# Always write index.html (entry point for GitHub Pages / web hosting)
index_file = OUT_DIR / "index.html"
index_file.write_text(html_out)
print(f"\n✓ Saved: {index_file}")

# Locally also keep a timestamped archive copy
if not os.environ.get("CI"):
    archive = OUT_DIR / f"subs_dashboard_{ts}.html"
    archive.write_text(html_out)
    legacy = OUT_DIR / "subs_dashboard.html"
    legacy.write_text(html_out)  # backwards compat
    print(f"✓ Archive: {archive}")
    print(f"\nOpen: open {index_file}")
