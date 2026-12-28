import importlib.util
import io
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from product_mix import parse_product_mix
from sqlalchemy import event
from sqlalchemy.exc import OperationalError


ROOT = Path(__file__).resolve().parent


def report_bytes(price="7.50", cost="2.00"):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "Items.csv",
            "masterId,itemGuid,Item,Sales Category,Qty sold,Avg. price,Item COGS\n"
            f"1,beer-guid,Stout,Draft Beer,12,{price},{cost}\n"
            "2,item-guid,Burger,Food,20,15.00,\n",
        )
        archive.writestr(
            "Open items.csv",
            "itemGuid,Open item,Sales Category,Qty sold,Avg. price\n"
            "open-guid,Special,Liquor,1,9.00\n",
        )
        archive.writestr("Total sales.csv", "Qty sold,Gross item amt\n33,399.00\n")
    return output.getvalue()


class ProductMixParserTests(unittest.TestCase):
    def test_parser_keeps_prices_costs_and_open_items(self):
        rows = parse_product_mix(report_bytes())
        self.assertEqual(len(rows), 3)
        self.assertEqual((rows[0]["price"], rows[0]["item_cogs"]), ("7.50", "2.00"))
        self.assertTrue(rows[2]["open_item"])

    def test_invalid_archive_and_missing_columns_rejected(self):
        with self.assertRaises(ValueError):
            parse_product_mix(b"not a zip")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("Items.csv", "Item\nBeer\n")
        with self.assertRaises(ValueError):
            parse_product_mix(out.getvalue())


class ProductMixRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        target = Path(cls.temp.name)
        shutil.copy(ROOT / "app.py", target / "app.py")
        shutil.copytree(ROOT / "templates", target / "templates")
        spec = importlib.util.spec_from_file_location("isolated_mix_app", target / "app.py")
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        spec.loader.exec_module(cls.module)
        cls.module.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        with cls.module.app.app_context():
            cls.module.db.session.remove()
            cls.module.db.engine.dispose()
        sys.modules.pop("isolated_mix_app", None)
        cls.temp.cleanup()

    def setUp(self):
        self.app = self.module.app
        self.db = self.module.db
        with self.app.app_context():
            self.db.drop_all()
            self.db.create_all()
            self.db.session.add(self.module.Beer(name="Stout", cost=110, price=6, on_hand_kegs=4))
            self.db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["break_glass_admin"] = True
        self.client.get("/product-mix")
        with self.client.session_transaction() as session:
            self.token = session["product_mix_token"]

    def upload(self, data):
        return self.client.post("/product-mix/upload", data={
            "token": self.token, "file": (io.BytesIO(data), "mix.zip")
        })

    def confirm(self, report_id):
        return self.client.post(f"/product-mix/{report_id}/confirm", data={
            "token": self.token, "selection_0": "beer:1",
            "selection_1": "new-item", "selection_2": "none",
        })

    def test_database_initialization_retries_concurrent_table_creation(self):
        with self.app.app_context():
            engine = self.db.engine
            self.module.ProductMixReport.__table__.drop(engine)
            injected = False

            def create_from_another_worker(conn, cursor, statement, params, context, many):
                nonlocal injected
                if not injected and "create table product_mix_reports" in statement.lower():
                    injected = True
                    other = sqlite3.connect(engine.url.database)
                    try:
                        other.execute(statement)
                        other.commit()
                    finally:
                        other.close()

            event.listen(engine, "before_cursor_execute", create_from_another_worker)
            try:
                self.module.create_database_tables()
            finally:
                event.remove(engine, "before_cursor_execute", create_from_another_worker)
            self.assertTrue(injected)
            self.assertEqual(self.module.ProductMixReport.query.count(), 0)

    def test_database_initialization_surfaces_other_errors(self):
        error = OperationalError("CREATE TABLE", (), sqlite3.OperationalError("disk I/O error"))
        with self.app.app_context(), patch.object(self.db, "create_all", side_effect=error) as create:
            with self.assertRaises(OperationalError):
                self.module.create_database_tables()
            create.assert_called_once()

    def test_review_import_history_and_repeat(self):
        raw = report_bytes()
        response = self.upload(raw)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get(response.location).status_code, 200)
        self.assertEqual(self.confirm(1).status_code, 302)
        with self.app.app_context():
            beer = self.db.session.get(self.module.Beer, 1)
            self.assertEqual((beer.price, beer.cost, beer.on_hand_kegs), (7.5, 110, 4))
            item = self.module.Item.query.filter_by(name="Burger").one()
            self.assertEqual(item.on_hand_count, 0)
            item.on_hand_count = 7
            self.db.session.commit()
            self.assertEqual(self.module.ProductMixProduct.query.count(), 3)
            self.assertEqual(self.module.ProductMixProduct.query.filter_by(name="Stout").one().item_cogs, "2.00")
        self.assertEqual(self.client.get("/product-mix/1").status_code, 200)
        section = self.client.get("/product-mix/1/section/2")
        self.assertIn(b"399.00", section.data)
        self.assertEqual(self.client.get("/product-mix/1/download").data, raw)
        self.assertEqual(self.confirm(1).status_code, 404)
        self.assertIn("/product-mix/1", self.upload(raw).location)

        self.assertEqual(self.upload(report_bytes("8.00", "")).status_code, 302)
        response = self.client.post("/product-mix/2/confirm", data={
            "token": self.token, "selection_0": "beer:1",
            "selection_1": "item:1", "selection_2": "none",
        })
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(self.module.Beer.query.one().price, 8)
            self.assertEqual(self.module.ProductMixProduct.query.filter_by(name="Stout").one().item_cogs, "2.00")
            self.assertEqual(self.module.Item.query.count(), 1)
            self.assertEqual(self.module.Item.query.one().on_hand_count, 7)

    def test_requires_token_and_valid_inventory_choice(self):
        self.assertEqual(self.client.post("/product-mix/upload").status_code, 400)
        self.upload(report_bytes())
        response = self.client.post("/product-mix/1/confirm", data={
            "token": self.token, "selection_0": "beer:999",
            "selection_1": "new-item", "selection_2": "none",
        })
        self.assertEqual(response.status_code, 400)
        with self.app.app_context():
            self.assertEqual(self.module.ProductMixReport.query.one().status, "pending")
            self.assertEqual(self.module.ProductMixProduct.query.count(), 0)

    def test_conflicting_prices_do_not_update_a_beer(self):
        self.upload(report_bytes())
        response = self.client.post("/product-mix/1/confirm", data={
            "token": self.token, "selection_0": "beer:1",
            "selection_1": "beer:1", "selection_2": "none",
        })
        self.assertEqual(response.status_code, 400)
        with self.app.app_context():
            self.assertEqual(self.module.Beer.query.one().price, 6)
            self.assertEqual(self.module.ProductMixProduct.query.count(), 0)

    def test_login_required(self):
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.client.get("/product-mix").location, "/login")

    def test_inventory_viewer_cannot_access_financial_reports(self):
        self.upload(report_bytes())
        self.confirm(1)
        with self.app.app_context():
            role = self.module.Role(name="Viewer", permissions={"can_view_items": True})
            self.db.session.add(role)
            self.db.session.flush()
            user = self.module.User(username="viewer", password_hash="unused", role_id=role.id)
            self.db.session.add(user)
            self.db.session.commit()
            user_id = user.id
        with self.client.session_transaction() as session:
            session.clear()
            session["user_id"] = user_id
        for path in ("/product-mix", "/product-mix/1", "/product-mix/1/section/0", "/product-mix/1/download"):
            self.assertEqual(self.client.get(path).location, "/")

    def beer_delete_token(self):
        response = self.client.get("/beers/dashboard")
        self.assertIn(b"Bulk delete beers", response.data)
        with self.client.session_transaction() as session:
            return session["bulk_beer_delete_token"]

    def test_bulk_delete_clears_selected_relations_only(self):
        raw = report_bytes()
        self.upload(raw)
        self.confirm(1)
        with self.app.app_context():
            keep = self.module.Beer(name="Keep", on_hand_kegs=2)
            self.db.session.add(keep)
            self.db.session.flush()
            keep_id = keep.id
            self.db.session.add_all([
                self.module.BeerTap(bar_location="main", beer_id=1, percent_remaining=25, notes="test"),
                self.module.BeerTap(bar_location="lower", beer_id=1, percent_remaining=50),
                self.module.BeerTap(bar_location="main", beer_id=keep_id, percent_remaining=75),
                self.module.BeerOrder(beer_id=1, quantity=1, status="pending"),
                self.module.BeerOrder(beer_id=1, quantity=2, status="received"),
                self.module.BeerOrder(beer_id=keep_id, quantity=3, status="pending"),
            ])
            self.db.session.commit()
        token = self.beer_delete_token()
        response = self.client.post("/beers/bulk-delete", data={
            "token": token, "confirmation": "DELETE", "beer_id": ["1"],
        }, follow_redirects=True)
        self.assertIn(b"Deleted 1 beer", response.data)
        with self.app.app_context():
            self.assertIsNone(self.db.session.get(self.module.Beer, 1))
            self.assertIsNotNone(self.db.session.get(self.module.Beer, keep_id))
            self.assertEqual(self.module.BeerOrder.query.count(), 1)
            self.assertEqual(self.module.BeerOrder.query.one().beer_id, keep_id)
            self.assertEqual(self.module.BeerTap.query.filter_by(beer_id=1).count(), 0)
            self.assertEqual(self.module.BeerTap.query.filter_by(beer_id=keep_id).one().percent_remaining, 75)
            product = self.module.ProductMixProduct.query.filter_by(name="Stout").one()
            self.assertIsNone(product.beer_id)
            self.assertEqual(self.module.ProductMixReport.query.count(), 1)
            self.assertEqual(self.module.Item.query.filter_by(name="Burger").count(), 1)
            self.assertEqual(self.module.AuditLog.query.filter_by(action="delete", entity_type="Beer").count(), 1)
        self.assertEqual(self.client.get("/product-mix/1/download").data, raw)

    def test_bulk_delete_rejects_invalid_requests_and_non_admins(self):
        token = self.beer_delete_token()
        self.assertEqual(self.client.post("/beers/bulk-delete", data={
            "token": "wrong", "confirmation": "DELETE", "beer_id": "1",
        }).status_code, 400)
        for data in (
            {"confirmation": "no", "beer_id": "1"},
            {"confirmation": "DELETE", "beer_id": ["1", "999"]},
            {"confirmation": "DELETE", "beer_id": ["1", "invalid"]},
            {"confirmation": "DELETE"},
        ):
            data["token"] = token
            self.assertEqual(self.client.post("/beers/bulk-delete", data=data).status_code, 302)
            with self.app.app_context():
                self.assertEqual(self.module.Beer.query.count(), 1)
        with self.app.app_context():
            role = self.module.Role(name="Manager", permissions={"can_view_items": True, "can_edit_items": True})
            self.db.session.add(role)
            self.db.session.flush()
            user = self.module.User(username="manager", password_hash="unused", role_id=role.id)
            self.db.session.add(user)
            self.db.session.commit()
            user_id = user.id
        with self.client.session_transaction() as session:
            session.clear()
            session["user_id"] = user_id
        self.assertNotIn(b"Bulk delete beers", self.client.get("/beers/dashboard").data)
        response = self.client.post("/beers/bulk-delete", data={
            "token": token, "confirmation": "DELETE", "beer_id": "1",
        })
        self.assertEqual(response.location, "/")
        with self.app.app_context():
            self.assertEqual(self.module.Beer.query.count(), 1)

    def test_bulk_delete_rolls_back_after_database_failure(self):
        with self.app.app_context():
            self.db.session.add(self.module.BeerTap(bar_location="main", beer_id=1, percent_remaining=40))
            self.db.session.add(self.module.BeerOrder(beer_id=1, quantity=1))
            self.db.session.commit()
        token = self.beer_delete_token()
        with self.app.app_context():
            engine = self.db.engine
        def fail_order_delete(conn, cursor, statement, parameters, context, executemany):
            if statement.lower().startswith("delete from beer_orders"):
                raise OperationalError(statement, parameters, Exception("simulated failure"))
        event.listen(engine, "before_cursor_execute", fail_order_delete)
        try:
            response = self.client.post("/beers/bulk-delete", data={
                "token": token, "confirmation": "DELETE", "beer_id": "1",
            }, follow_redirects=True)
        finally:
            event.remove(engine, "before_cursor_execute", fail_order_delete)
        self.assertIn(b"Could not complete beer deletion", response.data)
        with self.app.app_context():
            self.assertEqual(self.module.Beer.query.count(), 1)
            self.assertEqual(self.module.BeerOrder.query.count(), 1)
            self.assertEqual(self.module.BeerTap.query.filter_by(beer_id=1).one().percent_remaining, 40)


if __name__ == "__main__":
    unittest.main()
