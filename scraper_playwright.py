import asyncio
import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright


DB_PATH = Path(__file__).resolve().with_name("kitchen_inventory.db")
ALDI_URL = "https://www.aldi.us/store/aldi/collections/rc-flyer-weekly"
CARD_SELECTOR = '[data-item-card="true"]'
try:
    from grocery_config import ALDI_AREAS
except ModuleNotFoundError as error:
    if error.name != "grocery_config":
        raise
    ALDI_AREAS = ()
CURRENT_PRICE_RE = re.compile(
    r"Current price:\s*\$([0-9][0-9,]*(?:\.\d{2})?)", re.IGNORECASE
)
UNIT_PRICE_RE = re.compile(
    r"\$([0-9][0-9,]*(?:\.\d{2})?)\s*/\s*(lb)\b", re.IGNORECASE
)
MONTH_PATTERN = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
    r"Dec(?:ember)?)"
)
AD_DATES_RE = re.compile(
    rf"Weekly Ad\s+({MONTH_PATTERN})\s+(\d{{1,2}})\s*[-–]\s*"
    rf"(?:(\w+)\s+)?(\d{{1,2}})",
    re.IGNORECASE,
)


def month_number(name):
    for month_format in ("%B", "%b"):
        try:
            return datetime.strptime(name, month_format).month
        except ValueError:
            pass
    raise ValueError(f"Unrecognized flyer month: {name}")


def parse_ad_end_date(text, today=None):
    match = AD_DATES_RE.search(text)
    if not match:
        return None

    start_month_name, _, end_month_name, end_day = match.groups()
    start_month = month_number(start_month_name)
    end_month = month_number(end_month_name) if end_month_name else start_month
    today = today or date.today()
    end_year = today.year + (1 if end_month < start_month else 0)
    return date(end_year, end_month, int(end_day)).isoformat()


def parse_card_price(card_text, price_label):
    unit_price = UNIT_PRICE_RE.search(card_text)
    if unit_price:
        return float(unit_price.group(1).replace(",", "")), "lb"

    current_price = CURRENT_PRICE_RE.search(price_label)
    if current_price:
        return float(current_price.group(1).replace(",", "")), "package"
    return None


def ensure_location_column(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sales)")}
    if "location" not in columns:
        conn.execute("ALTER TABLE sales ADD COLUMN location TEXT")


def save_scraped_deals(store_name, location, deals_list, valid_until):
    if not deals_list:
        raise ValueError("Refusing to replace live deals with an empty result.")
    if not valid_until:
        raise ValueError("Flyer expiration date could not be verified.")

    with sqlite3.connect(DB_PATH) as conn:
        ensure_location_column(conn)
        conn.execute(
            """
            DELETE FROM sales
            WHERE store = ? AND location = ? AND source_type = 'automated'
            """,
            (store_name, location),
        )
        conn.executemany(
            """
            INSERT INTO sales
                (store, item_name, sale_price, regular_price, unit,
                 valid_until, source_type, location)
            VALUES (?, ?, ?, NULL, ?, ?, 'automated', ?)
            """,
            [
                (store_name, name, price, unit, valid_until, location)
                for name, price, unit in deals_list
            ],
        )
    print(
        f"[+] Saved {len(deals_list)} verified {store_name} offers for {location} "
        f"(valid through {valid_until})."
    )


def clear_legacy_aldi_deals():
    with sqlite3.connect(DB_PATH) as conn:
        ensure_location_column(conn)
        conn.execute(
            """
            DELETE FROM sales
            WHERE store = 'ALDI' AND location IS NULL AND source_type = 'automated'
            """
        )


def log_scraper_status(store, status, error_message=None):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO scraper_logs
                (store, status, last_attempt, error_message)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            """,
            (store, status, error_message),
        )


def _update_query_url(parts, params, variables):
    params["variables"] = [json.dumps(variables, separators=(",", ":"))]
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urlencode(params, doseq=True),
            parts.fragment,
        )
    )


def _location_route(postal_code, coordinates, state):
    async def handle(route):
        request = route.request
        parts = urlsplit(request.url)
        params = parse_qs(parts.query)
        operation = params.get("operationName", [""])[0]
        if "variables" not in params:
            await route.continue_()
            return

        try:
            variables = json.loads(params["variables"][0])
        except (TypeError, ValueError):
            await route.continue_()
            return

        if operation == "DefaultShop":
            variables["postalCode"] = postal_code
            variables["coordinates"] = coordinates
            try:
                response = await route.fetch(
                    url=_update_query_url(parts, params, variables)
                )
                body = await response.json()
                default_shop = body.get("data", {}).get("defaultShop") or {}
                if response.status >= 400 or not default_shop.get("id"):
                    state["error"] = "ALDI did not resolve a shop for this ZIP code."
                else:
                    state["shop_id"] = default_shop["id"]
                    state["retailer_location_id"] = default_shop.get(
                        "retailerLocationId"
                    )
                state["shop_ready"].set()
                await route.fulfill(response=response)
            except Exception as error:
                state["error"] = f"Could not resolve the ALDI shop: {error}"
                state["shop_ready"].set()
                await route.abort()
            return

        changed = False
        if "postalCode" in variables:
            variables["postalCode"] = postal_code
            changed = True
        if "coordinates" in variables:
            variables["coordinates"] = coordinates
            changed = True

        if any(key in variables for key in ("shopId", "shopIds")):
            try:
                await asyncio.wait_for(state["shop_ready"].wait(), timeout=30)
            except asyncio.TimeoutError:
                state["error"] = "ALDI shop lookup timed out."
                await route.abort()
                return

            if state["error"]:
                await route.abort()
                return
            if "shopId" in variables:
                variables["shopId"] = state["shop_id"]
                changed = True
            if "shopIds" in variables:
                variables["shopIds"] = [
                    state["shop_id"] for _ in variables["shopIds"]
                ]
                changed = True

        if "retailerLocationId" in variables and state["retailer_location_id"]:
            variables["retailerLocationId"] = state["retailer_location_id"]
            changed = True
        if "retailerLocationIds" in variables and state["retailer_location_id"]:
            variables["retailerLocationIds"] = [
                state["retailer_location_id"]
                for _ in variables["retailerLocationIds"]
            ]
            changed = True

        if operation == "CollectionProducts":
            state["collection_request_verified"] = (
                variables.get("postalCode") == postal_code
                and variables.get("shopId") == state["shop_id"]
            )

        if not changed:
            await route.continue_()
            return

        response = await route.fetch(
            url=_update_query_url(parts, params, variables)
        )
        await route.fulfill(response=response)

    return handle


async def _scrape_area_page(page, location, postal_code, state):
    await page.goto(ALDI_URL, timeout=60000, wait_until="domcontentloaded")
    cards_locator = page.locator(CARD_SELECTOR)
    await cards_locator.first.wait_for(state="attached", timeout=45000)
    await asyncio.wait_for(state["shop_ready"].wait(), timeout=30)
    if state["error"]:
        raise ValueError(state["error"])
    if not state["collection_request_verified"]:
        raise ValueError(f"ALDI did not confirm flyer data for ZIP {postal_code}.")

    for _ in range(30):
        load_more = page.locator("button").filter(
            has_text=re.compile(r"^Load More$", re.I)
        )
        if not await load_more.count():
            break

        previous_count = await cards_locator.count()
        await load_more.last.evaluate("(button) => button.click()")
        try:
            await page.wait_for_function(
                """previous => (
                    document.querySelectorAll('[data-item-card="true"]').length > previous ||
                    !Array.from(document.querySelectorAll('button'))
                        .some(button => button.innerText.trim().toLowerCase() === 'load more')
                )""",
                arg=previous_count,
                timeout=15000,
            )
        except PlaywrightTimeoutError as error:
            raise ValueError(
                "ALDI did not load another flyer page after Load More."
            ) from error

        if await cards_locator.count() <= previous_count:
            break
    else:
        if await page.locator("button").filter(
            has_text=re.compile(r"^Load More$", re.I)
        ).count():
            raise ValueError("Reached the flyer page limit before all offers loaded.")

    headings = await page.locator("h1, h2").all_text_contents()
    flyer_text = "\n".join([await page.title(), *headings])
    valid_until = parse_ad_end_date(flyer_text)
    if not valid_until:
        raise ValueError("Could not read the weekly ad's expiration date.")

    deals = []
    seen_names = set()
    for index in range(await cards_locator.count()):
        card = cards_locator.nth(index)
        name = (await card.locator("h3").first.text_content() or "").strip()
        if not name or name.casefold() in seen_names:
            continue

        card_text = await card.inner_text()
        price_labels = await card.locator(".screen-reader-only").all_text_contents()
        price = parse_card_price(card_text, "\n".join(price_labels))
        if price is None or price[0] <= 0:
            continue

        deals.append((name, price[0], price[1]))
        seen_names.add(name.casefold())

    if not deals:
        raise ValueError("The page loaded, but no real product cards and prices were found.")

    area = f"{location} ({postal_code})"
    save_scraped_deals("ALDI", area, deals, valid_until)
    log_scraper_status(
        f"ALDI - {area}",
        "SUCCESS",
        f"Fetched {len(deals)} live offers; valid through {valid_until}.",
    )
    print(f"[+] ALDI flyer for {postal_code}: {await page.title()}")
    return True


async def scrape_aldi_area(location, postal_code, coordinates):
    log_key = f"ALDI - {location} ({postal_code})"
    state = {
        "shop_id": None,
        "retailer_location_id": None,
        "shop_ready": asyncio.Event(),
        "collection_request_verified": False,
        "error": None,
    }

    try:
        print(f"[*] Fetching ALDI weekly ad for {location} ({postal_code})...")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                channel="msedge",
                headless=True,
            )
            page = await browser.new_page(
                locale="en-US",
                timezone_id="America/Chicago",
                viewport={"width": 1280, "height": 1000},
            )
            await page.route(
                "**/graphql*",
                _location_route(postal_code, coordinates, state),
            )
            try:
                return await _scrape_area_page(page, location, postal_code, state)
            finally:
                await page.unroute_all(behavior="ignoreErrors")
                await page.close()
                await browser.close()
    except Exception as error:
        message = f"{type(error).__name__}: {error}"
        print(f"[!] {log_key} flyer scrape failed: {message}")
        log_scraper_status(log_key, "FAILED", message)
        return False


async def scrape_all_areas():
    if not ALDI_AREAS:
        message = (
            "No ALDI areas are configured. Copy grocery_config.example.py to "
            "grocery_config.py and set the area ZIP codes and coordinates."
        )
        log_scraper_status("ALDI", "FAILED", message)
        print(f"[!] {message}")
        return False

    results = []
    for location, postal_code, coordinates in ALDI_AREAS:
        results.append(
            await scrape_aldi_area(location, postal_code, coordinates)
        )

    if all(results):
        clear_legacy_aldi_deals()
        log_scraper_status(
            "ALDI",
            "SUCCESS",
            "Fetched live offers for all configured areas.",
        )
        return True

    failed_areas = [
        postal_code
        for (location, postal_code, coordinates), success in zip(ALDI_AREAS, results)
        if not success
    ]
    log_scraper_status(
        "ALDI",
        "FAILED",
        "Flyer scrape failed for ZIP(s): " + ", ".join(failed_areas),
    )
    return False


async def main():
    return await scrape_all_areas()


if __name__ == "__main__":
    asyncio.run(main())
