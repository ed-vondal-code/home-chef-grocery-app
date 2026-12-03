import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as grocery


class FakeRecipeResponse:
    status_code = 200
    headers = {"Content-Type": "text/html; charset=utf-8"}
    encoding = "utf-8"

    def __init__(self, content):
        self.content = content.encode("utf-8")

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        pass


class GroceryFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.original_db_name = grocery.DB_NAME
        grocery.DB_NAME = Path(self.temporary.name) / "test.db"
        grocery.init_hybrid_tables()
        self.client = grocery.app.test_client()

    def tearDown(self):
        grocery.DB_NAME = self.original_db_name
        self.temporary.cleanup()

    def test_recipe_matches_inventory_and_selected_deals(self):
        conn = grocery.get_db_connection()
        conn.execute(
            "INSERT INTO inventory (item_name, quantity, unit) VALUES ('Eggs', 2, 'count')"
        )
        conn.execute(
            "INSERT INTO recipes (title, category, instructions) VALUES ('Omelet', 'Dinner', 'Cook it')"
        )
        recipe_id = conn.execute("SELECT id FROM recipes").fetchone()["id"]
        conn.executemany(
            """
            INSERT INTO recipe_ingredients (recipe_id, item_name, required_qty)
            VALUES (?, ?, ?)
            """,
            [(recipe_id, "Egg", 2), (recipe_id, "Cheddar", 1)],
        )
        conn.execute(
            """
            INSERT INTO shopping_list (item_name, store, location, sale_price)
            VALUES ('Cheddar', 'ALDI', 'Local area', 1.99)
            """
        )
        conn.commit()
        conn.close()

        response = self.client.get("/recipes")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Covered by shopping list", response.data)
        self.assertIn(b"On list", response.data)
        self.assertIn(b"Omelet", response.data)

    def test_expired_deal_is_labeled_and_cannot_be_added(self):
        conn = grocery.get_db_connection()
        conn.execute(
            """
            INSERT INTO sales (store, item_name, sale_price, valid_until)
            VALUES ('ALDI', 'Expired Apples', 0.99, '2000-01-01')
            """
        )
        sale_id = conn.execute("SELECT id FROM sales").fetchone()["id"]
        conn.commit()
        conn.close()

        response = self.client.get("/deals")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Expired", response.data)
        self.assertIn(b"<td>-</td>", response.data)
        self.assertNotIn(b"<% else %>", response.data)

        response = self.client.post(
            "/shopping-list",
            data={"action": "add_deal", "sale_id": sale_id},
            follow_redirects=True,
        )
        self.assertIn(b"offer has expired", response.data)
        conn = grocery.get_db_connection()
        count = conn.execute(
            "SELECT COUNT(*) FROM shopping_list WHERE item_name = 'Expired Apples'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 0)

    def test_recipe_import_uses_public_https_and_structured_data(self):
        response = self.client.post(
            "/recipes",
            data={"action": "scrape_url", "recipe_url": "http://example.com/recipe"},
            follow_redirects=True,
        )
        self.assertIn(b"public HTTPS", response.data)

        html = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "https://schema.org/Recipe",
                    "name": "Simple Pancakes",
                    "recipeIngredient": ["2 large eggs", "1 1/2 cups flour"],
                    "recipeInstructions": ["Directions are intentionally not copied"],
                }
            )
            + "</script>"
        )
        response_mock = FakeRecipeResponse(html)
        resolved_ip = (
            "AF_INET",
            "SOCK_STREAM",
            6,
            "",
            ("8.8.8.8", 443),
        )
        with patch("app.socket.getaddrinfo", return_value=[resolved_ip]):
            with patch("app.requests.get", return_value=response_mock) as request_mock:
                response = self.client.post(
                    "/recipes",
                    data={
                        "action": "scrape_url",
                        "recipe_url": "https://recipes.example/recipe",
                    },
                    follow_redirects=True,
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Simple Pancakes", response.data)
        self.assertIn(b"Open original recipe", response.data)
        request_mock.assert_called_once()
        self.assertFalse(request_mock.call_args.kwargs["allow_redirects"])

        conn = grocery.get_db_connection()
        recipe = conn.execute(
            "SELECT title, instructions, source_url FROM recipes"
        ).fetchone()
        ingredients = conn.execute(
            """
            SELECT item_name, required_qty, required_unit
            FROM recipe_ingredients ORDER BY id
            """
        ).fetchall()
        conn.close()
        self.assertEqual(recipe["title"], "Simple Pancakes")
        self.assertEqual(recipe["instructions"], "Open the original recipe page for directions.")
        self.assertEqual(recipe["source_url"], "https://recipes.example/recipe")
        self.assertEqual(
            [tuple(ingredient) for ingredient in ingredients],
            [("eggs", 2.0, ""), ("flour", 1.5, "cups")],
        )


if __name__ == "__main__":
    unittest.main()
