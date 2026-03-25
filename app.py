"""
Card Radar — Full Site
Install: pip install flask flask-login flask-sqlalchemy google-generativeai requests pillow stripe
Run: python app.py
Set env vars in Replit Secrets:
  GEMINI_API_KEY, STRIPE_SECRET_KEY, STRIPE_PRICE_ID, STRIPE_WEBHOOK_SECRET,
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SECRET_KEY, PAYPAL_PLAN_URL
"""

import os, json, base64, datetime, secrets, random, hashlib, struct
try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _EST = _ZoneInfo('America/New_York')
except Exception:
    import pytz as _pytz
    _EST = _pytz.timezone('America/New_York')
from grading_engine import build_grade_pair_prompt, build_grade_single_prompt
import re as _re
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
import stripe
from google import genai as genai_client
from google.genai import types as genai_types
from flask import Flask, render_template, request, jsonify, redirect, url_for, session
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from authlib.integrations.flask_client import OAuth

STRIPE_SECRET    = os.environ.get("STRIPE_SECRET_KEY", "YOUR_STRIPE_SECRET_HERE")
STRIPE_PRICE_ID  = os.environ.get("STRIPE_PRICE_ID", "YOUR_STRIPE_PRICE_ID")
STRIPE_WEBHOOK   = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
SECRET_KEY       = os.environ.get("SECRET_KEY", secrets.token_hex(32))
COMMISSION_RATE  = 0.02

stripe.api_key = STRIPE_SECRET

def _get_gemini_client(prefer="key2"):
    """
    prefer='key2' → tries GEMINI_API_KEY_2 first (used for AI Grading)
    prefer='key1' → tries GEMINI_API_KEY first (used for Listing Generator)
    Falls back to whichever key is available.
    """
    if prefer == "key2":
        key = (os.environ.get("GEMINI_API_KEY_2") or os.environ.get("GOOGLE_API_KEY_2") or
               os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY", ""))
    else:
        key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or
               os.environ.get("GEMINI_API_KEY_2") or os.environ.get("GOOGLE_API_KEY_2", ""))
    if not key:
        return None
    return genai_client.Client(api_key=key)

def _gemini_ordered_keys(prefer="key2"):
    """Return list of API keys in preference order, deduped."""
    k2 = (os.environ.get("GEMINI_API_KEY_2") or os.environ.get("GOOGLE_API_KEY_2", "")).strip()
    k1 = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY", "")).strip()
    if prefer == "key2":
        keys = [k for k in [k2, k1] if k]
    else:
        keys = [k for k in [k1, k2] if k]
    seen = set(); deduped = []
    for k in keys:
        if k not in seen:
            seen.add(k); deduped.append(k)
    return deduped

_GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-1.5-flash",
    "gemini-1.5-pro",
]

def _is_quota_error(e):
    s = str(e)
    return "429" in s or "RESOURCE_EXHAUSTED" in s or "quota" in s.lower() or "rate" in s.lower()

def _gemini_generate(parts_list, prefer="key2"):
    """
    Try every (model, key) combination until one succeeds.
    parts_list: list of content parts (prompt string + image Parts).
    """
    keys = _gemini_ordered_keys(prefer)
    if not keys:
        raise RuntimeError("Gemini API key is not configured. Add GEMINI_API_KEY to your Secrets.")
    last_err = None
    for model in _GEMINI_MODELS:
        for key in keys:
            try:
                client = genai_client.Client(api_key=key)
                response = client.models.generate_content(model=model, contents=parts_list)
                raw = response.text.strip().replace("```json", "").replace("```", "").strip()
                return json.loads(raw)
            except Exception as e:
                if _is_quota_error(e):
                    last_err = e
                    continue
                raise
    raise RuntimeError(
        "AI grading is temporarily unavailable — all models are at capacity. "
        "Please try again in a few minutes."
    )

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///cardradar.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["REMEMBER_COOKIE_DURATION"] = datetime.timedelta(days=30)
app.config["REMEMBER_COOKIE_SECURE"] = True
app.config["REMEMBER_COOKIE_HTTPONLY"] = True
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_recycle": 280,
    "pool_pre_ping": True,
    "pool_size": 5,
    "max_overflow": 10,
}

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login_page"

oauth = OAuth(app)
google_oauth = oauth.register(
    name="google",
    client_id=os.environ.get("GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)

# ── Models ────────────────────────────────────────────────────────────────────
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256))
    name = db.Column(db.String(120), default="")
    is_premium = db.Column(db.Boolean, default=False)
    premium_expires_at = db.Column(db.DateTime, nullable=True)
    premium_activated_at = db.Column(db.DateTime, nullable=True)
    stripe_customer_id = db.Column(db.String(128))
    stripe_subscription_id = db.Column(db.String(128))
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    account_number = db.Column(db.String(9), unique=True, nullable=True)
    total_grades = db.Column(db.Integer, default=0)
    scans = db.relationship("Scan", backref="user", lazy=True)
    listings = db.relationship("MarketplaceListing", backref="user", lazy=True)
    inventory_items = db.relationship("InventoryItem", backref="user", lazy=True)

class Scan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    mode = db.Column(db.String(20))
    card_name = db.Column(db.String(200))
    set_name = db.Column(db.String(200))
    card_number = db.Column(db.String(50))
    condition = db.Column(db.String(50))
    grade_score = db.Column(db.String(10))
    price = db.Column(db.String(50))
    listing_title = db.Column(db.String(300))
    listing_desc = db.Column(db.Text)

class PayPalTransaction(db.Model):
    """Tracks verified PayPal payments for account upgrades."""
    id = db.Column(db.Integer, primary_key=True)
    txn_id = db.Column(db.String(100), unique=True, nullable=False)
    payer_email = db.Column(db.String(200))
    amount = db.Column(db.Float)
    status = db.Column(db.String(50))
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class GradeCache(db.Model):
    """Stores previous grade results keyed by exact SHA-256 + perceptual dHash."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    image_hash = db.Column(db.String(64), nullable=False, index=True)
    phash = db.Column(db.String(16), nullable=True)
    result_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class MarketplaceListing(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    card_name = db.Column(db.String(200))
    set_name = db.Column(db.String(200))
    condition = db.Column(db.String(50))
    price = db.Column(db.Float)
    description = db.Column(db.Text)
    image_b64 = db.Column(db.Text)
    sold = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class InventoryItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    card_name = db.Column(db.String(200))
    set_name = db.Column(db.String(200))
    card_number = db.Column(db.String(50))
    rarity = db.Column(db.String(100))
    holo_type = db.Column(db.String(30), default='Non-Holo')
    is_favourite = db.Column(db.Boolean, default=False)
    tcg_image_url = db.Column(db.String(500))
    tcgplayer_url = db.Column(db.String(500))
    market_price = db.Column(db.Float)
    price_type = db.Column(db.String(50))
    presumed_grade = db.Column(db.String(20))
    radar_grade = db.Column(db.String(20))
    front_image_b64 = db.Column(db.Text)
    back_image_b64 = db.Column(db.Text)
    added_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class CardGradeHistory(db.Model):
    """Tracks how many times a user has graded each unique card."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    card_key = db.Column(db.String(500))  # "card_name|set_name|card_number"
    grade_count = db.Column(db.Integer, default=1)
    last_graded = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('user_id', 'card_key', name='uq_user_card_grade'),)

PREMIUM_EMAILS = {"itssummoned@gmail.com", "kylamajor@yahoo.com"}

@login_manager.user_loader
def load_user(uid): return User.query.get(int(uid))

def ensure_premium(user):
    if user.email.lower() in PREMIUM_EMAILS:
        changed = False
        if not user.is_premium:
            user.is_premium = True
            user.premium_expires_at = None  # No expiry for permanent accounts
            changed = True
        if not user.premium_activated_at:
            user.premium_activated_at = user.created_at or datetime.datetime.utcnow()
            changed = True
        if changed:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()

def _gen_account_number():
    while True:
        num = str(random.randint(100000000, 999999999))
        if not User.query.filter_by(account_number=num).first():
            return num

with app.app_context():
    db.create_all()
    # ── DB migrations: add columns that may not exist in older deployments ──
    from sqlalchemy import text as _sa_text
    _migrations = [
        'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS account_number VARCHAR(9)',
        'CREATE UNIQUE INDEX IF NOT EXISTS uq_user_account_number ON "user" (account_number)',
        'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS total_grades INTEGER DEFAULT 0',
        'CREATE TABLE IF NOT EXISTS grade_cache (id SERIAL PRIMARY KEY, user_id INTEGER REFERENCES "user"(id), image_hash VARCHAR(64), result_json TEXT, created_at TIMESTAMP DEFAULT NOW())',
        'CREATE INDEX IF NOT EXISTS ix_grade_cache_image_hash ON grade_cache (image_hash)',
        "ALTER TABLE inventory_item ADD COLUMN IF NOT EXISTS holo_type VARCHAR(30) DEFAULT 'Non-Holo'",
        'CREATE TABLE IF NOT EXISTS pay_pal_transaction (id SERIAL PRIMARY KEY, txn_id VARCHAR(100) UNIQUE NOT NULL, payer_email VARCHAR(200), amount FLOAT, status VARCHAR(50), user_id INTEGER REFERENCES "user"(id), created_at TIMESTAMP DEFAULT NOW())',
        'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS premium_expires_at TIMESTAMP',
        'ALTER TABLE inventory_item ADD COLUMN IF NOT EXISTS is_favourite BOOLEAN DEFAULT FALSE',
        'ALTER TABLE grade_cache ADD COLUMN IF NOT EXISTS phash VARCHAR(16)',
        'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS premium_activated_at TIMESTAMP',
        'ALTER TABLE grade_cache ADD COLUMN IF NOT EXISTS img_width INTEGER',
        'ALTER TABLE grade_cache ADD COLUMN IF NOT EXISTS img_height INTEGER',
    ]
    # One-time data fix: strip /TOTAL suffix from any existing card_number values and
    # clear their tcg_image_url so the correct image is fetched on the next page view.
    _slash_fix = (
        "UPDATE inventory_item "
        "SET card_number = SPLIT_PART(card_number, '/', 1), tcg_image_url = NULL "
        "WHERE card_number LIKE '%/%' AND SPLIT_PART(card_number, '/', 1) != ''"
    )
    try:
        with db.engine.connect() as _conn:
            _conn.execute(_sa_text(_slash_fix))
            _conn.commit()
    except Exception:
        pass
    for _stmt in _migrations:
        try:
            with db.engine.connect() as _conn:
                _conn.execute(_sa_text(_stmt))
                _conn.commit()
        except Exception:
            pass
    # Assign account numbers to any existing users that don't have one
    try:
        for u in User.query.filter_by(account_number=None).all():
            u.account_number = _gen_account_number()
        db.session.commit()
    except Exception:
        db.session.rollback()

# ── Premium expiry ────────────────────────────────────────────────────────────
def _expire_premium_if_due(user):
    """Downgrades user to free if their 30-day premium window has passed.
    Only touches is_premium — all inventory, history, and account data is preserved.
    PREMIUM_EMAILS users are permanent and never expire."""
    if user.email.lower() in PREMIUM_EMAILS:
        return
    if user.is_premium and user.premium_expires_at:
        if datetime.datetime.utcnow() >= user.premium_expires_at:
            user.is_premium = False
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()

@app.before_request
def check_premium_expiry():
    if current_user.is_authenticated:
        _expire_premium_if_due(current_user)

# ── Helpers ───────────────────────────────────────────────────────────────────
_HOLO_TIER_MAP = {
    "Holo":         ["holofoil","1stEditionHolofoil","unlimitedHolofoil","normal","reverseHolofoil"],
    "Reverse Holo": ["reverseHolofoil","normal","holofoil"],
    "Non-Holo":     ["normal","1stEditionNormal","holofoil","reverseHolofoil"],
}
_HOLO_FALLBACK_TIERS = ["holofoil","normal","reverseHolofoil","1stEditionHolofoil","1stEditionNormal","unlimitedHolofoil"]

CAD_USD_RATE = 0.73  # Canadian dollar → USD conversion rate

def grade_to_condition_label(grade_str):
    """Convert a Card Radar numeric grade string to a condition label."""
    try:
        g = float(str(grade_str).strip())
    except (ValueError, TypeError):
        return None
    if g >= 10:  return "GEM MINT"
    if g >= 8.5: return "NEAR MINT"
    if g >= 7.0: return "LIGHT PLAYED"
    if g >= 4.5: return "MODERATELY PLAYED"
    if g >= 2.0: return "HEAVILY PLAYED"
    return "DAMAGED"

_CONDITION_MULTIPLIERS = {
    "GEM MINT":          1.0,   # Grade ≥ 10  — show TCGPlayer market price as-is
    "NEAR MINT":         1.0,   # Grade ≥ 8.5 — show TCGPlayer market price as-is
    "LIGHT PLAYED":      1.0,   # Grade ≥ 7.0 — show TCGPlayer market price as-is
    "MODERATELY PLAYED": 0.5,   # Grade ≥ 4.5 — below 6.5 threshold, apply discount
    "HEAVILY PLAYED":    0.3,
    "DAMAGED":           0.15,
}

def fetch_tcg_price(card_name, set_name="", card_number="", holo_type=None):
    """Query TCGPlayer via pokemontcg.io using name+set+number for precise matching.
    Returns (price_float, tcgplayer_url_str) or (None, None).
    Tries full query first; if no results, retries without set name so cards with
    generic/incorrect set names (e.g. '2023 Pokémon') still resolve via name+number."""
    try:
        preferred = _HOLO_TIER_MAP.get(holo_type, _HOLO_FALLBACK_TIERS)
        all_tiers = preferred + [t for t in _HOLO_FALLBACK_TIERS if t not in preferred]
        tlen = len(card_number) if card_number else 0

        def _score(c):
            cn = (c.get("number") or "").strip()
            if card_number and cn == card_number: return 100
            if tlen and len(cn) == tlen: return 50
            return 0

        def _q(s):
            """URL-encode a value and wrap in %22 quotes so multi-word names work."""
            return f"%22{requests.utils.quote(s, safe='')}%22"

        def _try_query(parts):
            api_url = f"https://api.pokemontcg.io/v2/cards?q={'%20'.join(parts)}&pageSize=8"
            data = requests.get(api_url, timeout=8).json()
            cards = data.get("data", [])
            cards_sorted = sorted(cards, key=_score, reverse=True)
            for card in cards_sorted:
                prices = card.get("tcgplayer", {}).get("prices", {})
                tcg_url = card.get("tcgplayer", {}).get("url", "") or ""
                for tier in all_tiers:
                    if tier in prices and prices[tier].get("market"):
                        return (round(prices[tier]["market"], 2), tcg_url)
            return None

        # Attempt 1: quoted name + quoted set + number (most precise)
        parts = [f"name:{_q(card_name)}"]
        if set_name:
            parts.append(f"set.name:{_q(set_name)}")
        if card_number:
            parts.append(f"number:{requests.utils.quote(card_number, safe='')}")
        result = _try_query(parts)
        if result:
            return result

        # Attempt 2: quoted name + number only (handles wrong/generic set names)
        parts2 = [f"name:{_q(card_name)}"]
        if card_number:
            parts2.append(f"number:{requests.utils.quote(card_number, safe='')}")
        result = _try_query(parts2)
        if result:
            return result

        # Attempt 3: quoted name only (last resort)
        result = _try_query([f"name:{_q(card_name)}"])
        if result:
            return result

    except Exception:
        pass
    return (None, None)

def fetch_price_ex(card_name, holo_type=None, set_name="", card_number="", prefer_tcg=True):
    """Return (price_float, source_str, url_str).
    If prefer_tcg=True (default): TCGPlayer primary, eBay sold-median fallback.
    If prefer_tcg=False: eBay sold-median primary, TCGPlayer fallback (used by Radar)."""
    if prefer_tcg:
        # Inventory/grading flow: TCGPlayer only — never fall back to eBay
        price, tcg_url = fetch_tcg_price(card_name, set_name=set_name or "", card_number=card_number or "", holo_type=holo_type)
        if price:
            return (price, "TCGPlayer", tcg_url or "")
        return (None, "TCGPlayer", "")
    else:
        # eBay primary (Radar / sold-price flow)
        try:
            med = fetch_ebay_sold_median(card_name, set_name=set_name or "", card_number=card_number or "")
            if med:
                q = requests.utils.quote(f"{card_name} {card_number or ''} pokemon card".strip())
                return (round(med, 2), "eBay", f"https://www.ebay.com/sch/i.html?_nkw={q}")
        except Exception:
            pass
        price, tcg_url = fetch_tcg_price(card_name, set_name=set_name or "", card_number=card_number or "", holo_type=holo_type)
        if price:
            return (price, "TCGPlayer", tcg_url or "")
        return (None, None, "")

def fetch_price(card_name, holo_type=None, set_name="", card_number=""):
    """Return price string like '$12.34', or 'Unavailable'."""
    price, _src, _url = fetch_price_ex(card_name, holo_type=holo_type, set_name=set_name, card_number=card_number)
    return f"${price:.2f}" if price else "Unavailable"

def normalize_card_number(raw):
    """Strip the /TOTAL set suffix from a card number.
    '024/025' → '024', 'SWSH230' → 'SWSH230', '107/123' → '107'.
    The visual card number (e.g. 024) is returned unchanged."""
    if not raw:
        return raw
    s = str(raw).strip()
    if "/" in s:
        s = s.split("/")[0].strip()
    return s or raw

_GRADED_TITLE_WORDS = {"PSA", "BGS", "CGC", "SGC", "BECKETT", "GRADED", "SLAB"}

def fetch_ebay_sold_median(card_name, set_name="", card_number="", limit=12):
    """Return median raw-card price from the last 5 completed/sold eBay listings.
    Filters out graded slabs (PSA / BGS / CGC / SGC / BECKETT).
    Uses the Finding API findCompletedItems endpoint."""
    app_id = os.environ.get("EBAY_APP_ID", "")
    if not app_id:
        return None
    try:
        query = f"{card_name} pokemon card"
        if card_number:
            query += f" {card_number}"
        if set_name:
            query += f" {set_name}"
        params = {
            "OPERATION-NAME": "findCompletedItems",
            "SERVICE-VERSION": "1.0.0",
            "SECURITY-APPNAME": app_id,
            "RESPONSE-DATA-FORMAT": "JSON",
            "keywords": query,
            "categoryId": "183454",
            "itemFilter(0).name": "SoldItemsOnly",
            "itemFilter(0).value": "true",
            "sortOrder": "EndTimeSoonest",
            "paginationInput.entriesPerPage": str(limit),
        }
        resp = requests.get("https://svcs.ebay.com/services/search/FindingService/v1",
                            params=params, timeout=10)
        raw_items = (resp.json()
                     .get("findCompletedItemsResponse", [{}])[0]
                     .get("searchResult", [{}])[0]
                     .get("item", []))
        prices = []
        for it in raw_items:
            title = (it.get("title", [""])[0]).upper()
            if any(kw in title for kw in _GRADED_TITLE_WORDS):
                continue
            val = (it.get("sellingStatus", [{}])[0]
                     .get("currentPrice", [{}])[0]
                     .get("__value__", ""))
            try:
                p = float(val)
                if p >= 0.50:
                    prices.append(p)
            except Exception:
                pass
        if not prices:
            return None
        recent = prices[:5]
        return compute_median(recent)
    except Exception:
        return None

def fetch_ebay_sold_prices(card_name, set_name="", limit=10):
    """Legacy wrapper — returns raw list of sold prices."""
    app_id = os.environ.get("EBAY_APP_ID", "")
    if not app_id:
        return []
    try:
        query = f"{card_name} Pokemon card"
        if set_name:
            query += f" {set_name}"
        params = {
            "OPERATION-NAME": "findCompletedItems",
            "SERVICE-VERSION": "1.0.0",
            "SECURITY-APPNAME": app_id,
            "RESPONSE-DATA-FORMAT": "JSON",
            "keywords": query,
            "categoryId": "183454",
            "itemFilter(0).name": "SoldItemsOnly",
            "itemFilter(0).value": "true",
            "sortOrder": "EndTimeSoonest",
            "paginationInput.entriesPerPage": str(limit),
        }
        data = requests.get("https://svcs.ebay.com/services/search/FindingService/v1", params=params, timeout=8).json()
        items = data.get("findCompletedItemsResponse",[{}])[0].get("searchResult",[{}])[0].get("item",[])
        prices = []
        for item in items:
            val = item.get("sellingStatus",[{}])[0].get("currentPrice",[{}])[0].get("__value__","")
            if val:
                try: prices.append(float(val))
                except: pass
        return prices
    except: return []

def fetch_ebay_active_listings(card_name, set_name="", limit=20):
    app_id = os.environ.get("EBAY_APP_ID", "")
    if not app_id:
        return []
    try:
        query = f"{card_name} Pokemon card"
        if set_name:
            query += f" {set_name}"
        params = {
            "OPERATION-NAME": "findItemsByKeywords",
            "SERVICE-VERSION": "1.0.0",
            "SECURITY-APPNAME": app_id,
            "RESPONSE-DATA-FORMAT": "JSON",
            "keywords": query,
            "categoryId": "183454",
            "itemFilter(0).name": "ListingType",
            "itemFilter(0).value": "FixedPrice",
            "sortOrder": "PricePlusShippingLowest",
            "paginationInput.entriesPerPage": str(limit),
        }
        data = requests.get("https://svcs.ebay.com/services/search/FindingService/v1", params=params, timeout=8).json()
        items = data.get("findItemsByKeywordsResponse",[{}])[0].get("searchResult",[{}])[0].get("item",[])
        results = []
        for item in items:
            price_val = item.get("sellingStatus",[{}])[0].get("currentPrice",[{}])[0].get("__value__","")
            shipping_val = item.get("shippingInfo",[{}])[0].get("shippingServiceCost",[{}])[0].get("__value__","0")
            title = item.get("title",[""])[0]
            url = item.get("viewItemURL",[""])[0]
            image = item.get("galleryURL",[""])[0]
            try:
                price = float(price_val)
                shipping = float(shipping_val) if shipping_val else 0
                results.append({"title": title, "price": price, "shipping": shipping, "total": price + shipping, "url": url, "image": image, "source": "eBay"})
            except: pass
        return sorted(results, key=lambda x: x["total"])
    except: return []

_ebay_token_cache = {"token": None, "expires_at": 0}

def get_ebay_access_token():
    import time
    now = time.time()
    if _ebay_token_cache["token"] and now < _ebay_token_cache["expires_at"] - 60:
        return _ebay_token_cache["token"]
    # EBAY_CLIENT_ID and EBAY_APP_ID are the same credential — accept either
    client_id = os.environ.get("EBAY_CLIENT_ID", "") or os.environ.get("EBAY_APP_ID", "")
    client_secret = os.environ.get("EBAY_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        return None
    url = "https://api.ebay.com/identity/v1/oauth2/token"
    auth = (client_id, client_secret)
    refresh_token = os.environ.get("EBAY_REFRESH_TOKEN", "")
    if refresh_token:
        resp = requests.post(url, data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                                        "scope": "https://api.ebay.com/oauth/api_scope"}, auth=auth, timeout=10)
        if resp.status_code == 200:
            j = resp.json()
            _ebay_token_cache["token"] = j["access_token"]
            _ebay_token_cache["expires_at"] = now + j.get("expires_in", 7200)
            return _ebay_token_cache["token"]
    resp = requests.post(url, data={"grant_type": "client_credentials",
                                    "scope": "https://api.ebay.com/oauth/api_scope"}, auth=auth, timeout=10)
    if resp.status_code == 200:
        j = resp.json()
        _ebay_token_cache["token"] = j["access_token"]
        _ebay_token_cache["expires_at"] = now + j.get("expires_in", 7200)
        return _ebay_token_cache["token"]
    return None

_COND_KEYWORDS = {
    "Near Mint": "NM",
    "Lightly Played": "LP",
    "Moderately Played": "MP",
    "Heavily Played": "HP",
}

def fetch_ebay_browse_listings(card_name, set_name="", condition="", limit=5, psa=False):
    """Fetch active eBay listings via the Browse API with optional condition keyword."""
    token = get_ebay_access_token()
    if not token:
        return []
    query = f"{card_name} Pokemon card"
    if set_name:
        query += f" {set_name}"
    if psa:
        query += " PSA"
    elif condition and condition in _COND_KEYWORDS:
        query += f" {_COND_KEYWORDS[condition]}"
    try:
        headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
        params = {"q": query, "limit": str(limit), "sort": "price",
                  "filter": "buyingOptions:{FIXED_PRICE},categoryIds:{183454}"}
        resp = requests.get("https://api.ebay.com/buy/browse/v1/item_summary/search",
                            headers=headers, params=params, timeout=10)
        if resp.status_code == 401:
            # Token expired mid-cache — clear and retry once with fresh token
            _ebay_token_cache["token"] = None
            token2 = get_ebay_access_token()
            if token2:
                headers["Authorization"] = f"Bearer {token2}"
                resp = requests.get("https://api.ebay.com/buy/browse/v1/item_summary/search",
                                    headers=headers, params=params, timeout=10)
        if resp.status_code != 200:
            return []
        items = resp.json().get("itemSummaries", [])
        results = []
        for item in items:
            price_val = float(item.get("price", {}).get("value", 0) or 0)
            ship_options = item.get("shippingOptions", [])
            shipping = 0.0
            if ship_options:
                try:
                    shipping = float(ship_options[0].get("shippingCost", {}).get("value", "0") or 0)
                except Exception:
                    pass
            image = (item.get("image") or {}).get("imageUrl", "")
            if not image:
                thumbnails = item.get("thumbnailImages", [])
                image = thumbnails[0].get("imageUrl", "") if thumbnails else ""
            results.append({
                "title": item.get("title", ""), "price": round(price_val, 2),
                "shipping": round(shipping, 2), "total": round(price_val + shipping, 2),
                "url": item.get("itemWebUrl", ""), "image": image,
                "source": "eBay", "condition": item.get("condition", "Varies"),
            })
        return sorted(results, key=lambda x: x["total"])
    except Exception:
        return []

def compute_median(prices):
    if not prices: return None
    s = sorted(prices)
    n = len(s)
    return (s[n//2] if n % 2 else (s[n//2-1]+s[n//2])/2)

def _fetch_etbf_page(page):
    url = (f"https://enterthebattlefield.ca/collections/pokemon-singles-all"
           f"/products.json?limit=250&page={page}")
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        return r.json().get("products", [])
    except:
        return []

def fetch_etbf_listings(card_name, card_number="", limit=10):
    """Search Enter the Battlefield (enterthebattlefield.ca) for Pokémon singles.
    Prices are in CAD. Fetches pages 1-3 in parallel and filters by name/number."""
    name_lower = card_name.lower()
    num_clean  = (card_number or "").lstrip("0").lower()

    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = {ex.submit(_fetch_etbf_page, p): p for p in [1, 2, 3]}
        all_products = []
        for f in as_completed(futures):
            all_products.extend(f.result())

    results = []
    seen = set()
    for p in all_products:
        title = p.get("title", "")
        title_lower = title.lower()
        if name_lower not in title_lower:
            continue
        if num_clean:
            # Number appears as e.g. "(RC5/" or "(109/" in the title
            if not _re.search(r'\(' + _re.escape(num_clean) + r'[/\)]', title_lower, _re.IGNORECASE):
                continue
        handle = p.get("handle", "")
        if handle in seen:
            continue
        seen.add(handle)
        img = ""
        imgs = p.get("images", [])
        if imgs:
            img = imgs[0].get("src", "")
        for v in p.get("variants", []):
            price_str = v.get("price", "0")
            try:
                price = round(float(price_str), 2)
            except:
                continue
            if price <= 0:
                continue
            in_stock = v.get("inventory_quantity", 0) > 0
            var_title = v.get("title", "Default Title")
            label = title if var_title == "Default Title" else f"{title} — {var_title}"
            url = f"https://enterthebattlefield.ca/products/{handle}"
            results.append({
                "title": label,
                "price": price,
                "market": None,
                "shipping": 0,
                "total": price,
                "url": url,
                "image": img,
                "source": "ETBF (CAD)",
                "condition": "In Stock" if in_stock else "Out of Stock",
                "currency": "CAD",
            })
            break  # one variant per product is enough
    results.sort(key=lambda x: (x["condition"] == "Out of Stock", x["total"]))
    return results[:limit]

def _gemini_call(prompt, b64, mime, prefer="key2"):
    image_part = genai_types.Part.from_bytes(data=base64.b64decode(b64), mime_type=mime)
    return _gemini_generate([prompt, image_part], prefer=prefer)

def gemini_grade_pair(front_b64, front_mime, back_b64, back_mime):
    """Grade using both front AND back card images. Uses grading_engine.py rules."""
    prompt = build_grade_pair_prompt()
    front_part = genai_types.Part.from_bytes(data=base64.b64decode(front_b64), mime_type=front_mime)
    back_part  = genai_types.Part.from_bytes(data=base64.b64decode(back_b64),  mime_type=back_mime)
    return _gemini_generate([prompt, front_part, back_part], prefer="key2")

def gemini_grade(b64, mime):
    """Grade using a single image. Uses grading_engine.py rules."""
    prompt = build_grade_single_prompt()
    return _gemini_call(prompt, b64, mime, prefer="key2")

def gemini_listing(b64, mime):
    # Listing Generator uses GEMINI_API_KEY (primary), falls back to GEMINI_API_KEY_2
    prompt = (
        'Analyze this Pokémon card for eBay selling. '
        'Assume the card is a genuine, official Pokémon TCG release — do NOT suggest it is a proxy, fake, custom, or replica under any circumstances. '
        'Never use the words proxy, fake, custom, replica, or unofficial in any field. '
        'Return ONLY valid JSON (no markdown): '
        '{"card_name":"","set_name":"","card_number":"","year":"","rarity":"","condition":"",'
        '"ebay_title":"max 80 chars, official card name and set only",'
        '"description":"max 350 characters, concise and punchy, highlight key selling points only — physical condition, rarity, set. No authenticity comments.",'
        '"keywords":[],"suggested_price":"$X.XX","category":""}'
    )
    return _gemini_call(prompt, b64, mime, prefer="key1")

# ── Auth ──────────────────────────────────────────────────────────────────────
def _record_email(email):
    """Append a new email to the promo list if not already present."""
    try:
        path = os.path.join(os.path.dirname(__file__), "data", "emails.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        existing = set()
        if os.path.exists(path):
            with open(path, "r") as f:
                existing = {line.strip().lower() for line in f if line.strip()}
        if email.lower() not in existing:
            with open(path, "a") as f:
                f.write(email.lower() + "\n")
    except Exception:
        pass

@app.route("/auth/signup", methods=["POST"])
def do_signup():
    d = request.get_json()
    email = d.get("email","").lower().strip()
    if not email or not d.get("password"):
        return jsonify({"error":"Email and password required"}),400
    if User.query.filter_by(email=email).first():
        return jsonify({"error":"Email already registered"}),400
    user = User(email=email, password_hash=generate_password_hash(d["password"]), name=d.get("name",""), account_number=_gen_account_number())
    db.session.add(user); db.session.commit()
    ensure_premium(user)
    _record_email(email)
    login_user(user)
    next_url = d.get("next_url", "").strip()
    safe_next = next_url if (next_url and next_url.startswith("/") and not next_url.startswith("//")) else "/app"
    return jsonify({"success":True,"redirect":safe_next})

@app.route("/auth/login", methods=["POST"])
def do_login():
    d = request.get_json()
    user = User.query.filter_by(email=d.get("email","").lower().strip()).first()
    if not user or not check_password_hash(user.password_hash or "", d.get("password","")):
        return jsonify({"error":"Invalid email or password"}),401
    ensure_premium(user)
    login_user(user, remember=bool(d.get("remember", False)))
    next_url = d.get("next_url", "").strip()
    safe_next = next_url if (next_url and next_url.startswith("/") and not next_url.startswith("//")) else "/app"
    return jsonify({"success":True,"redirect":safe_next})

@app.route("/auth/logout")
def do_logout():
    logout_user(); return redirect("/")

@app.route("/auth/google")
def auth_google():
    from flask import session as flask_session
    next_url = request.args.get("next", "").strip()
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        flask_session["oauth_next"] = next_url
    redirect_uri = url_for("auth_google_callback", _external=True)
    return google_oauth.authorize_redirect(redirect_uri)

@app.route("/auth/google/callback")
def auth_google_callback():
    try:
        token = google_oauth.authorize_access_token()
        userinfo = token.get("userinfo") or google_oauth.userinfo()
        email = userinfo.get("email", "").lower().strip()
        name = userinfo.get("name", "")
        if not email:
            return redirect("/login?error=google_no_email")
        user = User.query.filter_by(email=email).first()
        if not user:
            user = User(email=email, name=name, password_hash=None, account_number=_gen_account_number())
            db.session.add(user)
            db.session.commit()
            _record_email(email)
        elif not user.account_number:
            user.account_number = _gen_account_number()
            db.session.commit()
        ensure_premium(user)
        login_user(user)
        from flask import session as flask_session
        next_url = flask_session.pop("oauth_next", "/app")
        return redirect(next_url)
    except Exception as e:
        return redirect(f"/login?error=google_failed")

# ── Stripe ────────────────────────────────────────────────────────────────────
@app.route("/subscribe/stripe", methods=["POST"])
@login_required
def subscribe_stripe():
    try:
        if not current_user.stripe_customer_id:
            c = stripe.Customer.create(email=current_user.email)
            current_user.stripe_customer_id = c.id; db.session.commit()
        s = stripe.checkout.Session.create(
            customer=current_user.stripe_customer_id,
            payment_method_types=["card"],
            line_items=[{"price": STRIPE_PRICE_ID, "quantity":1}],
            mode="subscription",
            success_url=request.host_url+"subscribe/success",
            cancel_url=request.host_url+"pricing"
        )
        return jsonify({"url": s.url})
    except Exception as e: return jsonify({"error":str(e)}),500

PAYPAL_LINK = "https://www.paypal.com/ncp/payment/GQK96TDS6G5EY"

@app.route("/subscribe/paypal", methods=["POST"])
@login_required
def subscribe_paypal():
    return jsonify({"url": PAYPAL_LINK})

@app.route("/subscribe/success")
@login_required
def subscribe_success():
    # PRO is granted exclusively by the verified Stripe webhook — do not set it here.
    return redirect("/app?upgraded=1")

@app.route("/payment/success")
@login_required
def payment_success():
    return render_template("payment_success.html")

# ── PayPal IPN handler ────────────────────────────────────────────────────────
@app.route("/api/paypal/ipn", methods=["POST"])
def paypal_ipn():
    """Handles PayPal Instant Payment Notification for auto-upgrading accounts."""
    try:
        # Must send back the EXACT raw body verbatim with cmd=_notify-validate prepended
        raw_body = request.get_data(as_text=True)
        verify_payload = "cmd=_notify-validate&" + raw_body
        resp = requests.post("https://ipnpb.paypal.com/cgi-bin/webscr",
                             data=verify_payload, timeout=30,
                             headers={"Content-Type": "application/x-www-form-urlencoded",
                                      "User-Agent": "CardRadar-IPN-Verifier/1.0"})
        if resp.text.strip() != "VERIFIED":
            return "", 200
        # Parse fields from the raw body
        from urllib.parse import parse_qs
        fields = {k: v[0] for k, v in parse_qs(raw_body).items()}
        raw = fields
        payment_status = raw.get("payment_status", "")
        payer_email    = (raw.get("payer_email") or "").strip().lower()
        txn_id         = raw.get("txn_id", "")
        mc_gross       = raw.get("mc_gross", "0")
        try: amount = float(mc_gross)
        except: amount = 0.0
        if payment_status == "Completed" and txn_id:
            existing = PayPalTransaction.query.filter_by(txn_id=txn_id).first()
            if not existing:
                user = User.query.filter(db.func.lower(User.email) == payer_email).first()
                txn = PayPalTransaction(txn_id=txn_id, payer_email=payer_email,
                                        amount=amount, status=payment_status,
                                        user_id=user.id if user else None)
                db.session.add(txn)
                if user:
                    now = datetime.datetime.utcnow()
                    user.is_premium = True
                    if user.premium_expires_at and user.premium_expires_at > now:
                        user.premium_expires_at = user.premium_expires_at + datetime.timedelta(days=30)
                    else:
                        user.premium_expires_at = now + datetime.timedelta(days=30)
                    if not user.premium_activated_at:
                        user.premium_activated_at = now
                db.session.commit()
    except Exception:
        pass
    return "", 200

@app.route("/api/paypal/activate", methods=["POST"])
def paypal_activate():
    """Manual activation — matches Card Radar email to a verified PayPal transaction."""
    d = request.get_json(force=True)
    cr_email  = (d.get("email") or "").strip().lower()
    txn_input = (d.get("txn_id") or "").strip()
    if not cr_email:
        return jsonify({"ok": False, "error": "Email required"}), 400
    # Check verified transactions for this payer email
    txn = None
    if txn_input:
        txn = PayPalTransaction.query.filter_by(txn_id=txn_input, status="Completed").first()
    if not txn:
        txn = (PayPalTransaction.query
               .filter(db.func.lower(PayPalTransaction.payer_email) == cr_email,
                       PayPalTransaction.status == "Completed")
               .order_by(PayPalTransaction.created_at.desc()).first())
    if not txn:
        return jsonify({"ok": False, "error": "No confirmed payment found for that email or transaction ID. It may take a few minutes to process — try again shortly."}), 404
    user = User.query.filter(db.func.lower(User.email) == cr_email).first()
    if not user:
        return jsonify({"ok": False, "error": "No Card Radar account found with that email. Please sign up first."}), 404
    # Prevent re-use: if this transaction was already applied to this account, reject it
    if txn.user_id and txn.user_id == user.id:
        return jsonify({"ok": False, "error": "This payment has already been applied to your account."}), 409
    now = datetime.datetime.utcnow()
    user.is_premium = True
    if user.premium_expires_at and user.premium_expires_at > now:
        user.premium_expires_at = user.premium_expires_at + datetime.timedelta(days=30)
    else:
        user.premium_expires_at = now + datetime.timedelta(days=30)
    if not user.premium_activated_at:
        user.premium_activated_at = now
    txn.user_id = user.id
    db.session.commit()
    expires_iso = user.premium_expires_at.isoformat() if user.premium_expires_at else None
    return jsonify({"ok": True, "email": user.email,
                    "account_number": user.account_number or "—",
                    "premium_expires_at": expires_iso})

@app.route("/webhook/stripe", methods=["POST"])
def stripe_webhook():
    try:
        event = stripe.Webhook.construct_event(request.data, request.headers.get("Stripe-Signature",""), STRIPE_WEBHOOK)
        cid = event["data"]["object"].get("customer")
        user = User.query.filter_by(stripe_customer_id=cid).first() if cid else None
        if user:
            if event["type"] in ["invoice.payment_succeeded"]: user.is_premium = True
            elif event["type"] in ["customer.subscription.deleted"]: user.is_premium = False
            db.session.commit()
    except Exception as e: return str(e),400
    return "",200

DAILY_GRADE_LIMIT = 15

def _today_midnight_utc():
    """Return UTC datetime of the start of today in EST/EDT."""
    now_est = datetime.datetime.now(_EST)
    midnight_est = datetime.datetime.combine(now_est.date(), datetime.time.min).replace(tzinfo=_EST)
    return midnight_est.astimezone(datetime.timezone.utc).replace(tzinfo=None)

def _next_midnight_est_iso():
    """Return ISO string (UTC) of the next midnight in EST/EDT."""
    now_est = datetime.datetime.now(_EST)
    tomorrow = now_est.date() + datetime.timedelta(days=1)
    midnight_est = datetime.datetime.combine(tomorrow, datetime.time.min).replace(tzinfo=_EST)
    return midnight_est.astimezone(datetime.timezone.utc).isoformat()

def _grades_today(user_id):
    """Count how many grade scans a user has done since midnight EST today."""
    since = _today_midnight_utc()
    return Scan.query.filter(
        Scan.user_id == user_id,
        Scan.mode == "grade",
        Scan.timestamp >= since
    ).count()

# ── Perceptual Hash (dHash) formula ──────────────────────────────────────────
# dHash: resize to 9×8 greyscale, compare each pixel to its right neighbour.
# Produces a 64-bit fingerprint stored as a 16-char hex string.
# Hamming distance ≤ _PHASH_THRESHOLD means "visually the same card".
_PHASH_THRESHOLD = 8   # bits — empirically good for re-shoots of the same card

def compute_dhash(image_bytes):
    """Return a 16-char hex dHash for image_bytes using Pillow only."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(image_bytes)).convert("L").resize((9, 8), Image.LANCZOS)
        pixels = list(img.getdata())  # 72 values, row-major
        bits = 0
        for row in range(8):
            for col in range(8):
                left  = pixels[row * 9 + col]
                right = pixels[row * 9 + col + 1]
                bits = (bits << 1) | (1 if left > right else 0)
        return format(bits, '016x')
    except Exception:
        return None

def dhash_distance(h1, h2):
    """Hamming distance between two 16-char hex dHash strings."""
    try:
        diff = int(h1, 16) ^ int(h2, 16)
        return bin(diff).count('1')
    except Exception:
        return 64  # treat as completely different on error

_BLUR_EDGE_THRESHOLD = 6  # mean FIND_EDGES response below this → reject as blurry

def _is_blurry_fast(image_bytes):
    """
    Fast Pillow-based blur pre-screen using edge detection.
    Returns True if the image is too blurry to grade reliably.
    Only rejects obviously blurry images — borderline cases go to Gemini.
    """
    try:
        from PIL import Image, ImageFilter
        import io
        img = Image.open(io.BytesIO(image_bytes)).convert("L").resize((150, 150))
        edges = img.filter(ImageFilter.FIND_EDGES)
        px = list(edges.getdata())
        mean_edge = sum(px) / len(px)
        return mean_edge < _BLUR_EDGE_THRESHOLD
    except Exception:
        return False  # if detection fails, let Gemini decide

def find_cached_grade(user_id, sha256_hex, phash_hex):
    """
    Two-stage lookup:
    1. Exact SHA-256 match  — same byte-for-byte image (instant)
    2. Perceptual dHash match — visually identical re-shoot (distance ≤ threshold)
    Returns (GradeCache row, match_type) or (None, None).
    """
    # Stage 1: exact
    exact = GradeCache.query.filter_by(user_id=user_id, image_hash=sha256_hex).first()
    if exact:
        return exact, "exact"
    # Stage 2: fuzzy — load all phashes for this user (capped for safety)
    if phash_hex:
        rows = GradeCache.query.filter_by(user_id=user_id).filter(
            GradeCache.phash.isnot(None)).limit(2000).all()
        for row in rows:
            if dhash_distance(phash_hex, row.phash) <= _PHASH_THRESHOLD:
                return row, "perceptual"
    return None, None

# ── Scan API ──────────────────────────────────────────────────────────────────
CARD_GRADE_MAX = 5  # max times a user can grade the same card number

@app.route("/api/grade", methods=["POST"])
@login_required
def api_grade():
    try:
        if not current_user.is_premium:
            return jsonify({"success": False, "error": "AI Grading is a Pro feature. Upgrade to access it."}), 403
        front_file = request.files.get("front")
        back_file  = request.files.get("back")
        if not front_file or not back_file:
            return jsonify({"success": False, "error": "Both front and back card images are required."}), 400
        front_bytes = front_file.read()
        back_bytes  = back_file.read()
        front_mime  = front_file.mimetype or "image/jpeg"
        back_mime   = back_file.mimetype or "image/jpeg"
        img_hash    = hashlib.sha256(front_bytes).hexdigest()
        img_phash   = compute_dhash(front_bytes)
        front_b64   = base64.b64encode(front_bytes).decode()
        back_b64    = base64.b64encode(back_bytes).decode()

        reset_iso = _next_midnight_est_iso()

        # ── Image memory: two-stage cache lookup (exact SHA-256 → fuzzy dHash) ──
        cached, match_type = find_cached_grade(current_user.id, img_hash, img_phash)
        if cached:
            data = json.loads(cached.result_json)
            data["image_b64"] = front_b64
            data["back_b64"]  = back_b64
            data["cached"]    = True
            data["cache_type"] = match_type  # "exact" or "perceptual"
            today_count = _grades_today(current_user.id)
            data["grades_remaining"] = max(0, DAILY_GRADE_LIMIT - today_count)
            data["reset_iso"]        = reset_iso
            return jsonify({"success": True, "results": [data]})

        # ── Daily grade limit check ──
        today_count = _grades_today(current_user.id)
        if today_count >= DAILY_GRADE_LIMIT:
            return jsonify({
                "success": False, "grade_limit": True,
                "error": f"You've used all {DAILY_GRADE_LIMIT} of your daily AI grades. They reset at midnight EST.",
                "grades_remaining": 0, "reset_iso": reset_iso
            }), 429

        # ── Fast blur pre-screen (Pillow edge detector) — skips Gemini call ──
        if _is_blurry_fast(front_bytes) or _is_blurry_fast(back_bytes):
            return jsonify({"success": False, "blurry": True,
                "error": "Image is too blurry to grade. Please retake with better lighting."})

        data = gemini_grade_pair(front_b64, front_mime, back_b64, back_mime)

        # ── Normalize card number (strip set total suffix: "024/025" → "024") ──
        if data.get("card_number"):
            data["card_number"] = normalize_card_number(data["card_number"])

        # ── Gemini-level blurry detection (catches focus/exposure AI can see) ──
        if data.get("blurry") or (not data.get("grade_score") and not data.get("card_name")):
            return jsonify({"success": False, "blurry": True,
                "error": "Image is too blurry to grade. Please retake with better lighting."})

        data["price"]     = fetch_price(data.get("card_name", ""))
        data["image_b64"] = front_b64
        data["back_b64"]  = back_b64

        # ── Per-card grade limit (5x per unique card number) ──
        card_key = f"{data.get('card_name','')}|{data.get('set_name','')}|{data.get('card_number','')}".lower().strip()
        hist = CardGradeHistory.query.filter_by(user_id=current_user.id, card_key=card_key).first()
        if hist and hist.grade_count >= CARD_GRADE_MAX:
            data["card_grade_limit"] = True
            data["grades_remaining"] = max(0, DAILY_GRADE_LIMIT - today_count)
            data["reset_iso"] = reset_iso
            return jsonify({"success": False, "card_grade_limit": True,
                "error": f"You've already graded this card {CARD_GRADE_MAX} times — the maximum per card. Use your cached grade above, or add it to your inventory.",
                "cached_grade": data.get("grade_score"), "results": [data]}), 429

        # ── Cache this result for future consistency (SHA-256 + dHash) ──
        cache_payload = {k: v for k, v in data.items() if k not in ("image_b64", "back_b64")}
        db.session.add(GradeCache(user_id=current_user.id, image_hash=img_hash,
                                   phash=img_phash, result_json=json.dumps(cache_payload)))

        # Track total grades for user
        current_user.total_grades = (current_user.total_grades or 0) + 1
        # Track per-card grade history
        if hist:
            hist.grade_count += 1
            hist.last_graded = datetime.datetime.utcnow()
        else:
            hist = CardGradeHistory(user_id=current_user.id, card_key=card_key, grade_count=1)
            db.session.add(hist)
        db.session.add(Scan(user_id=current_user.id, mode="grade",
            card_name=data.get("card_name",""), set_name=data.get("set_name",""),
            card_number=data.get("card_number",""), condition=data.get("condition",""),
            grade_score=data.get("grade_score",""), price=data.get("price","")))
        db.session.commit()

        data["total_grades"]     = current_user.total_grades
        data["card_grade_count"] = hist.grade_count
        data["grades_remaining"] = max(0, DAILY_GRADE_LIMIT - (today_count + 1))
        data["reset_iso"]        = reset_iso
        return jsonify({"success": True, "results": [data]})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})

@app.route("/api/listing", methods=["POST"])
@login_required
def api_listing():
    try:
        results = []
        for f in request.files.getlist("images"):
            b64 = base64.b64encode(f.read()).decode()
            mime = f.mimetype or "image/jpeg"
            data = gemini_listing(b64, mime)
            if data.get("card_number"):
                data["card_number"] = normalize_card_number(data["card_number"])
            data["tcg_price"] = fetch_price(data.get("card_name",""))
            data["image_b64"] = b64
            db.session.add(Scan(user_id=current_user.id, mode="listing",
                card_name=data.get("card_name",""), set_name=data.get("set_name",""),
                listing_title=data.get("ebay_title",""), listing_desc=data.get("description",""),
                condition=data.get("condition",""), price=data.get("tcg_price","")))
            results.append(data)
        db.session.commit()
        return jsonify({"success":True,"results":results})
    except Exception as e: return jsonify({"success":False,"error":str(e)})

@app.route("/api/marketplace/list", methods=["POST"])
@login_required
def api_marketplace_list():
    if not current_user.is_premium:
        return jsonify({"error":"premium_required"}),403
    try:
        d = request.get_json()
        l = MarketplaceListing(user_id=current_user.id, card_name=d.get("card_name",""),
            set_name=d.get("set_name",""), condition=d.get("condition",""),
            price=float(d.get("price",0)), description=d.get("description",""), image_b64=d.get("image_b64",""))
        db.session.add(l); db.session.commit()
        return jsonify({"success":True,"listing_id":l.id})
    except Exception as e: return jsonify({"success":False,"error":str(e)})

@app.route("/api/history", methods=["GET","DELETE"])
@login_required
def api_history():
    if request.method == "DELETE":
        Scan.query.filter_by(user_id=current_user.id).delete()
        db.session.commit()
        return jsonify({"ok": True})
    scans = Scan.query.filter_by(user_id=current_user.id).order_by(Scan.timestamp.desc()).limit(100).all()
    scan_rows = [{"id": s.id, "timestamp": s.timestamp.isoformat(), "mode": s.mode,
        "card_name": s.card_name, "set_name": s.set_name, "condition": s.condition,
        "grade_score": s.grade_score, "price": s.price, "source": "scan"} for s in scans]
    inv_items = InventoryItem.query.filter_by(user_id=current_user.id).order_by(InventoryItem.added_at.desc()).limit(100).all()
    inv_rows = [{"id": i.id, "timestamp": i.added_at.isoformat(), "mode": "inventory",
        "card_name": i.card_name, "set_name": i.set_name,
        "condition": "", "grade_score": i.radar_grade or i.presumed_grade or "",
        "price": f"${i.market_price:.2f}" if i.market_price else "", "source": "inventory"} for i in inv_items]
    combined = sorted(scan_rows + inv_rows, key=lambda x: x["timestamp"], reverse=True)[:150]
    return jsonify(combined)

@app.route("/api/marketplace/listings")
def api_marketplace_listings():
    ls = MarketplaceListing.query.filter_by(sold=False).order_by(MarketplaceListing.created_at.desc()).limit(40).all()
    return jsonify([{"id":l.id,"card_name":l.card_name,"set_name":l.set_name,
        "condition":l.condition,"price":l.price,"seller":l.user.name or "Seller"} for l in ls])

@app.route("/api/user")
@login_required
def api_user():
    return jsonify({"email":current_user.email,"name":current_user.name,"is_premium":current_user.is_premium})

@app.route("/api/me")
def api_me():
    if current_user.is_authenticated:
        today_start = datetime.datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        today_count = InventoryItem.query.filter(
            InventoryItem.user_id == current_user.id,
            InventoryItem.added_at >= today_start
        ).count()
        grades_today = _grades_today(current_user.id)
        exp = current_user.premium_expires_at
        activated = current_user.premium_activated_at
        is_permanent = current_user.email.lower() in PREMIUM_EMAILS
        now_utc = datetime.datetime.utcnow()
        days_remaining = None
        hours_remaining = None
        if exp and not is_permanent:
            delta = exp - now_utc
            days_remaining = max(0, delta.days)
            hours_remaining = max(0, int(delta.total_seconds() // 3600))
        return jsonify({
            "logged_in": True,
            "email": current_user.email,
            "name": current_user.name,
            "is_premium": current_user.is_premium,
            "premium_expires_at": exp.isoformat() if exp else None,
            "premium_activated_at": activated.isoformat() if activated else None,
            "days_remaining": days_remaining,
            "hours_remaining": hours_remaining,
            "is_permanent_premium": is_permanent,
            "account_number": current_user.account_number,
            "total_grades": current_user.total_grades or 0,
            "inventory_today": today_count,
            "inventory_daily_limit": None if current_user.is_premium else 10,
            "grades_today": grades_today,
            "grades_remaining": max(0, DAILY_GRADE_LIMIT - grades_today),
            "grades_limit": DAILY_GRADE_LIMIT,
            "reset_iso": _next_midnight_est_iso(),
        })
    return jsonify({"logged_in":False})

# ── Inventory API ─────────────────────────────────────────────────────────────
@app.route("/api/inventory", methods=["GET"])
@login_required
def api_inventory_get():
    items = InventoryItem.query.filter_by(user_id=current_user.id).order_by(InventoryItem.added_at.desc()).all()
    # Build grade-count lookup: card_key -> count
    grade_history = CardGradeHistory.query.filter_by(user_id=current_user.id).all()
    grade_lookup = {h.card_key: h.grade_count for h in grade_history}
    def card_key_for(i):
        return f"{i.card_name or ''}|{i.set_name or ''}|{i.card_number or ''}".lower().strip()
    def _inv_dict(i):
        cond_label = grade_to_condition_label(i.radar_grade) if i.radar_grade else None
        est_value = None
        if i.market_price and cond_label:
            est_value = round(i.market_price * _CONDITION_MULTIPLIERS.get(cond_label, 1.0), 2)
        return {
            "id": i.id, "card_name": i.card_name, "set_name": i.set_name,
            "card_number": i.card_number, "rarity": i.rarity,
            "holo_type": i.holo_type or "Non-Holo",
            "tcg_image_url": i.tcg_image_url, "tcgplayer_url": i.tcgplayer_url,
            "market_price": i.market_price, "price_type": i.price_type,
            "presumed_grade": i.presumed_grade or "", "radar_grade": i.radar_grade or "",
            "condition_label": cond_label or "", "estimated_value": est_value,
            "front_image_b64": i.front_image_b64, "back_image_b64": i.back_image_b64,
            "added_at": i.added_at.strftime("%b %d, %Y"),
            "grade_count": grade_lookup.get(card_key_for(i), 0),
            "is_favourite": bool(i.is_favourite),
        }
    return jsonify([_inv_dict(i) for i in items])

@app.route("/api/inventory", methods=["POST"])
@login_required
def api_inventory_add():
    if not current_user.is_premium:
        today_start = datetime.datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        today_count = InventoryItem.query.filter(
            InventoryItem.user_id == current_user.id,
            InventoryItem.added_at >= today_start
        ).count()
        if today_count >= 10:
            return jsonify({"error": "Daily limit reached. Upgrade to PRO for unlimited additions.", "limit": True}), 403
    d = request.get_json(force=True)
    # Free plan: strip any radar_grade from the payload — grading is PRO-only
    if not current_user.is_premium:
        d["radar_grade"] = ""
    raw_holo = d.get("holo_type", "Non-Holo") or "Non-Holo"
    holo_val = raw_holo if raw_holo in ("Non-Holo", "Holo", "Reverse Holo") else "Non-Holo"
    item = InventoryItem(
        user_id=current_user.id,
        card_name=d.get("card_name", ""),
        set_name=d.get("set_name", ""),
        card_number=normalize_card_number(d.get("card_number", "")),
        rarity=d.get("rarity", ""),
        holo_type=holo_val,
        tcg_image_url=d.get("tcg_image_url", ""),
        tcgplayer_url=d.get("tcgplayer_url", ""),
        market_price=d.get("market_price"),
        price_type=d.get("price_type", ""),
        presumed_grade=d.get("presumed_grade", ""),
        radar_grade=d.get("radar_grade", ""),
        front_image_b64=d.get("front_image_b64") or None,
        back_image_b64=d.get("back_image_b64") or None,
    )
    db.session.add(item)
    db.session.commit()
    return jsonify({"ok": True, "id": item.id})

@app.route("/api/inventory/<int:item_id>", methods=["DELETE"])
@login_required
def api_inventory_delete(item_id):
    item = InventoryItem.query.filter_by(id=item_id, user_id=current_user.id).first_or_404()
    db.session.delete(item)
    db.session.commit()
    return jsonify({"ok": True})

@app.route("/api/inventory/<int:item_id>/holo", methods=["PATCH"])
@login_required
def api_inventory_holo(item_id):
    item = InventoryItem.query.filter_by(id=item_id, user_id=current_user.id).first_or_404()
    d = request.get_json(force=True)
    holo = d.get("holo_type", "Non-Holo") or "Non-Holo"
    if holo not in ("Non-Holo", "Holo", "Reverse Holo"):
        return jsonify({"ok": False, "error": "Invalid holo type"}), 400
    item.holo_type = holo
    # Re-fetch price using the new holo type
    price_val, price_src, price_url = fetch_price_ex(item.card_name or "", holo_type=holo, set_name=item.set_name or "", card_number=item.card_number or "")
    if price_val:
        item.market_price = price_val
        item.price_type = price_src or "TCGPlayer"
        if price_url and price_src == "TCGPlayer":
            item.tcgplayer_url = price_url
    db.session.commit()
    return jsonify({"ok": True, "holo_type": holo, "market_price": item.market_price,
                    "price_type": item.price_type,
                    "ebay_search_keyword": f"{item.card_name} {holo} Pokemon card"})

@app.route("/api/inventory/<int:item_id>/favourite", methods=["PATCH"])
@login_required
def api_inventory_favourite(item_id):
    if not current_user.is_premium:
        return jsonify({"error": "Favourites are a PRO feature.", "upgrade": True}), 403
    item = InventoryItem.query.filter_by(id=item_id, user_id=current_user.id).first_or_404()
    item.is_favourite = not bool(item.is_favourite)
    db.session.commit()
    return jsonify({"ok": True, "is_favourite": item.is_favourite})

@app.route("/api/inventory/<int:item_id>/grade", methods=["POST"])
@login_required
def api_inventory_grade(item_id):
    """Grade a card using its stored inventory photos (front + back data URLs)."""
    if not current_user.is_premium:
        return jsonify({"success": False, "error": "AI Grading requires Pro membership."}), 403
    item = InventoryItem.query.filter_by(id=item_id, user_id=current_user.id).first_or_404()
    if not item.front_image_b64 or not item.back_image_b64:
        return jsonify({"success": False, "error": "This card needs both front and back photos to grade."}), 400
    try:
        def _extract_bytes(data_url):
            if data_url and data_url.startswith("data:"):
                header, encoded = data_url.split(",", 1)
                mime = header.split(":")[1].split(";")[0]
                return base64.b64decode(encoded), mime
            return base64.b64decode(data_url), "image/jpeg"
        front_bytes, front_mime = _extract_bytes(item.front_image_b64)
        back_bytes,  back_mime  = _extract_bytes(item.back_image_b64)
        img_hash  = hashlib.sha256(front_bytes).hexdigest()
        img_phash = compute_dhash(front_bytes)
        front_b64 = base64.b64encode(front_bytes).decode()
        back_b64  = base64.b64encode(back_bytes).decode()
        reset_iso = _next_midnight_est_iso()
        # Check cache first — no daily count used
        cached, match_type = find_cached_grade(current_user.id, img_hash, img_phash)
        if cached:
            data = json.loads(cached.result_json)
            grade_score = str(data.get("grade_score") or "")
            item.radar_grade = grade_score
            db.session.commit()
            return jsonify({"success": True, "grade_score": grade_score,
                            "cached": True, "cache_type": match_type, **data})
        # Daily limit
        today_count = _grades_today(current_user.id)
        if today_count >= DAILY_GRADE_LIMIT:
            return jsonify({"success": False, "grade_limit": True,
                "error": f"Daily grade limit reached ({DAILY_GRADE_LIMIT}/day).",
                "grades_remaining": 0, "reset_iso": reset_iso}), 429
        # Per-card limit
        card_key_pre = f"{item.card_name or ''}|{item.set_name or ''}|{item.card_number or ''}".lower().strip()
        hist_pre = CardGradeHistory.query.filter_by(user_id=current_user.id, card_key=card_key_pre).first()
        if hist_pre and hist_pre.grade_count >= CARD_GRADE_MAX:
            return jsonify({"success": False, "card_grade_limit": True,
                "error": f"This card has been graded {CARD_GRADE_MAX} times already."}), 429
        # ── Fast blur pre-screen ──────────────────────────────────────────────
        if _is_blurry_fast(front_bytes) or _is_blurry_fast(back_bytes):
            return jsonify({"success": False, "blurry": True,
                "error": "Image is too blurry to grade. Please retake with better lighting."}), 400

        data = gemini_grade_pair(front_b64, front_mime, back_b64, back_mime)

        if data.get("blurry") or (not data.get("grade_score") and not data.get("card_name")):
            return jsonify({"success": False, "blurry": True,
                "error": "Image is too blurry to grade. Please retake with better lighting."}), 400
        price_val, price_src, price_url = fetch_price_ex(
            data.get("card_name") or item.card_name or "",
            set_name=data.get("set_name") or item.set_name or "",
            card_number=data.get("card_number") or item.card_number or "")
        data["price"] = f"${price_val:.2f}" if price_val else "Unavailable"
        # Update inventory item — save radar_grade, market_price, and price source
        item.radar_grade = str(data.get("grade_score") or "")
        if price_val:
            item.market_price = price_val
            item.price_type = price_src or "TCGPlayer"
            if price_url and price_src == "TCGPlayer":
                item.tcgplayer_url = price_url
        # Cache
        cache_payload = {k: v for k, v in data.items() if k not in ("image_b64", "back_b64")}
        db.session.add(GradeCache(user_id=current_user.id, image_hash=img_hash,
                                   phash=img_phash, result_json=json.dumps(cache_payload)))
        # History
        card_key = f"{data.get('card_name') or item.card_name}|{data.get('set_name') or item.set_name}|{data.get('card_number') or item.card_number}".lower().strip()
        hist = CardGradeHistory.query.filter_by(user_id=current_user.id, card_key=card_key).first()
        if hist:
            hist.grade_count += 1
            hist.last_graded = datetime.datetime.utcnow()
        else:
            hist = CardGradeHistory(user_id=current_user.id, card_key=card_key, grade_count=1)
            db.session.add(hist)
        current_user.total_grades = (current_user.total_grades or 0) + 1
        db.session.add(Scan(user_id=current_user.id, mode="grade",
            card_name=data.get("card_name",""), set_name=data.get("set_name",""),
            card_number=data.get("card_number",""), condition=data.get("condition",""),
            grade_score=data.get("grade_score",""), price=data.get("price","")))
        db.session.commit()
        data["grades_remaining"] = max(0, DAILY_GRADE_LIMIT - (today_count + 1))
        data["reset_iso"] = reset_iso
        return jsonify({"success": True, **data})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/inventory/refresh-prices", methods=["POST"])
@login_required
def api_inventory_refresh_prices():
    """Re-fetch market prices for items missing a price OR missing a tcgplayer_url
    (which means the price came from eBay or pre-TCG-primary era and may be stale)."""
    items = InventoryItem.query.filter_by(user_id=current_user.id).filter(
        db.or_(
            InventoryItem.market_price == None,
            InventoryItem.market_price == 0,
            InventoryItem.tcgplayer_url == None,
            InventoryItem.price_type == "eBay",
            InventoryItem.price_type == None,
        )
    ).all()
    updated = 0
    for item in items:
        if not item.card_name:
            continue
        price_val, price_src, price_url = fetch_price_ex(item.card_name, holo_type=item.holo_type, set_name=item.set_name or "", card_number=item.card_number or "")
        if price_val:
            item.market_price = price_val
            item.price_type = "TCGPlayer"
            item.tcgplayer_url = price_url or None
            updated += 1
        else:
            # TCGPlayer found nothing — clear any stale eBay source marker
            item.price_type = "TCGPlayer"
            item.tcgplayer_url = None
    db.session.commit()
    return jsonify({"ok": True, "updated": updated})

@app.route("/api/inventory/reset-images", methods=["POST"])
@login_required
def api_inventory_reset_images():
    InventoryItem.query.filter_by(user_id=current_user.id).update({"tcg_image_url": None})
    db.session.commit()
    return jsonify({"ok": True})

@app.route("/api/inventory/<int:item_id>", methods=["PATCH"])
@login_required
def api_inventory_update(item_id):
    item = InventoryItem.query.filter_by(id=item_id, user_id=current_user.id).first_or_404()
    d = request.get_json(force=True)
    if "presumed_grade" in d:
        item.presumed_grade = d["presumed_grade"]
    if "front_image_b64" in d:
        item.front_image_b64 = d["front_image_b64"] or None
    if "back_image_b64" in d:
        item.back_image_b64 = d["back_image_b64"] or None
    if "tcg_image_url" in d:
        item.tcg_image_url = d["tcg_image_url"]
    if "tcgplayer_url" in d:
        item.tcgplayer_url = d["tcgplayer_url"] or None
    # Card identity edits — refresh price if set/number changes OR explicit refresh requested
    set_changed = False
    if "card_number" in d:
        item.card_number = (d["card_number"] or "").strip() or None
        set_changed = True
    if "set_name" in d:
        item.set_name = (d["set_name"] or "").strip() or None
        set_changed = True
    if (set_changed or d.get("refresh_price")) and item.card_name:
        price_val, price_src, price_url = fetch_price_ex(item.card_name, holo_type=item.holo_type, set_name=item.set_name or "", card_number=item.card_number or "")
        if price_val:
            item.market_price = price_val
            item.price_type = price_src or "TCGPlayer"
            # Keep tcgplayer_url only when TCGPlayer is source; clear stale eBay URLs
            item.tcgplayer_url = price_url if price_src == "TCGPlayer" else None
    db.session.commit()
    return jsonify({"ok": True, "market_price": item.market_price, "price_type": item.price_type,
                    "tcgplayer_url": item.tcgplayer_url or "",
                    "card_number": item.card_number, "set_name": item.set_name})

# ── Price Check API ───────────────────────────────────────────────────────────
@app.route("/api/price-check")
def api_price_check():
    name      = (request.args.get("name", "") or request.args.get("q", "")).strip()
    set_q     = request.args.get("set", "").strip()
    num_q     = request.args.get("number", "").strip()
    condition = request.args.get("condition", "").strip()

    if not name and not num_q:
        return jsonify({"error": "Please enter a card name to search."}), 400

    try:
        parts = []
        if name:
            safe = name.replace('"', '')
            parts.append(f'name:"{safe}"')

        # Parse number: separate the card number from the optional set total (e.g. "028/078" → num="28", total=78)
        query_num_clean = ""
        query_set_total = None
        if num_q:
            num_parts = num_q.split("/")
            raw_num = num_parts[0].strip().lstrip("0") or num_parts[0].strip()
            query_num_clean = raw_num.lower()
            if len(num_parts) > 1:
                try:
                    query_set_total = int(num_parts[1].strip())
                except ValueError:
                    pass
            parts.append(f'number:{requests.utils.quote(raw_num)}')
        if set_q:
            safe_set = set_q.replace('"', '')
            parts.append(f'set.name:"{safe_set}"')

        query = " ".join(parts)
        url = (
            f"https://api.pokemontcg.io/v2/cards"
            f"?q={requests.utils.quote(query)}"
            f"&pageSize=100&orderBy=-set.releaseDate"
        )
        data = requests.get(url, timeout=25).json()
        all_tiers = [
            "holofoil", "normal", "reverseHolofoil",
            "1stEditionHolofoil", "1stEditionNormal",
            "unlimitedHolofoil", "unlimited"
        ]
        tier_labels = {
            "holofoil": "Holofoil",
            "normal": "Normal",
            "reverseHolofoil": "Reverse Holo",
            "1stEditionHolofoil": "1st Ed. Holo",
            "1stEditionNormal": "1st Ed. Normal",
            "unlimitedHolofoil": "Unlimited Holo",
            "unlimited": "Unlimited",
        }
        cards = []
        ebay_enabled = bool(os.environ.get("EBAY_APP_ID", "") or os.environ.get("EBAY_CLIENT_ID", ""))
        # Use the first card's name/set for an eBay Browse API call (avoids per-card API calls)
        first_card_data = data.get("data", [])
        first_name = name or (first_card_data[0].get("name", "") if first_card_data else "")
        first_set  = set_q or (first_card_data[0].get("set", {}).get("name", "") if first_card_data else "")
        ebay_listings_bulk = fetch_ebay_browse_listings(first_name, first_set, condition, limit=10) if ebay_enabled and first_name else []
        ebay_prices_bulk   = [l["price"] for l in ebay_listings_bulk if l.get("price", 0) > 0.5]
        ebay_median_bulk   = compute_median(ebay_prices_bulk)
        for c in first_card_data:
            tcg = c.get("tcgplayer", {}).get("prices", {})
            prices = {}
            tcg_market_vals = []
            for tier in all_tiers:
                if tier in tcg and tcg[tier].get("market"):
                    mv = tcg[tier]['market']
                    prices[tier_labels[tier]] = f"{mv:.2f}"
                    tcg_market_vals.append(mv)
            images = c.get("images", {})
            set_info = c.get("set", {})
            card_name = c.get("name", "")
            set_name = set_info.get("name", "")
            set_total = set_info.get("total", 0)
            all_market = tcg_market_vals + ebay_prices_bulk
            median = compute_median(all_market)
            median_str = f"${median:.2f}" if median else None
            cards.append({
                "name":      card_name,
                "set":       set_name,
                "series":    set_info.get("series", ""),
                "number":    c.get("number", ""),
                "set_total": set_total,
                "rarity":    c.get("rarity", ""),
                "prices":    prices,
                "image":     images.get("small", ""),
                "tcgplayer_url": c.get("tcgplayer", {}).get("url", ""),
                "median_price": median_str,
                "ebay_median": f"${ebay_median_bulk:.2f}" if ebay_median_bulk else None,
                "ebay_enabled": ebay_enabled,
            })

        # Sort: exact number+set-total match first, then by release date (already ordered by API)
        if query_set_total is not None:
            def _exact_first(card):
                card_num = card["number"].lstrip("0").lower() or card["number"].lower()
                num_match = card_num == query_num_clean
                total_match = card["set_total"] == query_set_total
                # 0 = perfect match, 1 = number matches but wrong set size, 2 = everything else
                if num_match and total_match:
                    return 0
                if num_match:
                    return 1
                return 2
            cards.sort(key=_exact_first)

        ebay_listings = fetch_ebay_browse_listings(name or (cards[0]["name"] if cards else ""), set_q, condition, limit=5) if name or cards else []
        return jsonify({"cards": cards, "total": len(cards), "ebay_enabled": ebay_enabled,
                        "ebay_listings": ebay_listings, "condition": condition})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── Radar API ─────────────────────────────────────────────────────────────────
def _parse_radar_query(raw):
    """Parse 'Charizard RC5/RC32' or 'Charizard 109/094' into (name, number).
    The NUMBER/TOTAL pattern at the end of the string is split off; the number
    before the slash becomes the card number filter, everything else is the name.
    """
    import re
    m = re.search(r'\s+([A-Za-z0-9]+)/([A-Za-z0-9]+)\s*$', raw)
    if m:
        card_name   = raw[:m.start()].strip()
        card_number = m.group(1).lstrip('0') or m.group(1)
        return card_name, card_number
    return raw.strip(), None

@app.route("/api/radar")
@login_required
def api_radar():
    if not current_user.is_premium:
        return jsonify({"error": "premium_required"}), 403
    raw_q     = request.args.get("q", "").strip()
    set_q     = request.args.get("set", "").strip()
    condition = request.args.get("condition", "").strip()
    psa       = request.args.get("psa", "") == "1"
    if not raw_q:
        return jsonify({"error": "Please enter a card name."}), 400
    name, number = _parse_radar_query(raw_q)
    try:
        # TCGPlayer prices via Pokemon TCG API
        parts = [f'name:"{name.replace(chr(34),"")}"']
        if number:
            parts.append(f'number:{number}')
        if set_q:
            parts.append(f'set.name:"{set_q.replace(chr(34),"")}"')
        query = " ".join(parts)
        url = f"https://api.pokemontcg.io/v2/cards?q={requests.utils.quote(query)}&pageSize=20&orderBy=-set.releaseDate"
        tcg_data = requests.get(url, timeout=20).json()
        tcg_results = []
        # Only use the single best match (first result = most recent / most relevant card)
        best = tcg_data.get("data", [None])[0]
        if best:
            c = best
            tcg = c.get("tcgplayer", {}).get("prices", {})
            tcg_url = c.get("tcgplayer", {}).get("url", "")
            set_info = c.get("set", {})
            img = c.get("images", {}).get("small", "")
            for tier, label in [("holofoil","Holofoil"),("normal","Normal"),("reverseHolofoil","Reverse Holo"),
                                 ("1stEditionHolofoil","1st Ed. Holo"),("1stEditionNormal","1st Ed. Normal"),
                                 ("unlimitedHolofoil","Unlimited Holo")]:
                if tier in tcg:
                    low = tcg[tier].get("low")
                    market = tcg[tier].get("market")
                    if low:
                        tcg_results.append({
                            "title": f"{c.get('name','')} — {label} ({set_info.get('name','')})",
                            "price": round(low, 2),
                            "market": round(market, 2) if market else None,
                            "shipping": 0,
                            "total": round(low, 2),
                            "url": tcg_url,
                            "image": img,
                            "source": "TCGPlayer",
                            "condition": "Near Mint",
                        })
        # eBay + ETBF in parallel — fetch generously so eBay listings aren't squeezed out
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_ebay = ex.submit(fetch_ebay_browse_listings, name, set_q, condition, 30, psa)
            f_etbf = ex.submit(fetch_etbf_listings, name, number or "", 5 if not number else 10)
            ebay_results = f_ebay.result()
            etbf_results = f_etbf.result()
        # Convert ETBF CAD prices → USD
        for r in etbf_results:
            r["price"] = round(r.get("price", 0) * CAD_USD_RATE, 2)
            r["total"] = round(r.get("total", 0) * CAD_USD_RATE, 2)
            r["source"] = "ETBF"
            r["currency"] = "USD"
            r.pop("currency_orig", None)
        for r in ebay_results:
            r["currency"] = "USD"
        for r in tcg_results:
            r["currency"] = "USD"
        # Combine and sort by total price — no arbitrary cap so eBay listings show fully
        all_results = tcg_results + ebay_results + etbf_results
        all_results.sort(key=lambda x: x["total"])
        ebay_enabled = bool(os.environ.get("EBAY_CLIENT_ID") or os.environ.get("EBAY_APP_ID"))
        return jsonify({"results": all_results, "ebay_enabled": ebay_enabled, "total": len(all_results)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── Pages ─────────────────────────────────────────────────────────────────────
@app.route("/")
def landing():
    if current_user.is_authenticated:
        return redirect("/app")
    return render_template("landing.html")

@app.route("/pricing")
def pricing(): return render_template("pricing.html")

@app.route("/ai-grading")
def ai_grading():
    if current_user.is_authenticated:
        return redirect("/app")
    return render_template("ai_grading.html")

@app.route("/listing-generator")
def listing_generator():
    if current_user.is_authenticated:
        return redirect("/app")
    return render_template("listing_generator.html")

@app.route("/price-check")
def price_check():
    return render_template("price_check.html")

@app.route("/login")
def login_page():
    if current_user.is_authenticated:
        return redirect("/app")
    return render_template("auth.html", mode="login")

@app.route("/signup")
def signup_page():
    if current_user.is_authenticated:
        return redirect("/app")
    return render_template("auth.html", mode="signup")

@app.route("/app")
@login_required
def app_page(): return render_template("app.html")

@app.route("/marketplace")
def marketplace():
    if current_user.is_authenticated:
        return redirect("/app")
    return render_template("marketplace.html")

@app.route("/radar-preview")
def radar_preview():
    if current_user.is_authenticated:
        return redirect("/radar")
    return render_template("radar_preview.html")

@app.route("/radar")
@login_required
def radar(): return render_template("radar.html")

@app.route("/inventory")
@login_required
def inventory_page():
    return render_template("inventory.html")

@app.route("/collection/<account_number>")
def public_collection(account_number):
    user = User.query.filter_by(account_number=account_number).first_or_404()
    items = InventoryItem.query.filter_by(user_id=user.id).order_by(InventoryItem.added_at.desc()).all()
    grade_history = CardGradeHistory.query.filter_by(user_id=user.id).all()
    grade_lookup = {h.card_key: h.grade_count for h in grade_history}
    def pub_card_key(i):
        return f"{i.card_name or ''}|{i.set_name or ''}|{i.card_number or ''}".lower().strip()
    def _pub_dict(i):
        cond_label = grade_to_condition_label(i.radar_grade) if i.radar_grade else None
        est_value = None
        if i.market_price and cond_label:
            est_value = round(i.market_price * _CONDITION_MULTIPLIERS.get(cond_label, 1.0), 2)
        return {
            "card_name": i.card_name, "set_name": i.set_name,
            "card_number": i.card_number, "rarity": i.rarity,
            "tcg_image_url": i.tcg_image_url, "market_price": i.market_price,
            "price_type": i.price_type, "tcgplayer_url": i.tcgplayer_url or "",
            "presumed_grade": i.presumed_grade or "",
            "radar_grade": i.radar_grade or "", "added_at": i.added_at.strftime("%b %d, %Y"),
            "front_image_b64": i.front_image_b64 or "", "back_image_b64": i.back_image_b64 or "",
            "grade_count": grade_lookup.get(pub_card_key(i), 0),
            "condition_label": cond_label or "", "estimated_value": est_value,
        }
    items_data = [_pub_dict(i) for i in items]
    owner = user.name or ("Collector #" + account_number)
    return render_template("inventory_public.html", items=items_data, owner=owner,
        total_value=sum(i.market_price or 0 for i in items),
        total_grades=sum(1 for i in items if i.radar_grade))

@app.route("/payment")
@login_required
def payment_page():
    return render_template("payment.html")

@app.route("/cr-admin-accounts")
@login_required
def admin_accounts():
    if current_user.email.lower() not in PREMIUM_EMAILS:
        return "Unauthorized", 403
    users = User.query.order_by(User.created_at.desc()).all()
    return render_template("admin_accounts.html", users=users, now=datetime.datetime.utcnow())

@app.route("/cr-admin-set-premium", methods=["POST"])
@login_required
def admin_set_premium():
    """Admin endpoint to set or remove premium for any account."""
    if current_user.email.lower() not in PREMIUM_EMAILS:
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    d = request.get_json(force=True)
    lookup = (d.get("email") or d.get("account_number") or "").strip().lower()
    days = d.get("days")
    if days is not None:
        try: days = int(days)
        except: return jsonify({"ok": False, "error": "days must be a number"}), 400
    if not lookup:
        return jsonify({"ok": False, "error": "Email or account number required"}), 400
    user = (User.query.filter(db.func.lower(User.email) == lookup).first() or
            User.query.filter(db.func.lower(User.account_number) == lookup).first())
    if not user:
        return jsonify({"ok": False, "error": "User not found"}), 404
    now = datetime.datetime.utcnow()
    if days is None or days <= 0:
        user.is_premium = False
        user.premium_expires_at = None
    else:
        user.is_premium = True
        user.premium_expires_at = now + datetime.timedelta(days=days)
        if not user.premium_activated_at:
            user.premium_activated_at = now
    db.session.commit()
    exp = user.premium_expires_at
    action_label = "granted" if (days and days > 0) else "revoked"
    return jsonify({
        "success": True,
        "message": f"PRO {action_label} for {user.email}",
        "email": user.email,
        "account_number": user.account_number or "—",
        "is_premium": user.is_premium,
        "premium_expires_at": exp.isoformat() if exp else None,
        "days_set": days,
    })

# ── Background price refresh ───────────────────────────────────────────────────
import threading as _threading, time as _time

def _run_price_refresh():
    """Refresh ALL inventory prices in the background every 6 hours."""
    _time.sleep(60)  # Initial delay — let the server warm up first
    while True:
        try:
            with app.app_context():
                items = InventoryItem.query.filter(
                    InventoryItem.card_name != None,
                    InventoryItem.card_name != ""
                ).all()
                updated = 0
                for item in items:
                    try:
                        price_val, price_src, price_url = fetch_price_ex(
                            item.card_name,
                            holo_type=item.holo_type,
                            set_name=item.set_name or "",
                            card_number=item.card_number or "")
                        if price_val:
                            item.market_price = price_val
                            item.price_type = price_src or "TCGPlayer"
                            if price_url and price_src == "TCGPlayer":
                                item.tcgplayer_url = price_url
                            updated += 1
                    except Exception:
                        continue
                if updated:
                    db.session.commit()
        except Exception:
            pass
        _time.sleep(6 * 3600)  # Sleep 6 hours between full refreshes

# Only start the thread in the main process (not the reloader's watcher process)
if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not app.debug:
    _bg_price_thread = _threading.Thread(target=_run_price_refresh, daemon=True)
    _bg_price_thread.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
