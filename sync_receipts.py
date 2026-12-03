import argparse
import hashlib
import re
import sqlite3
from pathlib import Path


DB_NAME = Path(__file__).resolve().parent / "kitchen_inventory.db"

NORMALIZATION_RULES = [
    ("butter", "Butter"),
    ("egg", "Eggs"),
    ("ground turkey", "Ground Turkey"),
    ("ground pork", "Ground Pork"),
    ("tofu", "Organic Tofu"),
    ("english muffin", "English Muffins"),
    ("sourdough", "Sourdough Bread"),
    ("pomegranate", "Pomegranate Juice"),
    ("plum juice", "Pomegranate Juice"),
    ("shredded wheat", "Shredded Wheat Cereal"),
    ("crispy oats", "Crispy Oats"),
    ("string cheese", "String Cheese"),
    ("cottage cheese", "Cottage Cheese"),
    ("coffee creamer", "Coffee Creamer"),
    ("lasagna", "Lasagna Noodles"),
    ("potato puffs", "Potato Puffs"),
    ("tater tots", "Potato Puffs"),
    ("pizza snacks", "Pizza Snacks"),
    ("supreme pizza", "Frozen Pizza"),
    ("chicken breast patties", "Chicken Patties"),
    ("french fried potatoes", "French Fries"),
    ("pork shoulder", "Boneless Pork Roast"),
    ("carnitas", "Boneless Pork Roast"),
    ("korma curry", "Korma Curry Sauce"),
    ("corn starch", "Corn Starch"),
    ("pasta sauce", "Pasta Sauce"),
    ("ginger", "Ginger"),
    ("banana", "Bananas"),
    ("cabbage", "Cabbage"),
    ("broccoli", "Broccoli"),
    ("raspberry", "Fresh Raspberries"),
    ("blackberry", "Blackberries"),
    ("cereal bar", "Cereal Bars"),
    ("pretzel", "Pretzels"),
    ("tortilla chips", "Tortilla Chips"),
]

COUNT_LINE = re.compile(r"^(\d+(?:\.\d+)?)\s*x\s*\$[\d,.]+$", re.IGNORECASE)
WEIGHT_LINE = re.compile(
    r"^([\d.]+)\s*(?:[li]bs?)\s*x\s*\$[\d,.]+$", re.IGNORECASE
)
PRICE_LINE = re.compile(r"^\$?[\d,]+\.\d{2}$")


def normalize_item_name(raw_name):
    name = raw_name.lower()
    for keyword, normalized in NORMALIZATION_RULES:
        if keyword in name:
            return normalized
    return raw_name.split(",")[0].title().strip()


def _is_receipt_metadata(line):
    lowered = line.lower().strip()
    return (
        lowered.startswith(("(", "adjustment:", "final item price:", "per lb"))
        or bool(PRICE_LINE.fullmatch(line.strip()))
    )


def parse_receipt_items(raw_text):
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    items = []

    for index, line in enumerate(lines):
        count_match = COUNT_LINE.fullmatch(line)
        weight_match = WEIGHT_LINE.fullmatch(line)
        if not count_match and not weight_match:
            continue

        title_index = index - 1
        while title_index >= 0 and _is_receipt_metadata(lines[title_index]):
            title_index -= 1
        if title_index < 0:
            continue

        quantity = float((count_match or weight_match).group(1))
        if quantity <= 0:
            continue
        name = normalize_item_name(lines[title_index])
        if name:
            items.append((name, quantity, "count" if count_match else "lbs"))

    return items


def process_raw_receipt_text(raw_text, db_path=DB_NAME, receipt_hash=None, source_name=None):
    items = parse_receipt_items(raw_text)
    if not items:
        return 0

    db_path = str(db_path)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        if receipt_hash:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS receipt_imports (
                    receipt_hash TEXT PRIMARY KEY,
                    source_name TEXT,
                    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    item_count INTEGER NOT NULL
                )
                """
            )
            if conn.execute(
                "SELECT 1 FROM receipt_imports WHERE receipt_hash = ?",
                (receipt_hash,),
            ).fetchone():
                conn.rollback()
                return 0

        for item_name, quantity, unit in items:
            existing = conn.execute(
                "SELECT id, quantity FROM inventory WHERE LOWER(item_name) = ?",
                (item_name.lower(),),
            ).fetchone()
            if existing:
                current_quantity = existing["quantity"] or 0
                conn.execute(
                    "UPDATE inventory SET quantity = ? WHERE id = ?",
                    (current_quantity + quantity, existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO inventory (category, item_name, quantity, unit)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("Pantry / Delivered", item_name, quantity, unit),
                )

        if receipt_hash:
            conn.execute(
                """
                INSERT INTO receipt_imports (receipt_hash, source_name, item_count)
                VALUES (?, ?, ?)
                """,
                (receipt_hash, source_name, len(items)),
            )
        conn.commit()
        return len(items)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Import grocery items from OCR text saved in a text file."
    )
    parser.add_argument("receipt_text", help="Path to a plain-text OCR receipt")
    args = parser.parse_args()
    receipt_path = Path(args.receipt_text)
    raw_text = receipt_path.read_text(encoding="utf-8")
    receipt_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    count = process_raw_receipt_text(
        raw_text,
        receipt_hash=receipt_hash,
        source_name=receipt_path.name,
    )
    if count == 0:
        raise SystemExit(
            "No new items imported (the receipt may be a duplicate or have no recognized line items)."
        )
    print(f"Imported {count} receipt line items.")
