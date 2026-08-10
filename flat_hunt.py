#!/usr/bin/env python3
"""
London Flat Hunt Bot
---------------------
Scrapes Rightmove for new 1-bed furnished flats in SE16 / SE8 / SE1 under a
price cap, sends each new listing's description to a cheap Claude model for
extraction + grading, and emails a ranked digest.

Run modes:
    python flat_hunt.py            normal run: scrape, analyze, email, save state
    python flat_hunt.py --debug    scrape + resolve locations only, print results,
                                    send nothing, change nothing (use this first)

Required env vars (normal run):
    ANTHROPIC_API_KEY
    GMAIL_USER
    GMAIL_APP_PASSWORD
    DIGEST_TO_EMAIL   (optional, defaults to GMAIL_USER)

NOTE ON FRAGILITY: Rightmove has no public API. This script reads the
__NEXT_DATA__ / window.PAGE_MODEL JSON blobs Rightmove embeds in its own
pages, which is the same technique every scraping guide uses. Rightmove can
change this at any time without notice — if a run finds zero results across
all areas, that's the first thing to check (run with --debug and inspect
the output, or dump raw JSON — see resolve_location_identifier /
search_rightmove).
"""

import html
import json
import logging
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from bs4 import BeautifulSoup

try:
    import anthropic
except ImportError:
    anthropic = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("flat_hunt")

# ---------------------------------------------------------------------------
# Config — edit these to change the search
# ---------------------------------------------------------------------------
AREAS = ["SE16", "SE8", "SE1"]
MAX_PRICE = 1500
MAX_BEDROOMS = 1
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_listings.json")
ANTHROPIC_MODEL = "claude-haiku-4-5-20251001"  # cheap model, good enough for extraction/grading
REQUEST_DELAY_SECONDS = 1.5  # politeness delay between Rightmove requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}


# ---------------------------------------------------------------------------
# Location resolution — turns "SE16" into a Rightmove locationIdentifier
# ---------------------------------------------------------------------------
def resolve_location_identifier(query: str) -> str | None:
    """Resolve an outcode/postcode/area name to a Rightmove locationIdentifier
    via Rightmove's own search-box typeahead endpoint."""
    url = "https://los.rightmove.co.uk/typeahead"
    try:
        resp = requests.get(url, params={"query": query, "limit": 5}, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        log.error("Typeahead lookup failed for %r: %s", query, e)
        return None

    matches = data.get("matches") or data.get("results") or []
    if not matches:
        log.warning("No typeahead matches for %r — raw response: %s", query, str(data)[:300])
        return None

    # Prefer an exact OUTCODE match on the query itself
    for m in matches:
        m_type = m.get("type", "")
        display = (m.get("displayName") or m.get("name") or "").upper()
        if m_type.upper() == "OUTCODE" and display.startswith(query.upper()):
            return f"{m_type.upper()}^{m.get('id')}"

    # Fall back to the top match, whatever type it is
    top = matches[0]
    m_type = (top.get("type") or "REGION").upper()
    m_id = top.get("id")
    if m_id is None:
        return None
    return f"{m_type}^{m_id}"


# ---------------------------------------------------------------------------
# Search — fetch listings for one resolved location
# ---------------------------------------------------------------------------
def _find_property_list(obj):
    """Recursively search parsed page JSON for the list of property records.
    Rightmove's search page structure isn't public and can shift, so instead
    of hardcoding a JSON path this walks the tree looking for a list of
    dicts that look like property records (has an id + price/address)."""
    if isinstance(obj, list):
        if obj and isinstance(obj[0], dict) and "id" in obj[0] and (
            "price" in obj[0] or "displayAddress" in obj[0]
        ):
            return obj
        for item in obj:
            found = _find_property_list(item)
            if found:
                return found
    elif isinstance(obj, dict):
        for v in obj.values():
            found = _find_property_list(v)
            if found:
                return found
    return None


def search_rightmove(location_identifier: str) -> list[dict]:
    """Fetch the first page of search results for a resolved location."""
    params = {
        "locationIdentifier": location_identifier,
        "maxBedrooms": MAX_BEDROOMS,
        "maxPrice": MAX_PRICE,
        "propertyTypes": "flat",
        "letFurnishType": "furnished",
        "includeLetAgreed": "false",
        "sortType": "6",  # newest listed first
    }
    url = "https://www.rightmove.co.uk/property-to-rent/find.html"
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        log.error("Search request failed for %s: %s", location_identifier, e)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")

    # Rightmove's Next.js search page embeds results in __NEXT_DATA__.
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        log.warning(
            "No __NEXT_DATA__ script found for %s — Rightmove markup may have "
            "changed. Run with --debug and inspect the raw HTML.",
            location_identifier,
        )
        return []

    try:
        data = json.loads(script.string)
    except json.JSONDecodeError as e:
        log.error("Failed to parse __NEXT_DATA__ JSON: %s", e)
        return []

    results = _find_property_list(data)
    if results is None:
        log.warning("Could not locate a property list inside __NEXT_DATA__ for %s.", location_identifier)
        return []
    return results


def normalize_listing(raw: dict) -> dict | None:
    """Turn a raw Rightmove property record into our flat internal shape."""
    prop_id = raw.get("id")
    if prop_id is None:
        return None

    url_path = raw.get("propertyUrl") or f"/properties/{prop_id}"
    full_url = f"https://www.rightmove.co.uk{url_path}" if url_path.startswith("/") else url_path

    price_amount = None
    price_field = raw.get("price")
    if isinstance(price_field, dict):
        price_amount = price_field.get("amount")
    elif isinstance(price_field, (int, float)):
        price_amount = price_field
    if price_amount is None:
        display_prices = raw.get("displayPrices") or []
        if display_prices and isinstance(display_prices[0], dict):
            price_amount = display_prices[0].get("displayPrice")

    return {
        "id": str(prop_id),
        "url": full_url,
        "address": raw.get("displayAddress", "Address not given"),
        "price_raw": price_amount,
        "bedrooms": raw.get("bedrooms"),
        "summary": raw.get("summary", "") or "",
        "platform": "Rightmove",
    }


def fetch_full_description(listing_url: str) -> str:
    """Fetch a listing's own page and pull the full description out of the
    embedded window.PAGE_MODEL JSON blob."""
    try:
        resp = requests.get(listing_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        log.warning("Could not fetch listing page %s: %s", listing_url, e)
        return ""

    soup = BeautifulSoup(resp.text, "html.parser")
    for script in soup.find_all("script"):
        text = script.string or ""
        if "PAGE_MODEL" not in text:
            continue
        marker = "window.PAGE_MODEL ="
        idx = text.find(marker)
        if idx == -1:
            continue
        start = idx + len(marker)
        depth, started, end = 0, False, None
        for i, ch in enumerate(text[start:], start=start):
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
                if started and depth == 0:
                    end = i + 1
                    break
        if end is None:
            continue
        try:
            page_model = json.loads(text[start:end])
        except json.JSONDecodeError:
            continue
        desc = (
            page_model.get("propertyData", {}).get("text", {}).get("description", "")
        )
        if desc:
            return html.unescape(re.sub(r"<[^>]+>", " ", desc)).strip()
    return ""


# ---------------------------------------------------------------------------
# Claude analysis
# ---------------------------------------------------------------------------
ANALYSIS_SYSTEM_PROMPT = (
    "You are screening London rental listings for a tenant. Extract structured "
    "facts from the listing text and return ONLY valid JSON — no markdown "
    "fences, no preamble, no trailing text. Schema:\n"
    "{\n"
    '  "rent_pcm": number or null,\n'
    '  "deposit": number or null,\n'
    '  "nearest_station": string or null,\n'
    '  "walk_minutes": number or null,\n'
    '  "has_dishwasher": true | false | null,\n'
    '  "has_shower": true | false | null,\n'
    '  "ground_floor": true | false | null,\n'
    '  "double_glazed": true | false | null,\n'
    '  "pros": [string, string],\n'
    '  "cons": [string, string],\n'
    '  "grade": number,  // 1-10, value for money and fit for a single professional tenant\n'
    '  "grade_reason": string  // one sentence\n'
    "}\n"
    "Base every field only on the text given. Use null if the text doesn't say — never guess."
)


def analyze_listing(client, listing: dict, description: str) -> dict:
    body_text = description or listing.get("summary", "")
    prompt = (
        f"Address: {listing['address']}\n"
        f"Advertised price: {listing['price_raw']}\n"
        f"Bedrooms: {listing['bedrooms']}\n"
        f"Platform: {listing['platform']}\n"
        f"URL: {listing['url']}\n\n"
        f"Listing text:\n{body_text[:4000]}"
    )
    try:
        resp = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=500,
            system=ANALYSIS_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = "".join(block.text for block in resp.content if hasattr(block, "text")).strip()
        raw_text = re.sub(r"^```(json)?|```$", "", raw_text.strip(), flags=re.MULTILINE).strip()
        return json.loads(raw_text)
    except Exception as e:
        log.error("Claude analysis failed for %s: %s", listing["url"], e)
        return {}


# ---------------------------------------------------------------------------
# State (dedupe across runs)
# ---------------------------------------------------------------------------
def load_seen() -> set:
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE) as f:
                data = json.load(f)
            return set(data.get("seen_ids", []))
        except (json.JSONDecodeError, OSError) as e:
            log.warning("Could not read %s (%s) — starting with empty state.", SEEN_FILE, e)
    return set()


def save_seen(seen: set) -> None:
    with open(SEEN_FILE, "w") as f:
        json.dump(
            {"seen_ids": sorted(seen), "updated": datetime.now(timezone.utc).isoformat()},
            f,
            indent=2,
        )


# ---------------------------------------------------------------------------
# Email digest
# ---------------------------------------------------------------------------
def build_email_html(results: list[dict]) -> str:
    if not results:
        return "<p>No new matching listings today.</p>"

    results = sorted(results, key=lambda r: (r["analysis"].get("grade") or 0), reverse=True)
    cards = []
    for r in results:
        listing, a = r["listing"], r["analysis"]
        pros = ", ".join(a.get("pros") or []) or "—"
        cons = ", ".join(a.get("cons") or []) or "—"
        cards.append(f"""
        <div style="border:1px solid #ddd;border-radius:8px;padding:14px;margin-bottom:14px;font-family:Arial,sans-serif;">
          <h3 style="margin:0 0 6px;"><a href="{listing['url']}">{listing['address']}</a></h3>
          <p style="margin:2px 0;">£{listing['price_raw']} pcm &middot; {listing['platform']} &middot; <b>Grade: {a.get('grade', '?')}/10</b></p>
          <p style="margin:2px 0;">Nearest station: {a.get('nearest_station', '?')} ({a.get('walk_minutes', '?')} min walk)</p>
          <p style="margin:2px 0;">Dishwasher: {a.get('has_dishwasher')} &middot; Shower: {a.get('has_shower')} &middot; Ground floor: {a.get('ground_floor')} &middot; Double glazed: {a.get('double_glazed')}</p>
          <p style="margin:6px 0 2px;"><b>Pros:</b> {pros}</p>
          <p style="margin:2px 0 6px;"><b>Cons:</b> {cons}</p>
          <p style="margin:0;font-style:italic;color:#555;">{a.get('grade_reason', '')}</p>
        </div>
        """)
    return "\n".join(cards)


def send_email(subject: str, html_body: str) -> None:
    gmail_user = os.environ["GMAIL_USER"]
    gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
    to_addr = os.environ.get("DIGEST_TO_EMAIL", gmail_user)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_addr
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_user, gmail_pass)
        server.sendmail(gmail_user, [to_addr], msg.as_string())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    debug = "--debug" in sys.argv

    if not debug:
        if anthropic is None:
            raise SystemExit("anthropic package not installed — pip install -r requirements.txt")
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise SystemExit("ANTHROPIC_API_KEY not set")
        client = anthropic.Anthropic(api_key=api_key)
    else:
        client = None

    seen = load_seen()
    new_results = []

    for area in AREAS:
        loc_id = resolve_location_identifier(area)
        if not loc_id:
            log.warning("Could not resolve a locationIdentifier for %s — skipping.", area)
            continue
        log.info("%s -> %s", area, loc_id)

        raw_listings = search_rightmove(loc_id)
        log.info("%s: %d raw results from Rightmove", area, len(raw_listings))
        time.sleep(REQUEST_DELAY_SECONDS)

        for raw in raw_listings:
            listing = normalize_listing(raw)
            if not listing:
                continue
            if listing["id"] in seen:
                continue

            if debug:
                print(json.dumps(listing, indent=2))
                continue

            description = fetch_full_description(listing["url"])
            time.sleep(REQUEST_DELAY_SECONDS)
            analysis = analyze_listing(client, listing, description)
            new_results.append({"listing": listing, "analysis": analysis})
            seen.add(listing["id"])

    if debug:
        log.info("Debug mode: no email sent, seen_listings.json not updated.")
        return

    today = datetime.now().strftime("%d %b %Y")
    subject = f"London Flat Hunt — {today} — {len(new_results)} new listing(s)"
    send_email(subject, build_email_html(new_results))
    log.info("Email sent: %d new listing(s)", len(new_results))

    save_seen(seen)


if __name__ == "__main__":
    main()
