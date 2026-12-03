# Home Chef Grocery App

A local-first grocery and meal-planning app built to help households spend less
and make dinner decisions easier. It combines pantry inventory, selected sale
items, receipt imports, and saved recipes in one place.

> **Project status:** Personal project in active development. This repository
> does not include a hosted demo. The app is designed to run on your own
> computer. Use this `grocery_app` folder as the repository root; do not
> publish the parent Command Center folder.

## What it does

- **Track kitchen inventory** by item, category, quantity, and unit.
- **Import grocery receipts** from a watched folder using local Tesseract OCR.
  Duplicate receipts are detected; Ollama is not required.
- **Fetch ALDI weekly offers** for configured store areas, then add selected
  deals to the shopping list.
- **Build a shopping list** from low-stock inventory and selected flyer deals.
- **Match saved recipes** against pantry items and selected shopping-list items.
  Recipes are ranked to put the most cookable options first.
- **Import recipe ingredients** from public recipe pages that provide
  structured recipe data, while linking back to the original for directions.

Walmart and Central Market flyer extractors are not implemented. Recipe
suggestions are based on recipes already in the library; the app does not
automatically search for or generate new recipes.

## How it fits together

```mermaid
flowchart LR
    Receipt[Receipt image] --> OCR[Local Tesseract OCR]
    OCR --> DB[(Local SQLite database)]
    Flyer[ALDI flyer] --> Scraper[Playwright scraper]
    Scraper --> DB
    Pantry[Pantry inventory] --> Match[Recipe matching]
    Shopping[Selected shopping deals] --> Match
    DB --> Match
    Match --> Recipes[Saved recipe library]
    DB --> List[Shopping list]
```

## Run locally

Requirements: Python 3.10 or newer. Microsoft Edge is required for the flyer
scraper. Receipt OCR requires the separate Tesseract application; without it,
the web app still starts, but automatic receipt processing is unavailable.

From this directory:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). To enable receipt
processing on Windows, install Tesseract with:

```powershell
winget install --id UB-Mannheim.TesseractOCR --exact
```

Put JPG, PNG, or supported HEIC receipts in `receipt_drop`. Successfully
imported images move to `receipt_processed`. Both folders and the SQLite
database are created beside the app and are intentionally excluded from Git.
If Tesseract is installed somewhere nonstandard, set `TESSERACT_CMD` to its
executable path before starting the app.

### Refresh ALDI offers

Configure your own store ZIP codes and coordinates before running the scraper.
Copy `grocery_config.example.py` to `grocery_config.py` and edit `ALDI_AREAS`;
the private configuration file is excluded from Git.

```powershell
if (-not (Test-Path .\grocery_config.py)) {
    Copy-Item .\grocery_config.example.py .\grocery_config.py
}
python run_scrapers.py
```

The scraper uses Microsoft Edge through Playwright and needs an internet
connection. It saves offers only after it verifies product cards, prices, and
the flyer end date. A Windows Task Scheduler job is configured on the original
development computer; cloned copies do not inherit that schedule.

### Run tests

```powershell
python -m unittest discover -s tests -v
```

GitHub Actions runs this focused test suite for pushes and pull requests.

## Privacy and security

- Inventory, receipts, and deal selections are stored locally in
  `kitchen_inventory.db`; receipt images stay in local folders.
- Do not commit receipts, the database, personal inventory exports, `.env`
  files, or machine-specific service configuration.
- `.gitignore` excludes the local database, receipt folders, virtual
  environments, and the personal Linux service file.
- The app binds to `127.0.0.1` and uses Flask's development server. It has no
  user authentication and is **not intended to be exposed to the internet or
  an untrusted network**.
- Recipe imports fetch public HTTPS pages that contain structured recipe data.
  Recipe text and site availability vary by source.

## For contributors

The web app is in `app.py`; receipt handling is in `watch_receipts.py`; flyer
collection is in `scraper_playwright.py`. `requirements.txt` lists Python
dependencies. Household-specific seed data and older experimental scripts are
intentionally excluded.

## License

The project is under the custom **Home Chef Grocery App Non-Commercial
License** in `LICENSE`. Personal and other non-commercial use is allowed;
commercial use requires prior written permission. This is a source-available
license, not an OSI-approved open-source license. The license covers only
material owned by the copyright holder, not third-party content, trademarks,
or recipe-site content.
