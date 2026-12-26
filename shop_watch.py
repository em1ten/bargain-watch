#!/usr/bin/env python3
"""
Bargain Watch — Shopify retailer add-on
-----------------------------------------
Checks specific Shopify-based retailers (independent shops that happen to
run on Shopify, which exposes a public /products.json feed by default) for
genuine markdowns, using Shopify's own `compare_at_price` field rather than
any estimated RRP.

Separate script, separate data files (docs/shop_data.json and
shop_seen_ids.json), and its own GitHub Actions workflow (every 3 hours -
shop prices rarely change, so there is no reason to run this every 20
minutes alongside the Vinted scan). A problem here can never affect the
Vinted scan.

What it does on each run:
  1. Reads the WHOLE catalogue of each shop (paginates until a short page;
     a failed page keeps what was already fetched instead of dropping the
     shop; hitting the page cap is recorded in `errors`).
  2. Records the current price of EVERY in-scope product (on sale or not)
     in shop_seen_ids.json, storing change points only. That history is
     what lets us tell a real low from the shop's own "was" price.
  3. Emits one card per product that has a genuine markdown on an
     available size, scored mainly on verified signals (new all-time low,
     dropped since last scan, below its own typical price, how long we
     have been watching it) rather than the retailer's own discount.
  4. Flags "off-menu" finds: marked-down items that are live and buyable
     but not listed in the shop's Sale collections (the shop pulled them
     out of its menus). See `sale_collections` / `off_menu_tags` in
     config.json.

Usage:
  python shop_watch.py                         normal scan
  python shop_watch.py --list-sale-collections print each shop's sale-like
                                               collections (to fill in
                                               `sale_collections`)
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
DOCS_DIR = ROOT / "docs"
DATA_PATH = DOCS_DIR / "shop_data.json"
SEEN_PATH = ROOT / "shop_seen_ids.json"

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

PAGE_SIZE = 250
MAX_PAGES = 60            # 15,000 products per shop; hitting it is reported
COLLECTION_MAX_PAGES = 30
PAGE_DELAY = 1.0          # seconds between requests (set to 0 in tests)
# A "sale collection" with fewer products than this is treated as not
# really being the site's sale menu (e.g. Universal Works' /collections/sale
# returned 0 on 21 Oct 2026), so it can't be used to decide what is
# "off-menu" - tags are used instead.
MIN_SALE_COLLECTION_SIZE = 5
NEW_WINDOW_SECONDS = 24 * 3600
HISTORY_VERSION = 2


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def _get_json(url, params):
    """One request with a single retry; raises requests.RequestException."""
    last = None
    for attempt in range(2):
        try:
            resp = requests.get(url, params=params, headers=REQUEST_HEADERS, timeout=20)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            time.sleep(2 * PAGE_DELAY)
    raise requests.RequestException(str(last))


def fetch_paginated(url, key, max_pages):
    """Page through a Shopify JSON endpoint until a short page.

    Returns (items, truncated, error):
      truncated - the page cap was hit while pages were still full
      error     - message if a page failed; items fetched before the
                  failure are still returned
    """
    items = []
    for page in range(1, max_pages + 1):
        try:
            data = _get_json(url, {"limit": PAGE_SIZE, "page": page})
        except requests.RequestException as e:
            return items, False, f"page {page} failed: {e}"
        batch = data.get(key, []) if isinstance(data, dict) else []
        if not batch:
            return items, False, None
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items, False, None
        if page == max_pages:
            return items, True, None
        time.sleep(PAGE_DELAY)
    return items, False, None


def fetch_products(domain, max_pages=None):
    return fetch_paginated(f"https://{domain}/products.json", "products", max_pages or MAX_PAGES)


def fetch_woo_pages(domain, params):
    """Page through a WooCommerce shop's public product feed."""
    url = f"https://{domain}/wp-json/wc/store/v1/products"
    items = []
    for page in range(1, MAX_PAGES + 1):
        try:
            batch = _get_json(url, {**params, "per_page": 100, "page": page})
        except requests.RequestException as e:
            return items, False, f"page {page} failed: {e}"
        if not isinstance(batch, list):
            return items, False, f"page {page}: unexpected response"
        items.extend(batch)
        if len(batch) < 100:
            return items, False, None
        time.sleep(PAGE_DELAY)
    return items, True, None


def woo_price(prices, key):
    value = parse_price((prices or {}).get(key))
    return None if value is None else value / 10 ** int(prices.get("currency_minor_unit", 2))


def fetch_woo_products(domain):
    """On-sale, in-stock products of a WooCommerce shop, reshaped to look
    like Shopify's so the rest of the scan needn't care. Sizes are separate
    "variation" records pointing at their parent product."""
    live = {"on_sale": "true", "stock_status": "instock"}
    parents, cut1, err = fetch_woo_pages(domain, {
        **live, "_fields": "id,name,type,permalink,prices,images,categories,tags"})
    if err:
        return [], False, err  # half a list would look like products vanishing
    time.sleep(PAGE_DELAY)
    variations, cut2, err = fetch_woo_pages(domain, {
        **live, "type": "variation", "_fields": "id,parent,variation,prices"})
    if err:
        return [], False, err

    sizes = {}
    for v in variations:
        sizes.setdefault(v.get("parent"), []).append({
            "title": html.unescape(re.sub(r"^\s*size:\s*", "", v.get("variation") or "", flags=re.I)),
            "price": woo_price(v.get("prices"), "price"),
            "compare_at_price": woo_price(v.get("prices"), "regular_price"),
        })
    products = []
    for p in parents:
        variants = sizes.get(p.get("id"))
        if not variants:
            if p.get("type") != "simple":
                continue  # no size of it is both reduced and in stock
            variants = [{"title": "Default Title", "price": woo_price(p.get("prices"), "price"),
                         "compare_at_price": woo_price(p.get("prices"), "regular_price")}]
        tags = [html.unescape(t.get("name", "")) for t in p.get("tags") or []]
        if {"men", "unisex"} & {t.lower() for t in tags}:
            tags = [t for t in tags if t.lower() != "women"]
        brand = next((html.unescape(c.get("name", "")) for c in p.get("categories") or []
                      if "/brands/" in (c.get("link") or "")), "")
        products.append({
            "id": p.get("id"),
            "title": html.unescape(p.get("name") or "").replace("–", "-"),
            "vendor": brand,
            "tags": tags,
            "url": p.get("permalink"),
            "images": [{"src": i.get("src", "")} for i in (p.get("images") or [])[:1]],
            "variants": variants,
        })
    return products, cut1 or cut2, None


def fetch_sale_handles(domain, collection_handles):
    """Product handles that appear in any of the shop's Sale collections.

    Returns a set, or None when it can't be trusted (nothing configured,
    all fetches failed, or the collections are suspiciously tiny).
    """
    if not collection_handles:
        return None
    handles = set()
    for ch in collection_handles:
        items, _truncated, err = fetch_paginated(
            f"https://{domain}/collections/{ch}/products.json", "products", COLLECTION_MAX_PAGES
        )
        if err:
            print(f"  ! sale collection '{ch}': {err}")
        print(f"  sale collection '{ch}': {len(items)} products")
        handles.update(p.get("handle") for p in items if p.get("handle"))
        time.sleep(PAGE_DELAY)
    if len(handles) < MIN_SALE_COLLECTION_SIZE:
        print(f"  ! sale collections only have {len(handles)} products - ignoring them for off-menu detection")
        return None
    return handles


# --------------------------------------------------------------------------
# Filtering helpers
# --------------------------------------------------------------------------

def parse_price(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


WOMENS_TERMS = ["women", "women's", "womens", "ladies", "lady's", "female"]


def product_tags(product):
    tags = product.get("tags")
    if isinstance(tags, str):
        return [t.strip() for t in tags.split(",") if t.strip()]
    if isinstance(tags, list):
        return [str(t).strip() for t in tags if str(t).strip()]
    return []


def is_womens_product(product):
    """Shopify's product feed has no standard men/women field the way
    Vinted's catalog_ids gave us - only title, product_type, and tags to
    go on. Checking all three catches most cases, though it's inherently
    less precise than Vinted's proper category filter."""
    fields = [(product.get("title") or "").lower(), (product.get("product_type") or "").lower()]
    fields.append(" ".join(product_tags(product)).lower())
    combined = " ".join(fields)
    return any(term in combined for term in WOMENS_TERMS)


def in_scope(product, global_exclude, global_exclude_words=None, keep_phrases=None):
    title_lower = (product.get("title") or "").lower()
    if any(term.lower() in title_lower for term in global_exclude):
        return False
    words_title = title_lower
    for phrase in keep_phrases or []:
        words_title = words_title.replace(phrase.lower(), " ")
    for w in global_exclude_words or []:
        w = w.strip().lower()
        if w and re.search(r"(?<![\w-])" + re.escape(w) + r"(?:e?s)?(?![\w-])", words_title):
            return False
    return not is_womens_product(product)


def flatten_sizes(my_sizes_config, skip=("baby",)):
    """Every adult size term from my_sizes. Baby sizes are left out: "80" or
    "92" there are centimetres for a baby, not a size on a menswear shop."""
    out = set()
    for cat, sizes in (my_sizes_config or {}).items():
        if cat in skip:
            continue
        for s in sizes:
            out.add(str(s).strip().lower())
    return out


# Shops spell sizes out ("Large", "X Large") where Vinted says "L"/"XL".
_SIZE_WORDS = [
    (r"\b(?:xxx|3x)[\s-]*l(?:arge)?\b", "xxxl"),
    (r"\b(?:xx|2x)[\s-]*l(?:arge)?\b", "xxl"),
    (r"\b(?:x|extra)[\s-]*large\b", "xl"),
    (r"\b(?:x|extra)[\s-]*small\b", "xs"),
    (r"\blarge\b", "l"),
    (r"\bmedium\b", "m"),
    (r"\bsmall\b", "s"),
]


def normalise_size_text(text):
    t = (text or "").lower()
    for pattern, repl in _SIZE_WORDS:
        t = re.sub(pattern, repl, t)
    # "36W/30L" is the same size as "W36 L30"
    return re.sub(r"\b(\d{2})w(?:\s*/?\s*(\d{2})l)?\b", lambda m: f"w{m[1]}" + (f" l{m[2]}" if m[2] else ""), t)


def variant_matches_my_size(variant_title, my_sizes):
    """Variant titles look like "UK 10 / Chocolate Chip / Sport Yellow",
    "W34 L32", "NAVY / L", "Large" or '16.5" / White'. Each size term must
    appear as its own token (the same rule as the Vinted scan), so "L" never
    matches inside "XL" or "L32", "9" never inside "9.5" or "W29", and
    "W36 L32" counts as a W36."""
    if not variant_title or not my_sizes:
        return False
    text = normalise_size_text(variant_title)
    for term in my_sizes:
        if term and re.search(r"(?<![a-z0-9.])" + re.escape(term) + r"(?![a-z0-9.])", text):
            return True
    return False


def has_size_options(variant_titles):
    """False for one-size products (bags, caps, "Default Title"), which can't
    be the wrong size."""
    for vt in variant_titles:
        t = (vt or "").strip().lower()
        if t and t not in ("default title", "one size", "os", "o/s", "onesize"):
            return True
    return False


# --------------------------------------------------------------------------
# Price history (version 2: change points only)
# --------------------------------------------------------------------------
# {"version": 2, "scan": N,
#  "items": {id: {"first_seen": unix|null, "first_scan": n,
#                 "low": x, "high": y, "prices": [[scan, price], ...]}}}
# A new [scan, price] pair is only added when the price changes, and the
# file is written one item per line with sorted keys, so an unchanged item
# produces no git diff.

def load_history(path):
    """Returns (history, bootstrap). Migrates the old {id: price} format."""
    if not path.exists():
        return {"version": HISTORY_VERSION, "scan": 0, "items": {}}, True
    with open(path) as f:
        data = json.load(f)
    if isinstance(data, dict) and data.get("version") == HISTORY_VERSION:
        return data, False
    # Old format: {id: last_price}. Treat each as a first observation at scan 1.
    items = {}
    for item_id, price in data.items():
        p = parse_price(price)
        if p is None:
            continue
        items[item_id] = {"first_seen": None, "first_scan": 1, "low": p, "high": p, "prices": [[1, p]]}
    print(f"Migrated {len(items)} items from the old price-history format")
    return {"version": HISTORY_VERSION, "scan": 1, "items": items}, False


def save_history(path, history):
    alerts = json.dumps(history.get("alerts") or {}, sort_keys=True, separators=(",", ":"))
    lines = []
    for item_id in sorted(history["items"]):
        lines.append(json.dumps(item_id) + ":" + json.dumps(history["items"][item_id], sort_keys=True, separators=(",", ":")))
    body = ",\n".join(lines)
    with open(path, "w") as f:
        f.write('{"version":%d,"scan":%d,"alerts":%s,"items":{\n%s\n}}\n' % (history["version"], history["scan"], alerts, body))


def record_price(history, item_id, price, scan, now, bootstrap):
    """Add today's observation and return the item's history entry."""
    entry = history["items"].get(item_id)
    if entry is None:
        entry = {
            "first_seen": None if bootstrap else now,
            "first_scan": scan,
            "low": price,
            "high": price,
            "prices": [[scan, price]],
        }
        history["items"][item_id] = entry
        return entry
    if abs(entry["prices"][-1][1] - price) > 0.005:
        entry["prices"].append([scan, price])
        entry["low"] = min(entry["low"], price)
        entry["high"] = max(entry["high"], price)
    return entry


def derive(entry, scan, now):
    """Verified signals worked out from the stored change points."""
    prices = entry["prices"]
    price = prices[-1][1]
    first_scan = entry["first_scan"]
    observations = max(1, scan - first_scan + 1)

    # Time-weighted average over every scan since first seen.
    total = 0.0
    for i, (s, p) in enumerate(prices):
        end = prices[i + 1][0] if i + 1 < len(prices) else scan + 1
        total += p * max(0, end - s)
    span = max(1, scan + 1 - prices[0][0])
    typical = total / span

    moved = len(prices) > 1
    prior_low = min(p for _, p in prices[:-1]) if moved else None
    at_low = bool(moved and price <= prior_low + 0.005)

    price_dropped = False
    drop_pct = None
    previous_price = None
    if moved and prices[-1][0] == scan:
        previous_price = prices[-2][1]
        drop = previous_price - price
        if drop > 0.5 and previous_price > 0 and drop / previous_price > 0.01:
            price_dropped = True
            drop_pct = round(drop / previous_price * 100)

    first_seen = entry.get("first_seen")
    is_new = first_seen is not None and (now - first_seen) < NEW_WINDOW_SECONDS

    return {
        "price": price,
        "observations": observations,
        "typical": typical,
        "at_low": at_low,
        "price_dropped": price_dropped,
        "price_drop_pct": drop_pct,
        "previous_price": previous_price if price_dropped else None,
        "is_new": is_new,
    }


def score_card(discount_pct, d, off_menu):
    score = min(discount_pct, 60) * 0.35
    if d["at_low"]:
        score += 45
    if d["price_dropped"]:
        score += 20
    if d["typical"] > 0 and d["price"] < d["typical"]:
        below = (d["typical"] - d["price"]) / d["typical"] * 100
        score += min(below * 0.4, 50)
    score += min(d["observations"] * 0.25, 40)
    if d["is_new"]:
        score += 3
    if off_menu:
        score += 10
    return round(score, 1)


# --------------------------------------------------------------------------
# Cards
# --------------------------------------------------------------------------

def current_price(product):
    """The price used for history: cheapest available variant (falling back
    to the cheapest of all variants if none are flagged available)."""
    variants = product.get("variants", [])
    avail = [parse_price(v.get("price")) for v in variants if v.get("available") is not False]
    avail = [p for p in avail if p is not None]
    if avail:
        return min(avail)
    allp = [parse_price(v.get("price")) for v in variants]
    allp = [p for p in allp if p is not None]
    return min(allp) if allp else None


def build_card(product, domain, shop, entry, scan, now, my_sizes, sale_handles, currency="GBP",
               next_sizes=None, require_my_size=False, min_discount_pct=0, next_size_points=-10):
    """One card per product with a genuine markdown on an available size.

    my_sizes are the sizes worn now, next_sizes the ones being worked towards
    (they rank lower, like on Vinted). With require_my_size, a product whose
    marked-down, in-stock sizes include neither is skipped - an S-only shirt
    is no use however cheap. One-size products are always kept."""
    on_sale_variants = []
    for variant in product.get("variants", []):
        price = parse_price(variant.get("price"))
        compare_at = parse_price(variant.get("compare_at_price"))
        # Only a genuine markdown counts - Shopify sometimes sets
        # compare_at_price equal to price, which isn't actually a sale.
        if price is None or compare_at is None or compare_at <= price:
            continue
        # A discounted price means nothing if the size is sold out. Only an
        # explicit False excludes it, since some stores omit the field.
        if variant.get("available") is False:
            continue
        on_sale_variants.append((variant, price, compare_at))
    if not on_sale_variants:
        return None

    _best, price, compare_at = min(on_sale_variants, key=lambda v: v[1])
    discount_pct = round((1 - price / compare_at) * 100)
    if discount_pct < min_discount_pct:
        return None

    sizes = []
    now_fit = False
    next_fit = False
    for variant, _p, _c in on_sale_variants:
        vt = variant.get("title", "")
        if vt and vt != "Default Title" and vt not in sizes:
            sizes.append(vt)
        if variant_matches_my_size(vt, my_sizes):
            now_fit = True
        elif next_sizes and variant_matches_my_size(vt, next_sizes):
            next_fit = True
    sized = has_size_options(v.get("title", "") for v, _p, _c in on_sale_variants)
    if require_my_size and sized and not (now_fit or next_fit):
        return None
    my_size = now_fit or next_fit
    size_tier = "now" if now_fit else ("next" if next_fit else None)

    title = (product.get("title") or "").strip()
    handle = product.get("handle", "")
    images = product.get("images") or []
    photo = images[0].get("src", "") if images else ""

    off_menu = False
    if sale_handles is not None and handle and handle not in sale_handles:
        off_menu = True
    shop_tags = {t.lower() for t in shop.get("off_menu_tags", [])}
    if shop_tags and any(t.lower() in shop_tags for t in product_tags(product)):
        off_menu = True

    d = derive(entry, scan, now)
    # The history price is the cheapest available variant; a card is only
    # built from on-sale variants, so show the cheapest of those.
    d["price"] = price if abs(price - d["price"]) > 0.005 else d["price"]
    was_price_seen = bool(len(entry["prices"]) > 1 and entry["high"] >= compare_at - 0.01)
    score = score_card(discount_pct, d, off_menu)
    if size_tier == "next":
        score = round(score + next_size_points, 1)

    return {
        "id": f"shop-{domain}-{product.get('id')}",
        "title": title,
        "watch": shop["name"],
        "brand": (product.get("vendor") or "").strip(),
        "size": ", ".join(sizes),
        "condition": "New",
        "price": f"{price:.2f} {currency}",
        "price_amount": price,
        "estimated_total": None,  # direct retail - no buyer protection fee
        "photo": photo,
        "url": product.get("url") or f"https://{domain}/products/{handle}",
        "seller": {"login": shop["name"], "profile_url": "", "business": True},
        "discount_pct": discount_pct,
        "score": score,
        "my_size": my_size,
        "size_tier": size_tier,
        "is_new": d["is_new"],
        "is_bargain": discount_pct >= 30,
        "bargain_reason": f"-{discount_pct}%",
        "source": "core",
        "listed_at": None,
        "condition_badge": "NEW",
        "category": "electronics",
        "subcategory": "shops",
        "price_dropped": d["price_dropped"],
        "price_drop_pct": d["price_drop_pct"],
        "previous_price": d["previous_price"],
        "marketplace": "shop",
        # new fields
        "compare_at_price": compare_at,
        "at_low": d["at_low"],
        "was_price_seen": was_price_seen,
        "observations": d["observations"],
        "typical_price": round(d["typical"], 2),
        "off_menu": off_menu,
    }


def family_key(card):
    title = card["title"]
    if " - " in title:
        title = title.split(" - ")[0]
    return (card["watch"], title.strip().lower())


def dedupe_families(cards):
    """Same product in several colours ("Name - Navy", "Name - Olive")
    should take one slot, not several: keep the best-scoring one."""
    best = {}
    for c in cards:
        k = family_key(c)
        if k not in best or c["score"] > best[k]["score"]:
            best[k] = c
    return list(best.values())


def build_feed(all_cards, feed_size=60, min_per_shop=5, max_per_brand=2, single_brand_shops=(), max_per_shop=None):
    """Reserve a minimum number of slots per shop (so small specialists stay
    visible), then fill the rest by score. At most `max_per_brand` items per
    brand within a shop, so one brand's clearance can't fill the feed -
    except in single-brand shops (e.g. Universal Works), where the brand
    cap would just cap the whole shop."""
    brand_counts = {}
    shop_counts = {}

    def brand_ok(c):
        if max_per_shop and shop_counts.get(c["watch"], 0) >= max_per_shop:
            return False
        if not max_per_brand or c["watch"] in single_brand_shops:
            return True
        return brand_counts.get((c["watch"], (c["brand"] or "").lower()), 0) < max_per_brand

    def take(c):
        k = (c["watch"], (c["brand"] or "").lower())
        brand_counts[k] = brand_counts.get(k, 0) + 1
        shop_counts[c["watch"]] = shop_counts.get(c["watch"], 0) + 1

    by_shop = {}
    for c in all_cards:
        by_shop.setdefault(c["watch"], []).append(c)
    for shop in by_shop:
        by_shop[shop].sort(key=lambda c: c["score"], reverse=True)

    feed = []
    seen_ids = set()
    for shop, cards in by_shop.items():
        n = 0
        for c in cards:
            if n >= min_per_shop:
                break
            if brand_ok(c):
                feed.append(c)
                seen_ids.add(c["id"])
                take(c)
                n += 1

    remaining = sorted((c for c in all_cards if c["id"] not in seen_ids), key=lambda c: c["score"], reverse=True)
    for c in remaining:
        if len(feed) >= feed_size:
            break
        if brand_ok(c):
            feed.append(c)
            take(c)

    feed.sort(key=lambda c: c["score"], reverse=True)
    return feed[:feed_size]


# --------------------------------------------------------------------------
# Optional ntfy alert
# --------------------------------------------------------------------------

def notify_ntfy(topic, cards):
    if not topic or not cards:
        return
    lines = [f"{c['title']} - £{c['price_amount']:.2f} (was £{c['compare_at_price']:.2f}) @ {c['watch']}" for c in cards[:5]]
    message = "\n".join(lines)
    if len(cards) > 5:
        message += f"\n…and {len(cards) - 5} more"
    try:
        requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers={"Title": "Off-menu find in your size".encode("utf-8"), "Priority": "high", "Tags": "shirt,mag"},
            timeout=15,
        )
    except requests.RequestException as e:
        print(f"  ! ntfy push failed: {e}")


def uk_now():
    return datetime.now(ZoneInfo("Europe/London"))


def in_sale_season(season, today):
    return bool(season and today <= season.get("until", ""))


def big_discounts(cards, history, min_pct):
    """Cards in a size worn now, at least min_pct off, that reached the
    lowest price we've recorded within the last day. "Within the last day"
    rather than "this scan" so an overnight cut can wait for the morning,
    without the whole standing clearance rail qualifying."""
    scan = history["scan"]
    out = []
    for c in cards:
        entry = history["items"].get(c["id"])
        if not entry or entry.get("sale_alerted") or c.get("size_tier") != "now":
            continue
        prices = entry["prices"]
        cut = len(prices) > 1 and prices[-1][1] < min(p for _s, p in prices[:-1]) - 0.005
        if cut and scan - prices[-1][0] < 8 and c["discount_pct"] >= min_pct:
            out.append(c)
    return sorted(out, key=lambda c: c["score"], reverse=True)


def maybe_alert_discounts(topic, cards, history, config, now_uk):
    cfg = {"min_discount_pct": 50, "max_per_day": 2, **(config.get("shop_alert") or {})}
    quiet = (config.get("notifications") or {}).get("quiet_hours", [22, 7])
    start, end = quiet
    if (start <= now_uk.hour < end) if start < end else (now_uk.hour >= start or now_uk.hour < end):
        return
    state = history.setdefault("alerts", {})
    today = now_uk.date().isoformat()
    if state.get("day") != today:
        state.update(day=today, sent=0)
    picks = big_discounts(cards, history, cfg["min_discount_pct"])
    if not topic or not picks or state["sent"] >= cfg["max_per_day"]:
        return
    top = picks[:6]
    lines = []
    for c in top:
        sign = {"GBP": "£", "USD": "$"}.get(c["price"].split()[-1], "")
        lines.append(f"{sign}{c['price_amount']:.2f} (was {sign}{c['compare_at_price']:.2f}, -{c['discount_pct']}%) "
                     f"{c['title'][:60]} - {c['watch']}")
    if len(picks) > len(top):
        lines.append(f"…and {len(picks) - len(top)} more")
    payload = {
        "topic": topic,
        "title": "Shop sale: big discount in your size" if len(top) == 1 else f"Shop sales: {len(picks)} big discounts in your size",
        "message": "\n".join(lines), "priority": 4, "tags": ["shopping"],
        "click": top[0]["url"] if len(top) == 1 else "https://em1ten.github.io/bargain-watch/",
        "actions": [{"action": "view", "url": c["url"],
                     "label": re.sub(r"[,;]", " ", f"{c['price_amount']:.0f} {c['brand'] or c['watch']}")[:24]} for c in top[:3]],
    }
    try:
        requests.post("https://ntfy.sh/", json=payload, timeout=15).raise_for_status()
    except requests.RequestException as e:
        print(f"  ! shop sale alert failed: {e}")
        return
    state["sent"] += 1
    for c in top:
        history["items"][c["id"]]["sale_alerted"] = True
    print(f"Sent a shop sale alert: {len(top)} of {len(picks)} item(s) ({state['sent']} of {cfg['max_per_day']} today)")


# --------------------------------------------------------------------------
# Helper: discover which collections to use as `sale_collections`
# --------------------------------------------------------------------------

SALE_WORDS = re.compile(r"sale|clearance|outlet|archive|last|reduced|markdown|end.of|offer|seconds|bargain", re.I)


def list_sale_collections(shop_watches):
    from collections import Counter
    for d in """neomwellbeing.com www.neomwellbeing.com www.neomorganics.com horace.co www.horace.co uk.horace.co horace.com malinandgoetz.co.uk www.malinandgoetz.co.uk haeckels.co.uk labruket.com www.labruket.co.uk laboratoryperfumes.com earlofeast.com www.earlofeast.com murdocklondon.com www.murdocklondon.com bulldogskincare.com uk.bulldogskincare.com www.jackblack.co.uk houseofhackney.com www.thisworks.com thisworks.com www.wildsmithskin.com www.ren-skincare.com uk.elemis.com www.thewhitecompany.com stoneandspear.com evermore.london www.stgeorgesoap.com www.percyandreed.com www.cowshed.com cowshed.com www.floris.com www.florislondon.com www.tedsgroomingroom.com captainfawcett.com www.captainfawcett.com www.shakeup-cosmetics.com www.disciplelondon.com hawkinsandbrimble.co.uk www.baxterofcalifornia.com www.triumphanddisaster.com www.scottishfinesoaps.com www.noblepanacea.com www.maisonmargiela-fragrances.co.uk www.skandinavisk.com skandinavisk.com www.boysmells.com www.pestlemortar.com www.skinandme.com www.manual.co""".split():
        try:
            r = requests.get(f"https://{d}/products.json", params={"limit": 250}, headers=REQUEST_HEADERS, timeout=15)
            ps = r.json().get("products", [])
        except Exception as e:
            print(f"PROBE {d}: no ({getattr(locals().get('r'),'status_code','-')} {type(e).__name__})"); continue
        try:
            cur = requests.get(f"https://{d}/cart.js", headers=REQUEST_HEADERS, timeout=15).json().get("currency")
        except Exception:
            cur = "?"
        sale = []
        for x in ps:
            for v in x.get("variants", []):
                a, b = parse_price(v.get("price")), parse_price(v.get("compare_at_price"))
                if a and b and b > a and v.get("available"):
                    sale.append((round(100 - a / b * 100), a, b, x["title"], x.get("product_type"), v.get("title"))); break
        sale.sort(reverse=True)
        print(f"PROBE {d} -> {r.url.split('/')[2]} {cur}: {len(ps)} products, {len(sale)} reduced; types {Counter(x.get('product_type') for x in ps).most_common(8)}; vendors {Counter(x.get('vendor') for x in ps).most_common(3)}")
        for q in sale[:7]:
            print("   ", q)

def main():
    with open(CONFIG_PATH) as f:
        config = json.load(f)
    shop_watches = config.get("shop_watches", [])
    if not shop_watches:
        print("No shop_watches configured in config.json - nothing to do.")
        return

    if "--list-sale-collections" in sys.argv:
        list_sale_collections(shop_watches)
        return

    global_exclude = config.get("global_exclude", [])
    global_exclude_words = config.get("global_exclude_words", [])
    exclude_words_keep = config.get("global_exclude_words_keep", [])
    next_sizes = {str(s).strip().lower() for s in config.get("next_sizes", [])}
    my_sizes = flatten_sizes(config.get("my_sizes")) - next_sizes
    require_my_size = config.get("shop_require_my_size", True)
    min_discount_pct = config.get("shop_min_discount_pct", 20)
    next_size_points = config.get("scoring", {}).get("next_size", -10)
    global_exclude_words = global_exclude_words + config.get("clothing_exclude_words", [])
    season = config.get("shop_sale_season")
    if in_sale_season(season, uk_now().date().isoformat()):
        config = {**config, **season}
        print(f"Sale season settings on until {season['until']}")
    feed_size = config.get("shop_feed_size", 60)
    max_per_brand = config.get("shop_max_per_brand", 2)
    max_per_shop = config.get("shop_max_per_shop", 20)

    history, bootstrap = load_history(SEEN_PATH)
    scan = history["scan"] + 1
    history["scan"] = scan
    now = int(time.time())
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()

    all_cards = []
    errors = []
    single_brand_shops = set()

    for shop in shop_watches:
        name = shop["name"]
        domain = shop["domain"]
        currency = shop.get("currency", "GBP")
        print(f"Checking (shop): {name} ({domain})")

        fetch = fetch_woo_products if shop.get("platform") == "woocommerce" else fetch_products
        products, truncated, err = fetch(domain)
        print(f"  {len(products)} products fetched")
        if err:
            print(f"  ! {err} - keeping the {len(products)} products already fetched")
            errors.append(f"{name} (partial: {err})" if products else name)
        if truncated:
            print(f"  ! catalogue truncated at {MAX_PAGES} pages")
            errors.append(f"{name} (catalogue truncated)")
        if not products:
            if not err:
                errors.append(name)
            continue

        sale_handles = fetch_sale_handles(domain, shop.get("sale_collections", []))

        prefix = f"shop-{domain}-"
        known_before = [k for k in history["items"] if k.startswith(prefix)]
        present = set()
        vendors = set()
        shop_cards = []
        marked_down = 0
        skipped = 0
        for product in products:
            try:
                if not in_scope(product, global_exclude, global_exclude_words, exclude_words_keep):
                    continue
                price = current_price(product)
                if price is None:
                    continue
                item_id = f"{prefix}{product.get('id')}"
                present.add(item_id)
                vendors.add((product.get("vendor") or "").strip().lower())
                entry = record_price(history, item_id, price, scan, now, bootstrap)
                card = build_card(product, domain, shop, entry, scan, now, my_sizes, sale_handles, currency,
                                  next_sizes=next_sizes, require_my_size=require_my_size,
                                  min_discount_pct=min_discount_pct, next_size_points=next_size_points)
                if card:
                    marked_down += 1
                    shop_cards.append(card)
            except Exception as e:  # one malformed product must not sink the shop
                skipped += 1
                print(f"  ! skipped one malformed product: {e}")

        if len(vendors) <= 2:
            single_brand_shops.add(name)

        # Forget products that have left a shop - but only after a complete,
        # healthy read of that shop, so a flaky response can't wipe history.
        if not err and not truncated and known_before and len(present) >= 0.8 * len(known_before):
            for k in known_before:
                if k not in present:
                    del history["items"][k]

        shop_cards = dedupe_families(shop_cards)
        off = sum(1 for c in shop_cards if c["off_menu"])
        print(f"  {len(present)} in scope, {marked_down} marked down, {len(shop_cards)} cards after colour-dedupe"
              f"{f', {off} off-menu' if sale_handles is not None or shop.get('off_menu_tags') else ''}")
        if skipped:
            print(f"  {skipped} product(s) skipped due to unexpected data")
        all_cards.extend(shop_cards)
        time.sleep(PAGE_DELAY)

    feed = build_feed(all_cards, feed_size=feed_size, min_per_shop=5,
                      max_per_brand=max_per_brand, single_brand_shops=single_brand_shops,
                      max_per_shop=max_per_shop)

    # One-off alert for off-menu + your size + at its lowest. `alerted` is
    # stored on the item's history line so the same item only pings once.
    alert = []
    for c in feed:
        entry = history["items"].get(c["id"])
        if entry and c["off_menu"] and c.get("size_tier") == "now" and c["at_low"] and not entry.get("alerted"):
            alert.append(c)
            entry["alerted"] = True
    notify_ntfy(ntfy_topic, alert)
    maybe_alert_discounts(ntfy_topic, all_cards, history, config, uk_now())

    dashboard = {"generated_at": now, "errors": errors, "feed": feed}
    DOCS_DIR.mkdir(exist_ok=True)
    with open(DATA_PATH, "w") as f:
        json.dump(dashboard, f, indent=2)
    save_history(SEEN_PATH, history)
    print(f"Done. {len(feed)} shop listings written, history now {len(history['items'])} items (scan #{scan}).")


if __name__ == "__main__":
    main()
