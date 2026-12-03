import asyncio

from scraper_playwright import log_scraper_status, scrape_all_areas


UNSUPPORTED_STORES = ("Walmart", "Central Market")


async def main():
    aldi_success = await scrape_all_areas()

    for store in UNSUPPORTED_STORES:
        message = "No live weekly-flyer extractor is configured for this store."
        log_scraper_status(store, "FAILED", message)
        print(f"[!] {store}: {message}")

    return 0 if aldi_success else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
