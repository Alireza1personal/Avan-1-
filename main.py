#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""

API:
  POST {NEWAY_API_URL}/admin/mother-properties
  Header: X-Bot-Token: nwb_...
  Bot → status=pending, category=new, listingSource=telegram
"""

from __future__ import annotations

import os
import re
import random
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from telegram import Bot

import config
from location_resolver import LocationResolver, norm_nb

load_dotenv()

# ── Telegram (اجباری) ────────────────────────────────────────────────
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = (os.getenv("CHAT_ID") or "").strip()
TOPIC_SELL = (os.getenv("TOPIC_SELL") or "").strip()
TOPIC_RENT = (os.getenv("TOPIC_RENT") or "").strip()

if not BOT_TOKEN:
    raise ValueError("TELEGRAM_BOT_TOKEN تنظیم نشده است!")
if not CHAT_ID:
    raise ValueError("CHAT_ID گروه تنظیم نشده است!")
if not TOPIC_SELL or not TOPIC_RENT:
    raise ValueError("TOPIC_SELL و TOPIC_RENT باید تنظیم شوند!")

TOPIC_SELL_ID = int(TOPIC_SELL)
TOPIC_RENT_ID = int(TOPIC_RENT)

# ── Neway panel (اختیاری؛ بدون این فقط تلگرام) ─────────────────────────
NEWAY_API_URL = (os.getenv("NEWAY_API_URL") or "").rstrip("/")
NEWAY_BOT_TOKEN = (os.getenv("NEWAY_BOT_TOKEN") or "").strip()
PANEL_ENABLED = bool(NEWAY_API_URL and NEWAY_BOT_TOKEN)
# نگاشت پویا (متن خام → placeId) + درخت مکان‌ها؛ فقط در حافظه، config.* دست‌نخورده
MAPPER = LocationResolver(NEWAY_API_URL, NEWAY_BOT_TOKEN, os.getenv("NEWAY_MAPPINGS_PATH") or "/locations/mappings")

SELL_CATEGORIES = {"apartment-sell", "house-villa-sell"}
RENT_CATEGORIES = {"apartment-rent", "house-villa-rent"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
    "Origin": "https://divar.ir",
    "Referer": "https://divar.ir/s/mashhad",
    "Content-Type": "application/json",
}

DATA_DIR = Path("data")
LAST_RUN_FILE = DATA_DIR / "last_run.txt"
SEEN_FILE = DATA_DIR / "seen_tokens.txt"
MAX_PAGES = 15
MAX_SEEN_KEEP = 8000

_DROP_COUNTS: dict[str, int] = {}


def _drop(token: str, reason: str, **extra) -> None:
    """Record a filtered-out candidate with a short reason (no full payloads)."""
    _DROP_COUNTS[reason] = _DROP_COUNTS.get(reason, 0) + 1
    bits = [f"[DROP] {token} {reason}"]
    for k, v in extra.items():
        if v is not None and v != "":
            bits.append(f"{k}={v!r}")
    print("  " + " ".join(bits))


def matched_keyword(text: str, keywords) -> str | None:
    """Return the first keyword that appears in text (folded), or None."""
    t = fold_fa(text)
    for k in keywords:
        fk = fold_fa(k)
        if fk and fk in t:
            return k
    return None

def all_matched_keywords(text: str, keywords) -> list:
    """Return every keyword that appears in text (folded), in list order."""
    t = fold_fa(text)
    out = []
    for k in keywords:
        fk = fold_fa(k)
        if fk and fk in t:
            out.append(k)
    return out


def has_owner_declaration(text: str) -> bool:
    t = fold_fa(text)
    for p in getattr(config, "OWNER_PHRASES", []):
        if fold_fa(p) and fold_fa(p) in t:
            return True
    return False


def has_anti_contact_phrase(text: str) -> bool:
    t = fold_fa(text)
    for p in getattr(config, "ANTI_CONTACT_PHRASES", []):
        if fold_fa(p) and fold_fa(p) in t:
            return True
    return False


def agency_keyword_decision(text: str) -> tuple[bool, str | None]:
    """Return (should_drop, keyword).

    Strict agency filter with a narrow owner+anti-contact exemption:
    drop unless matched agency terms are limited to AGENCY_EXEMPT_TOKENS,
    owner declaration is present, anti-contact phrasing is present,
    and no veto/agent/colleague terms appear.
    """
    hits = all_matched_keywords(text, config.AGENCY_KEYWORDS)
    if not hits:
        return False, None
    veto = matched_keyword(text, getattr(config, "AGENCY_VETO_KEYWORDS", []))
    if veto:
        return True, veto
    exempt = set(getattr(config, "AGENCY_EXEMPT_TOKENS", ["املاک", "مشاور", "همکاری"]))
    non_exempt = [h for h in hits if h not in exempt]
    if non_exempt:
        return True, non_exempt[0]
    if has_owner_declaration(text) and has_anti_contact_phrase(text):
        return False, None
    return True, hits[0]


def list_text_should_skip(text: str) -> tuple[bool, str, str | None]:
    """List-stage filter. Returns (skip, reason, keyword)."""
    drop, kw = agency_keyword_decision(text)
    if drop:
        return True, "agency_keyword", kw
    kw = matched_keyword(text, config.SEEKER_KEYWORDS)
    if kw:
        return True, "seeker_keyword", kw
    kw = matched_keyword(text, config.ROOMMATE_KEYWORDS)
    if kw:
        return True, "roommate_keyword", kw
    # Extra list-only phrases already covered by AGENCY/SEEKER/ROOMMATE for most cases;
    # still scan full LIST_SKIP but re-apply agency exemption for agency-sourced hits.
    kw = matched_keyword(text, config.LIST_SKIP_KEYWORDS)
    if kw:
        if kw in config.AGENCY_KEYWORDS or kw in getattr(config, "AGENCY_VETO_KEYWORDS", []):
            drop2, kw2 = agency_keyword_decision(text)
            if drop2:
                return True, "list_skip_keyword", kw2 or kw
            # exempted agency phrasing — do not skip
        elif kw in config.SEEKER_KEYWORDS:
            return True, "seeker_keyword", kw
        elif kw in config.ROOMMATE_KEYWORDS:
            return True, "roommate_keyword", kw
        else:
            return True, "list_skip_keyword", kw
    return False, "", None



def pagination_cursor(data: dict):
    """Safely read last_post_date for the next page (new path under pagination.data)."""
    if not isinstance(data, dict):
        return None
    if data.get("last_post_date") is not None:
        return data.get("last_post_date")
    pag = data.get("pagination")
    if isinstance(pag, dict):
        if pag.get("last_post_date") is not None:
            return pag.get("last_post_date")
        d = pag.get("data")
        if isinstance(d, dict) and d.get("last_post_date") is not None:
            return d.get("last_post_date")
    return None


# ── persistence ───────────────────────────────────────────────────────

def ensure_data_dir() -> None:
    DATA_DIR.mkdir(exist_ok=True)


def load_last_run() -> datetime:
    ensure_data_dir()
    if LAST_RUN_FILE.exists():
        try:
            return datetime.fromisoformat(LAST_RUN_FILE.read_text(encoding="utf-8").strip())
        except Exception:
            pass
    return datetime.now(timezone.utc) - timedelta(hours=2)


def save_last_run(dt: datetime) -> None:
    ensure_data_dir()
    LAST_RUN_FILE.write_text(dt.isoformat(), encoding="utf-8")


def load_seen() -> set:
    ensure_data_dir()
    if not SEEN_FILE.exists():
        return set()
    try:
        tokens = [ln.strip() for ln in SEEN_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if len(tokens) > MAX_SEEN_KEEP:
            tokens = tokens[-MAX_SEEN_KEEP:]
        return set(tokens)
    except Exception:
        return set()


def save_seen(seen: set) -> None:
    ensure_data_dir()
    items = list(seen)
    if len(items) > MAX_SEEN_KEEP:
        items = items[-MAX_SEEN_KEEP:]
    SEEN_FILE.write_text("\n".join(items) + "\n", encoding="utf-8")


def get_topic_id(category: str) -> int:
    return TOPIC_SELL_ID if category in SELL_CATEGORIES else TOPIC_RENT_ID


# ── text helpers ──────────────────────────────────────────────────────

def fold_fa(s: str) -> str:
    if not s:
        return ""
    s = str(s).replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"\s+", " ", s).strip().lower()


def contains_any(text: str, keywords) -> bool:
    t = fold_fa(text)
    return any(fold_fa(k) in t for k in keywords)


def parse_int_fa(raw):
    if raw is None:
        return None
    s = str(raw)
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    s = s.translate(trans).replace(",", "").replace("٬", "").replace("،", "")
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def parse_price_toman(raw):
    return parse_int_fa(raw)


# ── Divar ─────────────────────────────────────────────────────────────

def _jittered_sleep(base_seconds: float) -> None:
    """Sleep base_seconds * uniform(0.7, 1.4) to avoid predictable cadence."""
    import time
    time.sleep(base_seconds * random.uniform(0.7, 1.4))


def _divar_request(method: str, url: str, headers: dict | None = None, **kwargs) -> "requests.Response | None":
    """
    Single Divar HTTP call with one retry on 429/503.
    Back-off: 30–60 s jittered sleep before the single retry.
    Returns the Response on success, None on failure.
    """
    timeout = kwargs.pop("timeout", 25)
    hdrs = headers if headers is not None else HEADERS
    for attempt in range(2):
        try:
            resp = requests.request(method, url, headers=hdrs, timeout=timeout, **kwargs)
            if resp.status_code in (429, 503) and attempt == 0:
                wait = 30 + random.uniform(0, 30)  # 30–60 s
                print(f"[WARN] Divar {resp.status_code} — back-off {wait:.0f}s then retry once")
                import time
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp
        except Exception as e:
            if attempt == 0:
                # network blip / timeout — one quick retry after short jitter
                _jittered_sleep(2)
                continue
            print(f"[ERROR] Divar request failed ({method} {url}): {e}")
            return None
    return None


def search_divar(category: str, page: int = 1, last_post_date=None) -> dict:
    url = "https://api.divar.ir/v8/postlist/w/search"
    payload = {
        "city_ids": [config.CITY_ID],
        "pagination_data": {
            "@type": "type.googleapis.com/post_list.PaginationData",
            "page": page,
            "layer_page": page,
        },
        "search_data": {
            "form_data": {
                "data": {
                    "category": {"str": {"value": category}},
                }
            }
        },
    }
    if last_post_date is not None:
        payload["pagination_data"] = {
            "@type": "type.googleapis.com/post_list.PaginationData",
            "last_post_date": last_post_date,
            "page": page,
            "layer_page": page,
        }
    resp = _divar_request("POST", url, json=payload, timeout=25)
    if resp is None:
        print(f"[ERROR] Search failed for {category} page {page}")
        return {}
    try:
        return resp.json()
    except Exception as e:
        print(f"[ERROR] Search JSON parse failed for {category} page {page}: {e}")
        return {}


def is_excluded_district(district: str) -> bool:
    """فردوسی و هر برچسبی که خودش را در لیست حذف‌شده‌ها دارد، هرگز اسکرپ نمی‌شود."""
    d = fold_fa(district)
    if not d:
        return False
    for raw in config.EXCLUDED_DISTRICTS:
        ex = fold_fa(raw)
        if ex and (ex == d or ex in d):
            return True
    return False


def district_wanted(district: str) -> bool:
    """محلهٔ دیوار جزو منطقه ۱ یا ۱۰ است؟ (TARGET_DISTRICTS پنل + نگاشت پویا)"""
    if is_excluded_district(district):
        return False
    if MAPPER.knows_raw(district):
        return True
    fd = fold_fa(district)
    nd = norm_nb(district)
    if not fd and not nd:
        return False
    for t in config.TARGET_DISTRICTS:
        ft = fold_fa(t)
        if ft and ft in fd:
            return True
        nt = norm_nb(t)
        if nd and nt and nd == nt:
            return True
    return False


def canon_region(region: str) -> str:
    """«10» / «منطقه ۱۰» / «۱» → رقم فارسی بدون پیشوند."""
    r = fold_fa(region).replace("منطقه", "").strip()
    r = r.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return r


def extract_candidates(data: dict, category: str, cat_label: str) -> list:
    results = []
    for w in data.get("list_widgets", []):
        if w.get("widget_type") != "POST_ROW":
            continue
        d = w.get("data") or {}
        payload = ((d.get("action") or {}).get("payload") or {})
        token = payload.get("token")
        if not token:
            continue
        web_info = payload.get("web_info") or {}
        district = web_info.get("district_persian") or ""
        title = web_info.get("title") or d.get("title") or ""
        list_text = " ".join([
            str(title or ""),
            str(d.get("top_description_text") or ""),
            str(d.get("middle_description_text") or ""),
            str(d.get("bottom_description_text") or ""),
            str(web_info.get("title") or ""),
        ])
        skip, skip_reason, skip_kw = list_text_should_skip(list_text)
        if skip:
            _drop(token, f"list_{skip_reason}", keyword=skip_kw)
            continue
        if is_excluded_district(district):
            continue
        if district_wanted(district):
            results.append({
                "token": token,
                "district": district,
                "title": title,
                "category": category,
                "catLabel": cat_label,
            })
    return results


def fetch_post_details(token: str) -> dict:
    url = f"https://api.divar.ir/v8/posts-v2/web/{token}"
    headers = {**HEADERS, "Referer": f"https://divar.ir/v/{token}"}
    resp = _divar_request("GET", url, headers=headers, timeout=15)
    if resp is None:
        print(f"[ERROR] Details failed for {token}")
        return {}
    try:
        return resp.json()
    except Exception as e:
        print(f"[ERROR] Details JSON parse failed for {token}: {e}")
        return {}


def extract_rows_and_desc(details: dict):
    """ردیف‌های عنوان/مقدار، امکانات بولی (آسانسور و …) و متن توضیحات.

    دیوار امکانات را گاهی به‌صورت value=«دارد/ندارد» می‌فرستد و گاهی
    به‌صورت آیتم Feature با available=true/false. هر دو خوانده می‌شود.
    """
    rows: dict[str, str] = {}
    features: dict[str, bool] = {}
    descs: list[str] = []

    def add_row(title, value):
        if not isinstance(title, str):
            return
        title = title.strip()
        if not title or len(title) > 80 or isinstance(value, (dict, list)) or value is None:
            return
        val = str(value).strip()
        if not val:
            return
        prev = rows.get(title)
        if prev is None:
            rows[title] = val
            return
        # Prefer a later numeric value when the first capture was non-numeric text
        # (e.g. conversion note then a real amount for the same title).
        if parse_int_fa(prev) is None and parse_int_fa(val) is not None:
            rows[title] = val

    def add_feature(title, available):
        if not isinstance(title, str):
            return
        title = title.strip()
        if not title:
            return
        if isinstance(available, bool):
            features[title] = available
        elif available in (0, 1):
            features[title] = bool(available)

    def walk(obj, feature_ctx=False):
        if isinstance(obj, list):
            for it in obj:
                walk(it, feature_ctx)
            return
        if not isinstance(obj, dict):
            return
        wtype = str(obj.get("widget_type") or "")
        dtype = str(obj.get("@type") or "")
        here_feature = feature_ctx or ("FEATURE" in wtype.upper()) or ("Feature" in dtype)
        if dtype.endswith("DescriptionRowData") and obj.get("text"):
            descs.append(str(obj["text"]))
        title = obj.get("title")
        if title and "value" in obj:
            add_row(title, obj.get("value"))
        if title and "available" in obj:
            add_feature(title, obj.get("available"))
        elif here_feature and isinstance(title, str) and title.strip() and "value" not in obj:
            features.setdefault(title.strip(), True)
        for k, v in obj.items():
            if k in ("action", "webengage", "image", "icon", "image_url", "button"):
                continue
            if isinstance(v, (dict, list)):
                walk(v, here_feature)

    for section in details.get("sections") or []:
        walk(section)
    desc = "\n".join(dict.fromkeys(d.strip() for d in descs if d and d.strip()))
    return rows, features, desc


def pick_row(rows: dict, *keys, exclude=()):
    folded = {fold_fa(k): v for k, v in rows.items()}
    blocked = tuple(fold_fa(e) for e in exclude if e)

    def skip(rk: str) -> bool:
        return any(b and b in rk for b in blocked)

    for k in keys:
        fk = fold_fa(k)
        if fk in folded and not skip(fk):
            return folded[fk]
    for k in keys:
        fk = fold_fa(k)
        for rk, rv in folded.items():
            if skip(rk):
                continue
            if fk in rk or rk in fk:
                return rv
    return None


def _row_title_blocked(title_folded: str, blocked_subs) -> bool:
    return any(b and b in title_folded for b in blocked_subs)


def pick_amount_row(rows: dict, keys: list, *, title_exclude_subs=()) -> str | None:
    """Pick a row value for deposit/rent.

    - Prefer exact folded title matches in key order, then substring matches.
    - Skip conversion labels and excluded title substrings (شرایط/قانون/مستاجر).
    """
    if not rows:
        return None
    folded = {fold_fa(k): v for k, v in rows.items()}
    excl = tuple(fold_fa(x) for x in title_exclude_subs if x)
    conv = tuple(fold_fa(x) for x in ("قابل تبدیل", "افزونه تبدیل", "تبدیل", "افزونه تبدیل مبلغ"))

    def bad_title(rk: str) -> bool:
        if any(c and (c == rk or c in rk) for c in conv):
            # pure conversion titles are never amount sources
            if rk in conv or any(rk == c for c in conv):
                return True
            if rk in ("قابل تبدیل", "افزونه تبدیل مبلغ", "افزونه تبدیل", "تبدیل") or any(
                fold_fa(x) == rk for x in ("قابل تبدیل", "افزونه تبدیل مبلغ", "افزونه تبدیل", "تبدیل")
            ):
                return True
        return _row_title_blocked(rk, excl)

    # exact title match in key order
    for k in keys:
        fk = fold_fa(k)
        if fk in folded and not bad_title(fk):
            return folded[fk]
    # substring match in key order (longer keys already first in caller lists)
    for k in keys:
        fk = fold_fa(k)
        for rk, rv in folded.items():
            if bad_title(rk):
                continue
            if fk in rk or rk in fk:
                return rv
    return None


def extract_deposit_and_rent(rows: dict) -> tuple:
    """Return (deposit_price, monthly_rent) for rent listings; None when unparsed."""
    deposit_keys = ["مبلغ ودیعه", "ودیعه", "رهن کامل", "رهن", "پیش‌پرداخت", "پیش پرداخت"]
    rent_keys = ["اجاره ماهانه", "اجارهٔ ماهانه", "مبلغ اجاره", "اجاره"]
    # Bare «اجاره» must not bind «شرایط اجاره» / «قانون» / «مستاجر»
    rent_exclude = ("شرایط", "قانون", "مستاجر")
    dep_raw = pick_amount_row(rows, deposit_keys)
    rent_raw = pick_amount_row(rows, rent_keys, title_exclude_subs=rent_exclude)
    # Skip values that are pure conversion / non-numeric text
    def clean_amount(raw):
        if raw is None:
            return None
        s = fold_fa(str(raw))
        if any(c in s for c in ("قابل تبدیل", "افزونه تبدیل")) and parse_int_fa(raw) is None:
            return None
        return parse_price_toman(raw)

    price = clean_amount(dep_raw)
    rent_price = clean_amount(rent_raw)
    if price is None and rent_price is None:
        fallback = pick_amount_row(rows, ["قیمت", "مبلغ"], title_exclude_subs=rent_exclude)
        price = clean_amount(fallback)
    return price, rent_price


# ── نگاشت مطابق createSchema پنل مادر ─────────────────────────────────
# DEAL_TYPES:     رهن و اجاره | خرید و فروش | پیش‌فروش | مشارکت
# PROPERTY_TYPES: آپارتمان | ویلایی | ویلا (باغ) | تجاری | اداری
# DIRECTIONS:     شمالی | جنوبی | دونبش | سه‌نبش | دوممر | شرقی‌غربی
# DOC_STATUS:     ready | inprogress | promissory
# AMENITIES:      elevator | parking | terrace | storage
# فقط مقدار true تیک می‌خورد؛ «ندارد» عمداً ارسال نمی‌شود (چک‌باکس خالی می‌ماند).
# Location resolution is handled exclusively by LocationResolver (location_resolver.py).

_AMENITY_SPECS = (
    ("elevator", ("آسانسور", "اسانسور")),
    ("parking", ("پارکینگ", "پارکنگ")),
    ("terrace", ("تراس", "بالکن", "بالکون")),
    ("storage", ("انباری",)),
)
_AMENITY_FA = {
    "elevator": "آسانسور",
    "parking": "پارکینگ",
    "terrace": "تراس/بالکن",
    "storage": "انباری",
}
_NUM_WORDS = (
    ("ده", 10), ("نه", 9), ("هشت", 8), ("هفت", 7), ("شش", 6), ("شیش", 6),
    ("پنج", 5), ("چهار", 4), ("سه", 3), ("دو", 2), ("یک", 1), ("یه", 1), ("تک", 1),
)


def _ascii_digits(s: str) -> str:
    return str(s).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))


def _title_is_amenity(title: str, keywords) -> bool:
    ft = fold_fa(title)
    return any(fold_fa(k) == ft or fold_fa(k) in ft for k in keywords)


def interpret_amenity_value(val) -> bool | None:
    """True = دارد، False = ندارد، None = نامشخص."""
    if isinstance(val, bool):
        return val
    if val is None:
        return None
    s = fold_fa(str(val))
    if not s or s in ("-", "—", "نامشخص", "نامعلوم"):
        return None
    if any(n in s for n in ("ندارد", "نداره", "نیست", "فاقد", "بدون", "خیر", "false", "no")):
        return False
    if any(p in s for p in ("دارد", "داره", "هست", "بله", "true", "yes", "✓", "✔")):
        return True
    n = parse_int_fa(s)
    if n is not None:
        return n > 0
    return None


def _amenity_mentioned_positive(text: str, keyword: str) -> bool:
    """ذکرِ بدون نفی. «آسانسور ندارد» / «بدون پارکینگ» / «نزدیک انباری» مثبت نیست."""
    t = fold_fa(text)
    fk = fold_fa(keyword)
    if not fk:
        return False
    start = 0
    while True:
        i = t.find(fk, start)
        if i < 0:
            return False
        before = t[max(0, i - 18):i]
        after = t[i + len(fk): i + len(fk) + 22]
        start = i + len(fk)
        before_s = before.rstrip()
        after_s = after.lstrip(" \t:：\\-–=،,.|/")
        if any(before_s.endswith(n) for n in ("بدون", "فاقد", "عدم", "نداشتن")):
            continue
        if "نزدیک" in before or "مجاور" in before:
            continue
        if any(after_s.startswith(n) for n in ("ندارد", "نداره", "نداشت", "نیست", "نمی باشد", "نمیباشد", "نبود")):
            continue
        return True


def map_amenities(rows: dict, features: dict, desc: str, title: str):
    found: dict[str, bool] = {}
    decided: set[str] = set()

    for raw_title, avail in features.items():
        for key, kws in _AMENITY_SPECS:
            if key in decided:
                continue
            if _title_is_amenity(raw_title, kws):
                decided.add(key)
                if avail:
                    found[key] = True

    for raw_title, val in rows.items():
        for key, kws in _AMENITY_SPECS:
            if key in decided:
                continue
            if not _title_is_amenity(raw_title, kws):
                continue
            flag = interpret_amenity_value(val)
            if flag is None:
                continue
            decided.add(key)
            if flag:
                found[key] = True

    blob_parts = [title or "", desc or ""]
    for raw_title, val in rows.items():
        blob_parts.append(f"{raw_title}: {val}")
    blob = "\n".join(blob_parts)
    for key, kws in _AMENITY_SPECS:
        if key in decided:
            continue
        if any(_amenity_mentioned_positive(blob, k) for k in kws):
            found[key] = True

    ordered = {k: True for k, _kws in _AMENITY_SPECS if found.get(k)}
    return ordered or None


def _number_word(token: str):
    t = fold_fa(token)
    for w, v in _NUM_WORDS:
        if t == w:
            return v
    return None


def map_units_per_floor(rows: dict, desc: str = "", title: str = ""):
    raw = pick_row(
        rows,
        "تعداد واحد در طبقه",
        "تعداد واحد هر طبقه",
        "تعداد واحد در هر طبقه",
        "واحد در طبقه",
        "واحد هر طبقه",
        "واحد در هر طبقه",
    )
    if raw:
        n = parse_int_fa(raw)
        if n and 0 < n <= 40:
            return n
        head = fold_fa(raw).split(" ")[0] if fold_fa(raw) else ""
        word = _number_word(head)
        if word:
            return word

    blob = fold_fa(f"{title}\n{desc}")
    blob_d = _ascii_digits(blob)
    for pat in (
        r"(\d+)\s*واحد\s*(?:در|هر)\s*طبقه",
        r"واحد\s*(?:در|هر)\s*طبقه\s*[:：]?\s*(\d+)",
        r"تعداد\s*واحد\s*(?:در|هر)\s*طبقه\s*[:：]?\s*(\d+)",
        r"هر\s*طبقه\s*(\d+)\s*واحد",
        r"در\s*هر\s*طبقه\s*(\d+)",
    ):
        m = re.search(pat, blob_d)
        if m:
            n = int(m.group(1))
            if 0 < n <= 40:
                return n
    m = re.search(
        r"(ده|نه|هشت|هفت|شش|شیش|پنج|چهار|سه|دو|یک|یه|تک)\s*واحد\s*(?:در|هر)\s*طبقه",
        blob,
    )
    if m:
        return _number_word(m.group(1))
    # «تک‌واحدی» در آگهی‌های مشهد یعنی یک واحد در طبقه
    if re.search(r"تک\s*واحدی|تکواحدی|تک\s*واحد\s*(?:در|هر)\s*طبقه", blob):
        return 1
    return None


def map_deal_type(category: str) -> str:
    if category in SELL_CATEGORIES:
        return "خرید و فروش"
    return "رهن و اجاره"


def map_property_type(category: str, rows: dict, title: str, desc: str):
    blob = fold_fa(f"{category} {title} {desc} {' '.join(rows.values())}")
    if "apartment" in category or "آپارتمان" in blob or "اپارتمان" in blob:
        return "آپارتمان"
    if "تجاری" in blob or "مغازه" in blob:
        return "تجاری"
    if "اداری" in blob or "دفتر کار" in blob:
        return "اداری"
    if "باغ" in blob and "ویلا" in blob:
        return "ویلا (باغ)"
    if "ویلا" in blob or "villa" in category:
        return "ویلایی"
    if "house-villa" in category or "خانه" in blob or "کلنگی" in blob or "ویلایی" in blob:
        return "ویلایی"
    return None


def map_direction(rows: dict, desc: str, title: str):
    blob = fold_fa(
        f"{title} {desc} {' '.join(rows.values())} "
        f"{pick_row(rows, 'جهت', 'جهت ساختمان', 'بر') or ''}"
    )
    if any(k in blob for k in ["سه نبش", "سه‌نبش", "سهنبش"]):
        return "سه‌نبش"
    if any(k in blob for k in ["دونبش", "دو نبش"]):
        return "دونبش"
    if any(k in blob for k in ["دو مر", "دوممر", "دو ممر"]):
        return "دوممر"
    if "شرقی غربی" in blob or "شرقی‌غربی" in blob or ("شرقی" in blob and "غربی" in blob):
        return "شرقی‌غربی"
    if "شمالی" in blob:
        return "شمالی"
    if "جنوبی" in blob:
        return "جنوبی"
    return None


def map_doc_status(rows: dict, desc: str, title: str):
    blob = fold_fa(
        f"{title} {desc} {' '.join(rows.values())} "
        f"{pick_row(rows, 'سند', 'وضعیت سند', 'مدرک') or ''}"
    )
    if any(k in blob for k in ["قولنامه", "قول نامه", "قول‌نامه"]):
        return "promissory"
    if any(k in blob for k in ["در دست اقدام", "در جریان", "نقص سند", "در حال انتقال"]):
        return "inprogress"
    if any(k in blob for k in ["سند دار", "سنددار", "تک برگ", "تک‌برگ", "ششدانگ", "شش دانگ", "سند رسمی"]):
        return "ready"
    return None



# فردوسی: keep Sajjad/central; drop other belts when out-of-scope tokens appear in detail haystack
FERDOWSI_OUT_OF_SCOPE = (
    "شاهنامه",
    "جاده قدیم",
    "بزرگراه آسیایی",
    "آسیایی",
    "توس",
    "طوس",
)


def ferdowsi_out_of_scope(district: str, haystack: str) -> str | None:
    """If listing is فردوسی-related and text hits an out-of-scope area token, return that token."""
    blob = fold_fa(f"{district or ''} {haystack or ''}")
    if not blob or fold_fa("فردوسی") not in blob:
        return None
    for tok in FERDOWSI_OUT_OF_SCOPE:
        ft = fold_fa(tok)
        if ft and ft in blob:
            return tok
    return None

def is_owner_and_format(details: dict, cand: dict):
    """فقط personal + فیلتر سخت. خروجی: message تلگرام + panel_payload برای API."""
    token = cand["token"]

    # Failed / empty detail fetch → never treat as personal owner listing
    if not isinstance(details, dict) or not details:
        _drop(token, "details_failed")
        return None

    # Divar removed top-level webengage.business_type.
    # Current signal: sections[BUSINESS_SECTION].widgets[LAZY_SECTION].data.request_data.post_business_type
    # Non-empty value (e.g. "premium-panel") => business/agency; missing/None/empty => personal.
    # "تجاری" as property type is NOT a business-status signal.
    post_business_type = None
    for section in details.get("sections") or []:
        if not isinstance(section, dict):
            continue
        if section.get("section_name") != "BUSINESS_SECTION":
            continue
        for widget in section.get("widgets") or []:
            if not isinstance(widget, dict):
                continue
            if widget.get("widget_type") != "LAZY_SECTION":
                continue
            data = widget.get("data")
            if not isinstance(data, dict):
                continue
            req = data.get("request_data")
            if not isinstance(req, dict):
                continue
            pbt = req.get("post_business_type")
            if isinstance(pbt, str):
                pbt = pbt.strip()
            post_business_type = pbt or None
            break
        break

    if post_business_type:
        _drop(token, "not_personal", post_business_type=post_business_type)
        return None

    title = cand["title"] or ""
    district = cand["district"] or ""
    cat_label = cand["catLabel"]
    category = cand["category"]

    rows, features, desc = extract_rows_and_desc(details)
    haystack = f"{title} {desc} {' '.join(str(v) for v in rows.values())} {' '.join(features.keys())}"

    # فردوسی outside Sajjad belt (شاهنامه / جاده قدیم / آسیایی / توس)
    oos = ferdowsi_out_of_scope(district, haystack)
    if oos:
        _drop(token, "ferdowsi_out_of_scope", keyword=oos)
        return None

    drop_agency, agency_kw = agency_keyword_decision(haystack)
    if drop_agency:
        _drop(token, "agency_keyword", keyword=agency_kw)
        return None
    kw = matched_keyword(haystack, config.SEEKER_KEYWORDS)
    if kw:
        _drop(token, "seeker_keyword", keyword=kw)
        return None
    kw = matched_keyword(haystack, config.ROOMMATE_KEYWORDS)
    if kw:
        _drop(token, "roommate_keyword", keyword=kw)
        return None

    deal_type = map_deal_type(category)
    property_type = map_property_type(category, rows, title, desc)

    # areaMeters: never match bare "متر" (avoids «قیمت هر متر»)
    area_m = parse_int_fa(pick_row(rows, "متراژ", "زیربنا", "مساحت"))
    if area_m is None:
        print(f"  [INFO] {token} areaMeters missing (no متراژ/زیربنا/مساحت row)")
    rooms = parse_int_fa(pick_row(rows, "تعداد اتاق", "اتاق", "خواب", "تعداد خواب", "تعداد اتاق‌ها"))
    year_built = parse_int_fa(pick_row(rows, "سال ساخت", "ساخت"))
    floor = parse_int_fa(pick_row(rows, "طبقه", "طبقه ملک", exclude=("واحد",)))
    units_per_floor = map_units_per_floor(rows, desc, title)
    direction = map_direction(rows, desc, title)
    doc_status = map_doc_status(rows, desc, title)
    amenities = map_amenities(rows, features, desc, title)

    # خرید و فروش → فقط price | رهن و اجاره → price=ودیعه + rentPrice=اجاره
    # Conversion labels are never treated as amount rows.
    price = None
    rent_price = None
    if category in SELL_CATEGORIES:
        price = parse_price_toman(pick_row(rows, "قیمت کل", "قیمت فروش", "قیمت", "مبلغ"))
    else:
        price, rent_price = extract_deposit_and_rent(rows)

    MAPPER.refresh_if_stale()
    loc = MAPPER.resolve(district, haystack)
    city, region, neighborhood = loc.city, loc.region, loc.neighborhood
    needs_review = loc.needs_review
    if needs_review:
        # حدس نمی‌زنیم: متن خام محله دست‌نخورده، منطقه خالی، پرچم بررسی برای ادمین
        print(f"  ⚠️ needs_review «{district}» ({loc.reason})")
    ad_link = f"https://divar.ir/v/{token}"

    lines = [
        f"🏠 {title or 'آگهی جدید'}",
        f"📂 دسته: {cat_label}",
        (f"📍 {city} › ⚠️ نیاز به بررسی › {neighborhood}" if needs_review
         else f"📍 {city} › منطقه {region} › {neighborhood}"),
        "👤 نوع آگهی‌دهنده: مالک (شخصی)",
    ]
    if units_per_floor is not None:
        lines.append(f"🏢 تعداد واحد در طبقه: {units_per_floor}")
    if amenities:
        labels = [_AMENITY_FA[k] for k in amenities if k in _AMENITY_FA]
        if labels:
            lines.append("✅ امکانات: " + "، ".join(labels))
    if rows:
        lines.append("")
        lines.append("📋 مشخصات:")
        for k, v in rows.items():
            lines.append(f"{k}: {v}")
    if desc:
        lines.append("")
        lines.append("📝 توضیحات:")
        lines.append(desc)
    lines.append("")
    lines.append(f"🔗 {ad_link}")

    # مطابق createSchema — فقط فیلدهای موجود؛ سرور برای bot اجباراً pending/new/telegram می‌گذارد
    panel_payload = {
        "title": (title or f"آگهی دیوار {token}")[:200],
        "city": city,                 # مشهد
        "region": region,             # "۱" یا "۱۰" — خالی اگر نامشخص (needs_review)
        "neighborhood": neighborhood, # نام دقیق محله پنل — یا متن خام دیوار اگر needs_review
        "category": "new",
        "dealType": deal_type,
        "adLink": ad_link,
        "listingSource": "telegram",
        "status": "pending",
        # ثبت بدون شماره در پنل ممکن نیست → شماره ثابت ربات
        "ownerPhone": config.BOT_OWNER_PHONE,
    }
    if needs_review:
        panel_payload["needs_review"] = True
    if desc:
        panel_payload["description"] = desc[:5000]
    if property_type:
        panel_payload["propertyType"] = property_type
    if price is not None:
        panel_payload["price"] = price
    if rent_price is not None:
        panel_payload["rentPrice"] = rent_price
    if area_m is not None:
        panel_payload["areaMeters"] = area_m
    if rooms is not None:
        panel_payload["rooms"] = rooms
    if year_built is not None:
        panel_payload["yearBuilt"] = year_built
    if floor is not None:
        panel_payload["floor"] = floor
    if units_per_floor is not None:
        panel_payload["unitsPerFloor"] = units_per_floor
    if direction:
        panel_payload["direction"] = direction
    if doc_status:
        panel_payload["docStatus"] = doc_status
    if amenities:
        panel_payload["amenities"] = amenities
    # ownerPhone / familyName / view360 عمداً ارسال نمی‌شوند

    return {
        "post_token": token,
        "title": title,
        "district": district,
        "category": category,
        "message": "\n".join(lines),
        "panel_payload": panel_payload,
    }


# ── ارسال‌ها ──────────────────────────────────────────────────────────

async def send_telegram(bot: Bot, message: str, category: str) -> None:
    topic_id = get_topic_id(category)
    try:
        await bot.send_message(
            chat_id=CHAT_ID,
            text=message,
            message_thread_id=topic_id,
            disable_web_page_preview=False,
        )
        print(f"  ✅ تلگرام → تاپیک {topic_id}")
    except Exception as e:
        print(f"  [ERROR] ارسال تلگرام ناموفق: {e}")


def submit_to_panel(payload: dict) -> str:
    """
    POST /admin/mother-properties
    Auth: X-Bot-Token (نقش bot در API)

    Returns one of:
      "ok"        – accepted (200/201)
      "duplicate" – known duplicate link (400/409)
      "error"     – client/validation error (other 4xx)
      "server"    – temporary failure (429 SERVER_BUSY, 5xx, or network)
                     → caller must NOT mark the token as seen
    """
    if not PANEL_ENABLED:
        return "ok"  # panel disabled → treat as success so Telegram still proceeds

    url = f"{NEWAY_API_URL}/admin/mother-properties"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Bot-Token": NEWAY_BOT_TOKEN,
    }
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        if resp.status_code in (200, 201):
            print(f"  ✅ پنل مادر ← ثبت شد ({payload.get('title', '')[:40]})")
            return "ok"

        body = (resp.text or "")[:500]
        if resp.status_code in (400, 409) and (
            "قبلاً" in body or "duplicate" in body.lower() or "لینک" in body
        ):
            print("  ℹ️ پنل: لینک تکراری — رد شد")
            return "duplicate"

        if resp.status_code == 429 or resp.status_code >= 500:
            print(f"  ⚠️ پنل موقتی ({resp.status_code}) — توکن در seen ذخیره نمی‌شود تا در اجرای بعد دوباره تلاش شود")
            print(f"  متن پاسخ سرور: {body}")
            return "server"

        print(f"  ❌ خطا در ارسال به نیوی! کد: {resp.status_code}")
        print(f"  متن پاسخ سرور: {body}")
        return "error"
    except Exception as e:
        print(f"  [ERROR] ارتباط با پنل مادر (network): {e}")
        return "server"


# ── main ──────────────────────────────────────────────────────────────

def pick_balanced(candidates: list, limit: int) -> list:
    """سقف هر اجرا بین منطقه ۱ و ۱۰ تقسیم می‌شود تا منطقه ۱۰ پشت منطقه ۱ گم نشود."""
    pools: dict[str, list] = {"۱۰": [], "۱": [], "_": []}
    for cand in candidates:
        district = cand.get("district") or ""
        if is_excluded_district(district):
            continue
        try:
            region = canon_region(MAPPER.resolve(district, cand.get("title") or "").region)
        except Exception:
            region = ""
        pools[region if region in ("۱", "۱۰") else "_"].append(cand)
    for bucket in pools.values():
        random.shuffle(bucket)
    picked: list = []
    idx = {"۱۰": 0, "۱": 0, "_": 0}
    while len(picked) < limit:
        progressed = False
        for key in ("۱۰", "۱", "_"):
            i = idx[key]
            if i < len(pools[key]) and len(picked) < limit:
                picked.append(pools[key][i])
                idx[key] = i + 1
                progressed = True
        if not progressed:
            break
    return picked


async def run_scraper() -> None:
    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] شروع اسکرپ دیوار...")
    print("  منطقه‌ها: ۱ و ۱۰ | وضعیت پنل: pending (صف تأیید ادمین)")
    print(f"  گروه: {CHAT_ID}")
    print(f"  تاپیک فروش: {TOPIC_SELL_ID} | تاپیک اجاره: {TOPIC_RENT_ID}")
    if PANEL_ENABLED:
        print(f"  پنل مادر: فعال → {NEWAY_API_URL}")
        print(f"  endpoint: POST {NEWAY_API_URL}/admin/mother-properties")
    else:
        print("  پنل مادر: غیرفعال (NEWAY_API_URL یا NEWAY_BOT_TOKEN خالی است)")

    if PANEL_ENABLED:
        MAPPER.sync()

    last_run = load_last_run()
    seen = load_seen()
    print(f"  آخرین اسکرپ: {last_run.isoformat()}")
    print(f"  تعداد توکن‌های ذخیره‌شده: {len(seen)}")

    bot = Bot(token=BOT_TOKEN)
    all_candidates = []
    run_started = datetime.now(timezone.utc)

    for cat in config.CATEGORIES:
        print(f"  → جستجو در دسته: {cat['label']}")
        last_post_date = None
        stop_category = False
        consecutive_seen = 0

        for page in range(1, MAX_PAGES + 1):
            if stop_category:
                break

            print(f"     صفحه {page}...")
            data = search_divar(cat["category"], page=page, last_post_date=last_post_date)
            if not data:
                print(f"     صفحه {page} خالی یا خطا داشت.")
                break

            last_post_date = pagination_cursor(data)
            filtered = extract_candidates(data, cat["category"], cat["label"])
            print(f"     → {len(filtered)} آگهی بعد از فیلتر محله/لیست")

            for cand in filtered:
                if cand["token"] in seen:
                    consecutive_seen += 1
                    if consecutive_seen >= 2:
                        print("     به دومین آگهی تکراری رسیدیم؛ توقف این دسته.")
                        stop_category = True
                        break
                else:
                    consecutive_seen = 0
                    all_candidates.append(cand)

            if stop_category:
                break

            widgets = data.get("list_widgets") or []
            post_rows = [w for w in widgets if w.get("widget_type") == "POST_ROW"]
            if not post_rows:
                print("     دیگر آگهی جدیدی در این دسته نیست.")
                break

            # jittered page delay (base 3 s)
            await asyncio.get_event_loop().run_in_executor(None, _jittered_sleep, 3)

        # jittered inter-category delay (base 2 s)
        await asyncio.get_event_loop().run_in_executor(None, _jittered_sleep, 2)

    unique = {c["token"]: c for c in all_candidates}
    candidates = pick_balanced(list(unique.values()), config.MAX_PER_RUN)
    print(f"  تعداد کل کاندید: {len(candidates)}")

    new_posts = []
    for cand in candidates:
        if cand["token"] in seen:
            continue
        details = fetch_post_details(cand["token"])
        formatted = is_owner_and_format(details, cand)
        if formatted:
            new_posts.append(formatted)
            print(f"  ✅ آگهی جدید: {formatted['title'][:50]}...")
        # jittered detail delay (base DELAY_BETWEEN_POSTS = 8 s)
        await asyncio.get_event_loop().run_in_executor(
            None, _jittered_sleep, config.DELAY_BETWEEN_POSTS
        )

    print(f"  تعداد آگهی جدید برای ارسال: {len(new_posts)}")

    for post in new_posts:
        # اول پنل مادر، بعد تلگرام
        # seen فقط برای ok/duplicate؛ error/server نشانه‌گذاری نمی‌شود
        # server (429/5xx/network) → تلگرام ارسال نمی‌شود تا retry تکراری نشود
        status = "ok"
        if PANEL_ENABLED and post.get("panel_payload"):
            status = submit_to_panel(post["panel_payload"])

        if status in ("ok", "duplicate"):
            seen.add(post["post_token"])

        if status == "server":
            print(f"  ⏭ تلگرام رد شد (panel server) برای {post.get('post_token')}")
            await asyncio.sleep(0.5)
            continue

        await send_telegram(bot, post["message"], post["category"])
        await asyncio.sleep(0.5)

    save_last_run(run_started)
    save_seen(seen)
    if _DROP_COUNTS:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(_DROP_COUNTS.items()))
        print(f"  [DROP SUMMARY] {summary}")
    else:
        print("  [DROP SUMMARY] (none)")
    print(f"  وضعیت ذخیره شد (last_run + {len(seen)} توکن)")
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] اسکرپ تمام شد.\n")


if __name__ == "__main__":
    asyncio.run(run_scraper())
