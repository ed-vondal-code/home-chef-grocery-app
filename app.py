from flask import Flask, abort, flash, render_template_string, request, redirect, url_for
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import urllib.parse
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
import requests
from watch_receipts import start_receipt_watcher

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
DB_NAME = Path(__file__).resolve().with_name("kitchen_inventory.db")

CATEGORIES = [
    "Produce",
    "Dairy & Refrigerated",
    "Meat & Seafood",
    "Breads & Bakery",
    "Grains & Pasta",
    "Canned & Condiments",
    "Freezer Items",
    "Snacks & Sweets",
    "Beverages",
    "Baking Supplies",
    "Pantry Staples"
]

def normalize_food_name(name):
    normalized = re.sub(r"[^a-z0-9]+", " ", name.casefold()).strip()
    words = []
    for word in normalized.split():
        if len(word) > 4 and word.endswith("ies"):
            word = word[:-3] + "y"
        elif len(word) > 4 and word.endswith(("ches", "shes", "xes", "zes", "oes")):
            word = word[:-2]
        elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            word = word[:-1]
        words.append(word)
    return " ".join(words)


def _validate_recipe_url(url):
    parsed = urlsplit((url or "").strip())
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Enter a public HTTPS recipe page URL.")
    try:
        port = parsed.port or 443
        addresses = {
            result[4][0].split("%", 1)[0]
            for result in socket.getaddrinfo(
                parsed.hostname, port, type=socket.SOCK_STREAM
            )
        }
    except (OSError, ValueError) as error:
        raise ValueError("The recipe page host could not be verified.") from error
    if not addresses or any(
        not ipaddress.ip_address(address).is_global for address in addresses
    ):
        raise ValueError("Recipe imports are limited to public internet hosts.")
    return parsed.geturl()


def _fetch_recipe_page(url):
    url = _validate_recipe_url(url)
    response = requests.get(
        url,
        headers={"User-Agent": "GroceryAppRecipeImporter/1.0"},
        timeout=(3, 10),
        allow_redirects=False,
        stream=True,
    )
    try:
        if 300 <= response.status_code < 400:
            raise ValueError("The recipe page redirected; enter its final HTTPS URL.")
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
            raise ValueError("The recipe URL did not return an HTML page.")
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > 3_000_000:
            raise ValueError("The recipe page is too large to import.")
        chunks = []
        total_size = 0
        for chunk in response.iter_content(chunk_size=65536):
            total_size += len(chunk)
            if total_size > 3_000_000:
                raise ValueError("The recipe page is too large to import.")
            chunks.append(chunk)
        html = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
        return url, html
    finally:
        response.close()


def _find_structured_recipe(soup):
    def recipes_in(value):
        if isinstance(value, list):
            for entry in value:
                yield from recipes_in(entry)
        elif isinstance(value, dict):
            recipe_type = value.get("@type", [])
            if isinstance(recipe_type, str):
                recipe_type = [recipe_type]
            if any(
                str(type_name).rsplit("/", 1)[-1].rsplit("#", 1)[-1] == "Recipe"
                for type_name in recipe_type
            ):
                yield value
            for child in value.values():
                if isinstance(child, (dict, list)):
                    yield from recipes_in(child)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        recipe = next(recipes_in(data), None)
        if recipe:
            return recipe
    return None


def _parse_recipe_ingredient(line):
    amount_pattern = r"(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"
    match = re.match(
        rf"^\s*{amount_pattern}(?:\s+([A-Za-z]+))?\s+(.+?)\s*$", line
    )
    if not match:
        return line.strip(), 1.0, ""

    amount_text, possible_unit, ingredient = match.groups()
    try:
        if " " in amount_text:
            whole, fraction = amount_text.split()
            numerator, denominator = fraction.split("/")
            quantity = float(whole) + float(numerator) / float(denominator)
        elif "/" in amount_text:
            numerator, denominator = amount_text.split("/")
            quantity = float(numerator) / float(denominator)
        else:
            quantity = float(amount_text)
    except (ValueError, ZeroDivisionError):
        return line.strip(), 1.0, ""

    units = {
        "cup", "cups", "c", "tablespoon", "tablespoons", "tbsp", "tbs",
        "teaspoon", "teaspoons", "tsp", "ounce", "ounces", "oz", "pound",
        "pounds", "lb", "lbs", "gram", "grams", "g", "kilogram", "kg",
        "milliliter", "milliliters", "ml", "liter", "liters", "l",
        "pinch", "clove", "cloves", "can", "cans", "package", "packages",
        "pkg", "slice", "slices",
    }
    if possible_unit and possible_unit.casefold() in units:
        return ingredient.strip(), quantity, possible_unit
    if possible_unit and possible_unit.casefold() in {"large", "medium", "small"}:
        return ingredient.strip(), quantity, ""
    if possible_unit:
        ingredient = f"{possible_unit} {ingredient}"
    return ingredient.strip(), quantity, ""


def get_db_connection():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn

def init_hybrid_tables():
    conn = get_db_connection()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT,
            item_name TEXT NOT NULL,
            brand_variant TEXT,
            known_size TEXT,
            quantity REAL DEFAULT 1.0,
            unit TEXT DEFAULT 'count'
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL,
            item_name TEXT NOT NULL,
            sale_price REAL NOT NULL,
            regular_price REAL,
            unit TEXT,
            valid_until TEXT,
            source_type TEXT DEFAULT 'automated',
            location TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS shopping_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_name TEXT COLLATE NOCASE NOT NULL,
            store TEXT NOT NULL,
            location TEXT NOT NULL DEFAULT '',
            sale_price REAL,
            unit TEXT,
            valid_until TEXT,
            source_type TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (item_name, store, location)
        )
    ''')
    sales_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(sales)").fetchall()
    }
    if "location" not in sales_columns:
        conn.execute("ALTER TABLE sales ADD COLUMN location TEXT")
    conn.execute('''
        CREATE TABLE IF NOT EXISTS scraper_logs (
            store TEXT PRIMARY KEY,
            status TEXT,
            last_attempt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            error_message TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            category TEXT,
            instructions TEXT,
            source_url TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS recipe_ingredients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER,
            item_name TEXT NOT NULL,
            required_qty REAL NOT NULL,
            required_unit TEXT,
            FOREIGN KEY (recipe_id) REFERENCES recipes (id) ON DELETE CASCADE
        )
    ''')
    recipe_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(recipes)").fetchall()
    }
    if "source_url" not in recipe_columns:
        conn.execute("ALTER TABLE recipes ADD COLUMN source_url TEXT")
    ingredient_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(recipe_ingredients)").fetchall()
    }
    if "required_unit" not in ingredient_columns:
        conn.execute("ALTER TABLE recipe_ingredients ADD COLUMN required_unit TEXT")
    conn.commit()
    conn.close()

BASE_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>{{ title }}</title>
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css">
</head>
<body class="bg-light">
    <nav class="navbar navbar-expand-lg navbar-dark bg-dark mb-4">
        <div class="container">
            <a class="navbar-brand" href="/inventory">🍳 Kitchen Manager</a>
            <div class="navbar-nav">
                <a class="nav-link" href="/inventory">Inventory</a>
                <a class="nav-link" href="/shopping-list">Shopping List</a>
                <a class="nav-link" href="/recipes">Recipes</a>
                <a class="nav-link" href="/deals">Deals & Circulars</a>
            </div>
        </div>
    </nav>
    <div class="container">
        {% with messages = get_flashed_messages(with_categories=true) %}
            {% for category, message in messages %}
                <div class="alert alert-{{ category }} alert-dismissible fade show" role="alert">
                    {{ message }}
                    <button type="button" class="btn-close" data-bs-dismiss="alert" aria-label="Close"></button>
                </div>
            {% endfor %}
        {% endwith %}
        {{ content|safe }}
    </div>
    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

@app.route("/")
def index():
    return redirect(url_for('inventory_view'))

@app.route("/inventory", methods=["GET", "POST"])
def inventory_view():
    conn = get_db_connection()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            category = request.form.get("category", "Pantry Staples")
            item_name = request.form.get("item_name")
            brand_variant = request.form.get("brand_variant", "")
            known_size = request.form.get("known_size", "")
            quantity = float(request.form.get("quantity", 1))
            unit = request.form.get("unit", "count")
            conn.execute("""
                INSERT INTO inventory (category, item_name, brand_variant, known_size, quantity, unit)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (category, item_name, brand_variant, known_size, quantity, unit))
            conn.commit()
        elif action == "update_qty":
            item_id = request.form.get("item_id")
            new_qty = float(request.form.get("quantity", 0))
            conn.execute("UPDATE inventory SET quantity = ? WHERE id = ?", (new_qty, item_id))
            conn.commit()
        elif action == "delete":
            item_id = request.form.get("item_id")
            conn.execute("DELETE FROM inventory WHERE id = ?", (item_id,))
            conn.commit()
        conn.close()
        return redirect(url_for('inventory_view'))

    items = conn.execute("SELECT * FROM inventory WHERE item_name NOT LIKE '(%' AND item_name != 'None' ORDER BY category, item_name").fetchall()
    conn.close()

    content = """
    <div class="row mb-4">
        <div class="col-md-12">
            <h2>Current Kitchen Inventory</h2>
            <button class="btn btn-primary my-2" type="button" data-bs-toggle="collapse" data-bs-target="#addItemForm">
                + Add New Inventory Item
            </button>
            <div class="collapse mt-3" id="addItemForm">
                <div class="card card-body bg-white shadow-sm">
                    <h4>Add Item to On-Hand Stock</h4>
                    <form method="POST">
                        <input type="hidden" name="action" value="add">
                        <div class="row g-3">
                            <div class="col-md-3">
                                <label class="form-label">Category</label>
                                <select class="form-select" name="category" required>
                                    {% for cat in categories %}
                                    <option value="{{ cat }}">{{ cat }}</option>
                                    {% endfor %}
                                </select>
                            </div>
                            <div class="col-md-3">
                                <label class="form-label">Item Name</label>
                                <input type="text" class="form-control" name="item_name" placeholder="e.g. Butter" required>
                            </div>
                            <div class="col-md-2">
                                <label class="form-label">Brand / Variant</label>
                                <input type="text" class="form-control" name="brand_variant">
                            </div>
                            <div class="col-md-2">
                                <label class="form-label">Size</label>
                                <input type="text" class="form-control" name="known_size">
                            </div>
                            <div class="col-md-1">
                                <label class="form-label">Qty</label>
                                <input type="number" step="0.1" class="form-control" name="quantity" value="1" required>
                            </div>
                            <div class="col-md-1">
                                <label class="form-label">Unit</label>
                                <input type="text" class="form-control" name="unit" value="count">
                            </div>
                        </div>
                        <button type="submit" class="btn btn-success mt-3">Save to Inventory</button>
                    </form>
                </div>
            </div>
        </div>
    </div>
    <table class="table table-striped bg-white shadow-sm rounded align-middle">
        <thead>
            <tr><th>Category</th><th>Item Name</th><th>Variant / Size</th><th>Quantity & Unit</th><th>Actions</th></tr>
        </thead>
        <tbody>
            {% for item in items %}
            <tr>
                <td><span class="badge bg-secondary">{{ item.category }}</span></td>
                <td><strong>{{ item.item_name }}</strong></td>
                <td>{{ item.brand_variant }} {% if item.known_size %}- {{ item.known_size }}{% endif %}</td>
                <td>
                    <form method="POST" class="d-flex align-items-center" style="max-width: 220px;">
                        <input type="hidden" name="action" value="update_qty">
                        <input type="hidden" name="item_id" value="{{ item.id }}">
                        <input type="number" step="0.1" class="form-control form-control-sm me-2" name="quantity" value="{{ item.quantity }}">
                        <span class="text-muted small me-2">{{ item.unit }}</span>
                        <button type="submit" class="btn btn-sm btn-outline-secondary">Update</button>
                    </form>
                </td>
                <td>
                    <form method="POST" style="display:inline;">
                        <input type="hidden" name="action" value="delete">
                        <input type="hidden" name="item_id" value="{{ item.id }}">
                        <button type="submit" class="btn btn-sm btn-outline-danger" onclick="return confirm('Delete item?')">Delete</button>
                    </form>
                </td>
            </tr>
            {% endfor %}
        </tbody>
    </table>
    """
    return render_template_string(BASE_HTML, title="Inventory", content=render_template_string(content, items=items, categories=CATEGORIES))

@app.route("/shopping-list", methods=["GET", "POST"])
def shopping_list_view():
    conn = get_db_connection()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add_deal":
            sale_id = request.form.get("sale_id", type=int)
            if sale_id is None:
                conn.close()
                abort(400)
            deal = conn.execute(
                """
                SELECT item_name, store, COALESCE(location, ''), sale_price,
                       unit, valid_until, source_type
                FROM sales WHERE id = ?
                """,
                (sale_id,),
            ).fetchone()
            if deal is None:
                conn.close()
                abort(404)
            if deal["valid_until"] and deal["valid_until"] < date.today().isoformat():
                conn.close()
                flash("That flyer offer has expired and was not added.", "warning")
                return redirect(url_for("deals_view"))
            conn.execute(
                """
                INSERT OR IGNORE INTO shopping_list
                    (item_name, store, location, sale_price, unit, valid_until, source_type)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                tuple(deal),
            )
            added = conn.execute("SELECT changes()").fetchone()[0] == 1
            conn.commit()
            conn.close()
            return redirect(url_for("shopping_list_view", deal_added=int(added)))
        if action == "remove_deal":
            item_id = request.form.get("item_id", type=int)
            if item_id is None:
                conn.close()
                abort(400)
            conn.execute("DELETE FROM shopping_list WHERE id = ?", (item_id,))
            conn.commit()
            conn.close()
            return redirect(url_for("shopping_list_view"))
        conn.close()
        abort(400)

    items = conn.execute("SELECT * FROM inventory WHERE quantity <= 0.5 ORDER BY category").fetchall()
    deal_items = conn.execute(
        "SELECT * FROM shopping_list ORDER BY store, location, item_name"
    ).fetchall()
    conn.close()
    today = date.today().isoformat()

    item_names = list(dict.fromkeys(
        [i["item_name"] for i in items] + [i["item_name"] for i in deal_items]
    ))
    query_string = ", ".join(item_names) if item_names else "groceries"
    instacart_url = f"https://www.instacart.com/store/s?k={urllib.parse.quote(query_string)}"

    content = """
    <h2>Shopping List</h2>
    {% if request.args.get('deal_added') == '1' %}
        <div class="alert alert-success mt-3">Flyer deal added to your shopping list.</div>
    {% elif request.args.get('deal_added') == '0' %}
        <div class="alert alert-info mt-3">That deal is already on your shopping list.</div>
    {% endif %}
    <h4 class="mt-4">Low-stock inventory</h4>
    {% if items %}
        <ul class="list-group shadow-sm mt-3 mb-4">
            {% for item in items %}
            <li class="list-group-item d-flex justify-content-between align-items-center">
                {{ item.item_name }} {% if item.brand_variant %}({{ item.brand_variant }}){% endif %}
                <span class="badge bg-warning text-dark">Stock: {{ item.quantity }} {{ item.unit }}</span>
            </li>
            {% endfor %}
        </ul>
    {% else %}
        <p class="text-muted">No low-stock inventory items.</p>
    {% endif %}

    <h4 class="mt-4">Flyer deals you added</h4>
    {% if deal_items %}
        <ul class="list-group shadow-sm mt-3 mb-4">
            {% for deal in deal_items %}
            <li class="list-group-item d-flex justify-content-between align-items-center">
                <span>
                    <strong>{{ deal.item_name }}</strong>
                    <span class="text-muted">— {{ deal.store }}{% if deal.location %}, {{ deal.location }}{% endif %}</span>
                    {% if deal.sale_price is not none %}<span class="text-success fw-bold">${{ "%.2f"|format(deal.sale_price) }}{% if deal.unit %}/{{ deal.unit }}{% endif %}</span>{% endif %}
                    {% if deal.valid_until %}
                        {% if deal.valid_until < today %}
                            <span class="badge bg-secondary">Sale ended</span>
                            <small class="d-block text-muted">Offer ended {{ deal.valid_until }}; item remains on your list.</small>
                        {% else %}
                            <small class="d-block text-muted">Sale through {{ deal.valid_until }}</small>
                        {% endif %}
                    {% endif %}
                </span>
                <form method="POST">
                    <input type="hidden" name="action" value="remove_deal">
                    <input type="hidden" name="item_id" value="{{ deal.id }}">
                    <button type="submit" class="btn btn-sm btn-outline-danger">Remove</button>
                </form>
            </li>
            {% endfor %}
        </ul>
    {% else %}
        <p class="text-muted">Add deals from the <a href="{{ url_for('deals_view') }}">Deals &amp; Circulars</a> page.</p>
    {% endif %}

    {% if item_names %}
        <a href="{{ instacart_url }}" target="_blank" class="btn btn-success btn-lg mt-3">
            🛒 Shop these items on Instacart
        </a>
    {% endif %}
    """
    return render_template_string(
        BASE_HTML,
        title="Shopping List",
        content=render_template_string(
            content,
            items=items,
            deal_items=deal_items,
            item_names=item_names,
            instacart_url=instacart_url,
            today=today,
            request=request,
            url_for=url_for,
        ),
    )

@app.route("/deals", methods=["GET", "POST"])
def deals_view():
    conn = get_db_connection()
    if request.method == "POST":
        store = request.form.get("store")
        raw_text = request.form.get("raw_flyer_text", "")
        valid_until = request.form.get("valid_until", date.today().isoformat())
        try:
            valid_until = date.fromisoformat(valid_until).isoformat()
        except ValueError:
            conn.close()
            flash("Enter a valid flyer end date.", "danger")
            return redirect(url_for("deals_view"))

        lines = raw_text.split("\n")
        for line in lines:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                item_name = parts[0]
                try:
                    sale_price = float(parts[1].replace("$", ""))
                except:
                    continue
                regular_price = float(parts[2].replace("$", "")) if len(parts) > 2 and parts[2] else None
                unit = parts[3] if len(parts) > 3 else "count"

                conn.execute('''
                    INSERT INTO sales (store, item_name, sale_price, regular_price, unit, valid_until, source_type)
                    VALUES (?, ?, ?, ?, ?, ?, 'manual_fallback')
                ''', (store, item_name, sale_price, regular_price, unit, valid_until))

        conn.execute(
            """
            UPDATE scraper_logs
            SET status = 'MANUAL',
                error_message = 'Deal data was entered manually; no live fetch was performed.'
            WHERE store = ?
            """,
            (store,),
        )
        conn.commit()
        conn.close()
        return redirect(url_for('deals_view'))

    search_query = request.args.get("q", "").strip()
    store_filter = request.args.get("store", "").strip()

    try:
        query = "SELECT * FROM sales WHERE 1=1"
        params = []
        if search_query:
            query += " AND LOWER(item_name) LIKE ?"
            params.append(f"%{search_query.lower()}%")
        if store_filter:
            query += " AND store = ?"
            params.append(store_filter)
        query += " ORDER BY store, location, item_name"
        deals = [dict(row) for row in conn.execute(query, params).fetchall()]
        today = date.today().isoformat()
        for deal in deals:
            deal["is_expired"] = bool(
                deal["valid_until"] and deal["valid_until"] < today
            )
        stores = conn.execute("SELECT DISTINCT store FROM sales").fetchall()
        failed_scrapers = conn.execute("SELECT * FROM scraper_logs WHERE status = 'FAILED'").fetchall()
    finally:
        conn.close()

    content = """
    <h2>Weekly Store Sales & Circulars</h2>
    {% if failed_scrapers %}
        {% for fail in failed_scrapers %}
        <div class="alert alert-danger shadow-sm mt-3" role="alert">
            <h4 class="alert-heading">⚠️ Automated Scraper Failed: {{ fail.store }}</h4>
            <p>Error details: <code>{{ fail.error_message }}</code>.</p>
            <form method="POST" class="mt-3">
                <input type="hidden" name="store" value="{{ fail.store }}">
                <div class="mb-3">
                    <textarea class="form-control" name="raw_flyer_text" rows="3" placeholder="Ground Beef, 3.99, 5.99, lbs" required></textarea>
                </div>
                <div class="mb-3">
                    <label class="form-label">Flyer end date</label>
                    <input type="date" class="form-control" name="valid_until" value="{{ today }}" required>
                </div>
                <button type="submit" class="btn btn-warning btn-sm">Submit Manual Circular Drop</button>
            </form>
        </div>
        {% endfor %}
    {% endif %}

    <form method="GET" class="row g-3 mb-4 bg-white p-3 shadow-sm rounded mt-3">
        <div class="col-md-5">
            <input type="text" class="form-control" name="q" placeholder="Search sale items..." value="{{ search_query }}">
        </div>
        <div class="col-md-4">
            <select name="store" class="form-select">
                <option value="">All Stores</option>
                {% for s in stores %}
                <option value="{{ s.store }}" {% if store_filter == s.store %}selected{% endif %}>{{ s.store }}</option>
                {% endfor %}
            </select>
        </div>
        <div class="col-md-3">
            <button type="submit" class="btn btn-primary w-100">Filter Deals</button>
        </div>
    </form>

    <table class="table table-striped bg-white shadow-sm rounded">
        <thead>
            <tr><th>Store</th><th>Item Name</th><th>Sale Price</th><th>Regular Price</th><th>Unit</th><th>Source</th><th></th></tr>
        </thead>
        <tbody>
            {% for d in deals %}
            <tr>
                <td>
                    <span class="badge bg-danger">{{ d.store }}</span>
                    {% if d.location %}<br><small class="text-muted">{{ d.location }}</small>{% endif %}
                    {% if d.is_expired %}<br><span class="badge bg-secondary">Expired</span>{% endif %}
                </td>
                <td><strong>{{ d.item_name }}</strong></td>
                <td class="text-success fw-bold">${{ "%.2f"|format(d.sale_price) }}</td>
                <td>{% if d.regular_price %}<del>${{ "%.2f"|format(d.regular_price) }}</del>{% else %}-{% endif %}</td>
                <td>{{ d.unit }}</td>
                <td><span class="badge bg-secondary">{{ d.source_type }}</span></td>
                <td>
                    {% if not d.is_expired %}
                        <form method="POST" action="{{ url_for('shopping_list_view') }}">
                            <input type="hidden" name="action" value="add_deal">
                            <input type="hidden" name="sale_id" value="{{ d.id }}">
                            <button type="submit" class="btn btn-sm btn-outline-success">Add to shopping list</button>
                        </form>
                    {% else %}
                        <span class="text-muted small">Offer ended</span>
                    {% endif %}
                </td>
            </tr>
            {% else %}
            <tr><td colspan="7" class="text-center text-muted py-4">No matching deals found.</td></tr>
            {% endfor %}
        </tbody>
    </table>
    """
    return render_template_string(BASE_HTML, title="Deals & Circulars", content=render_template_string(content, deals=deals, stores=stores, search_query=search_query, store_filter=store_filter, failed_scrapers=failed_scrapers, today=today))

@app.route("/recipes", methods=["GET", "POST"])
def recipes_view():
    conn = get_db_connection()
    cursor = conn.cursor()

    if request.method == "POST":
        action = request.form.get("action")

        if action == "manual_add":
            title = request.form.get("title")
            category = request.form.get("category", "Dinner")
            instructions = request.form.get("instructions")
            ingredients_raw = request.form.get("ingredients_raw", "")

            cursor.execute(
                "INSERT INTO recipes (title, category, instructions) VALUES (?, ?, ?)",
                (title, category, instructions),
            )
            recipe_id = cursor.lastrowid

            for line in ingredients_raw.split("\n"):
                parts = [p.strip() for p in line.split(":")]
                if len(parts) >= 1 and parts[0]:
                    ing_name = parts[0]
                    try:
                        req_qty = float(parts[1]) if len(parts) > 1 and parts[1] else 1.0
                    except:
                        req_qty = 1.0
                    cursor.execute(
                        """
                        INSERT INTO recipe_ingredients
                            (recipe_id, item_name, required_qty)
                        VALUES (?, ?, ?)
                        """,
                        (recipe_id, ing_name, req_qty),
                    )
            conn.commit()

        elif action == "scrape_url":
            url = request.form.get("recipe_url")
            try:
                safe_url, html = _fetch_recipe_page(url)
                soup = BeautifulSoup(html, "html.parser")
                recipe = _find_structured_recipe(soup)
                if not recipe or not recipe.get("name"):
                    raise ValueError(
                        "No structured recipe was found. Add this recipe manually instead."
                    )
                ingredient_lines = recipe.get("recipeIngredient", [])
                if isinstance(ingredient_lines, str):
                    ingredient_lines = [ingredient_lines]
                if not isinstance(ingredient_lines, list) or not ingredient_lines:
                    raise ValueError(
                        "The recipe page did not provide an ingredient list."
                    )
                if len(ingredient_lines) > 60:
                    raise ValueError(
                        "The recipe page has too many ingredients to import safely."
                    )

                title = str(recipe["name"]).strip()
                instructions = "Open the original recipe page for directions."
                cursor.execute(
                    """
                    INSERT INTO recipes (title, category, instructions, source_url)
                    VALUES (?, 'Imported', ?, ?)
                    """,
                    (title, instructions, safe_url),
                )
                recipe_id = cursor.lastrowid
                seen_ingredients = set()
                for ingredient_text in ingredient_lines:
                    if not isinstance(ingredient_text, str):
                        continue
                    ingredient_name, quantity, unit = _parse_recipe_ingredient(
                        ingredient_text
                    )
                    ingredient_key = normalize_food_name(ingredient_name)
                    if not ingredient_key or ingredient_key in seen_ingredients:
                        continue
                    seen_ingredients.add(ingredient_key)
                    cursor.execute(
                        """
                        INSERT INTO recipe_ingredients
                            (recipe_id, item_name, required_qty, required_unit)
                        VALUES (?, ?, ?, ?)
                        """,
                        (recipe_id, ingredient_name, quantity, unit),
                    )
                conn.commit()
                flash(
                    "Recipe saved. Its ingredient list is in your library; open the source link for directions.",
                    "success",
                )
            except (ValueError, requests.RequestException) as error:
                conn.rollback()
                flash(f"Recipe import failed: {error}", "danger")

        elif action == "delete_recipe":
            recipe_id = request.form.get("recipe_id")
            cursor.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,))
            cursor.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
            conn.commit()

        conn.close()
        return redirect(url_for('recipes_view'))

    cursor.execute("SELECT item_name, quantity, unit FROM inventory")
    inventory_stock = {}
    for row in cursor.fetchall():
        inventory_stock[normalize_food_name(row["item_name"])] = {
            "qty": row["quantity"] if row["quantity"] is not None else 1.0,
            "unit": row["unit"].lower() if row["unit"] else "count"
        }
    cursor.execute("SELECT item_name FROM shopping_list")
    shopping_items = {
        normalize_food_name(row["item_name"]) for row in cursor.fetchall()
    }

    cursor.execute("SELECT id, title, category, instructions, source_url FROM recipes")
    db_recipes = cursor.fetchall()

    recipe_list = []
    for r in db_recipes:
        recipe_id = r["id"]
        title = r["title"]
        category = r["category"]
        instructions = r["instructions"]
        source_url = r["source_url"]

        cursor.execute(
            """
            SELECT item_name, required_qty, required_unit
            FROM recipe_ingredients WHERE recipe_id = ?
            """,
            (recipe_id,),
        )
        ingredients_raw = cursor.fetchall()

        available_count = 0
        planned_count = 0
        missing_count = 0
        formatted_ingredients = []

        for ing in ingredients_raw:
            name = ing["item_name"]
            required_qty = ing["required_qty"]
            normalized_name = normalize_food_name(name)
            stock_info = inventory_stock.get(
                normalized_name, {"qty": 0.0, "unit": "count"}
            )
            current_stock = stock_info["qty"]
            stock_unit = stock_info["unit"]

            has_enough = current_stock >= required_qty
            if (
                not has_enough
                and stock_unit in {
                    "bag", "gallon", "box", "tub", "pack", "packs", "cartons",
                    "bottles", "cans", "jars",
                }
                and current_stock >= 1.0
            ):
                has_enough = True
            in_shopping_list = (
                not has_enough and normalized_name in shopping_items
            )
            if has_enough:
                available_count += 1
            elif in_shopping_list:
                planned_count += 1
            else:
                missing_count += 1

            formatted_ingredients.append({
                "name": name,
                "required_qty": required_qty,
                "required_unit": ing["required_unit"],
                "current_stock": current_stock,
                "stock_unit": stock_unit,
                "has_enough": has_enough,
                "in_shopping_list": in_shopping_list,
            })

        recipe_list.append({
            "id": recipe_id,
            "title": title,
            "category": category,
            "instructions": instructions,
            "source_url": source_url,
            "can_make": bool(ingredients_raw) and missing_count == 0 and planned_count == 0,
            "ready_after_shopping": bool(ingredients_raw) and missing_count == 0 and planned_count > 0,
            "available_count": available_count,
            "planned_count": planned_count,
            "missing_count": missing_count,
            "ingredient_count": len(ingredients_raw),
            "ingredients": formatted_ingredients
        })

    recipe_list.sort(
        key=lambda recipe: (
            not recipe["can_make"],
            recipe["missing_count"],
            -recipe["planned_count"],
            -recipe["available_count"],
            recipe["title"].casefold(),
        )
    )
    conn.close()

    content = """
    <h2>Local Recipe Library & Smart Match</h2>
    <p class="text-muted">Recipes are ranked by inventory and selected shopping-list items. Shopping-list items count as planned, not pantry stock. Quantities are approximate when an older recipe has no unit recorded.</p>

    <div class="row mb-4">
        <div class="col-md-6">
            <div class="card shadow-sm p-3 bg-white">
                <h4>➕ Add Recipe Manually</h4>
                <form method="POST">
                    <input type="hidden" name="action" value="manual_add">
                    <div class="mb-2">
                        <label class="form-label small">Recipe Title</label>
                        <input type="text" class="form-control form-control-sm" name="title" required>
                    </div>
                    <div class="mb-2">
                        <label class="form-label small">Category</label>
                        <input type="text" class="form-control form-control-sm" name="category" value="Dinner" required>
                    </div>
                    <div class="mb-2">
                        <label class="form-label small">Instructions</label>
                        <textarea class="form-control form-control-sm" name="instructions" rows="2" required></textarea>
                    </div>
                    <div class="mb-2">
                        <label class="form-label small">Ingredients (Format: <code>Item Name: Quantity</code> per line)</label>
                        <textarea class="form-control form-control-sm" name="ingredients_raw" rows="3" placeholder="Butter: 1&#10;Eggs: 2" required></textarea>
                    </div>
                    <button type="submit" class="btn btn-success btn-sm">Save Recipe</button>
                </form>
            </div>
        </div>

        <div class="col-md-6">
            <div class="card shadow-sm p-3 bg-white">
                <h4>🌐 Import Recipe from URL</h4>
                <form method="POST">
                    <input type="hidden" name="action" value="scrape_url">
                    <div class="mb-3">
                        <label class="form-label small">Recipe Webpage URL</label>
                        <input type="url" class="form-control" name="recipe_url" placeholder="https://www.example.com/recipe" required>
                    </div>
                    <p class="text-muted small">Imports structured title and ingredients, then links to the original page for directions.</p>
                    <button type="submit" class="btn btn-primary">Scrape & Import Recipe</button>
                </form>
            </div>
        </div>
    </div>

    <div class="row mt-3">
        {% for recipe in recipes %}
        <div class="col-md-6 mb-4">
            <div class="card shadow-sm h-100 p-3">
                <div class="d-flex justify-content-between align-items-start">
                    <h4>{{ recipe.title }}</h4>
                    <div>
                        {% if recipe.can_make %}
                            <span class="badge bg-success me-1">Pantry match</span>
                        {% else %}
                            {% if recipe.ready_after_shopping %}
                                <span class="badge bg-primary me-1">Covered by shopping list</span>
                            {% elif recipe.ingredient_count %}
                                <span class="badge bg-warning text-dark me-1">{{ recipe.missing_count }} missing</span>
                            {% else %}
                                <span class="badge bg-secondary me-1">No ingredients recorded</span>
                            {% endif %}
                        {% endif %}
                        <form method="POST" style="display:inline;">
                            <input type="hidden" name="action" value="delete_recipe">
                            <input type="hidden" name="recipe_id" value="{{ recipe.id }}">
                            <button type="submit" class="btn btn-sm btn-outline-danger" onclick="return confirm('Delete this recipe?')">🗑️</button>
                        </form>
                    </div>
                </div>
                <span class="badge bg-secondary mb-2" style="width: fit-content;">{{ recipe.category }}</span>
                {% if recipe.source_url %}
                    <p class="small text-muted mb-2">Imported ingredients; directions are available on the source page.</p>
                    <a href="{{ recipe.source_url }}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-outline-primary mb-2">Open original recipe</a>
                {% else %}
                    <p class="small text-muted mb-2"><strong>Instructions:</strong> {{ recipe.instructions[:120] }}{% if recipe.instructions|length > 120 %}...{% endif %}</p>
                {% endif %}

                <h6 class="mt-2">Ingredient match ({{ recipe.available_count }} in inventory, {{ recipe.planned_count }} on shopping list):</h6>
                <ul class="list-group mb-3">
                    {% for ing in recipe.ingredients %}
                    <li class="list-group-item d-flex justify-content-between align-items-center py-1">
                        <span>{{ ing.name }} (Need: {{ ing.required_qty }} {{ ing.required_unit or '' }})</span>
                        <span>
                            Have: {{ ing.current_stock }} {{ ing.stock_unit }}
                            {% if ing.has_enough %}
                                <span class="text-success fw-bold ms-1">In inventory</span>
                            {% elif ing.in_shopping_list %}
                                <span class="text-primary fw-bold ms-1">On list</span>
                            {% else %}
                                <span class="text-danger fw-bold ms-1">Missing</span>
                            {% endif %}
                        </span>
                    </li>
                    {% endfor %}
                </ul>
            </div>
        </div>
        {% endfor %}
    </div>
    """
    return render_template_string(BASE_HTML, title="Recipes", content=render_template_string(content, recipes=recipe_list))

if __name__ == '__main__':
    init_hybrid_tables()
    start_receipt_watcher()
    app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False)
