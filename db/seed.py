"""Deterministic synthetic data for the e-commerce database (Step 1).

    python db/seed.py

Idempotent: truncates every table, then reloads. A fixed random seed means every machine
gets byte-identical data, so eval numbers are reproducible. Data window for orders is
2024-01-01 .. 2025-12-31 (a deliberate trap: questions about other years are unanswerable).

Planted data traps (see db/schema.sql for the schema-side ones):
  * orders.status has inconsistent casing in legacy rows ('delivered' vs 'Delivered').
  * ~12% of orders end up with a coupon (18% attempt, only if a coupon is valid on the date); orders.coupon_id is ~88% NULL.
  * 22% of paid orders have 2-3 payments (fan-out when joined with order_items).
  * shipments: some rows have NULL shipped_at / delivered_at / tracking_no.
  * ~60% of reviews have NULL review_text.
  * inventory_movements is random noise and does NOT reconcile with order_items.
"""
from __future__ import annotations

import random
import sys
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from text2sql.config import get_database_url  # noqa: E402

SEED = 20241
N_CUSTOMERS = 5_000
N_ORDERS = 20_000
N_PRODUCTS = 300
N_REVIEWS = 6_000
N_INVENTORY = 3_000

WINDOW_START = datetime(2024, 1, 1)
WINDOW_END = datetime(2025, 12, 31, 23, 59, 59)
LEGACY_CUTOFF = datetime(2024, 4, 1)  # orders before this came from the legacy system

TABLES = [
    "suppliers", "categories", "products", "coupons", "customers", "addresses", "orders",
    "order_items", "payments", "refunds", "shipments", "reviews", "inventory_movements",
]

rng = random.Random(SEED)


# ------------------------------------------------------------------ helpers
def money(x: float | Decimal | int) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def rand_dt(lo: datetime, hi: datetime) -> datetime:
    if hi <= lo:
        return lo
    return lo + timedelta(seconds=rng.randint(0, int((hi - lo).total_seconds())))


def insert(conn: Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    stmt = text(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"
    )
    for i in range(0, len(rows), 5_000):  # chunked executemany
        conn.execute(stmt, rows[i : i + 5_000])


# ------------------------------------------------------------------ generators
def gen_suppliers() -> list[dict]:
    countries = ["US", "China", "Germany", "Vietnam", "Mexico", "India"]
    prefixes = ["Apex", "Birch", "Cobalt", "Delta", "Ember", "Falcon", "Granite", "Harbor",
                "Iris", "Juniper", "Keystone", "Lumen"]
    return [
        {"id": i + 1, "name": f"{p} Supply Co", "country": rng.choice(countries)}
        for i, p in enumerate(prefixes)
    ]


CATEGORY_TREE = {
    "Electronics": ["Audio", "Accessories"],
    "Home & Kitchen": ["Cookware", "Furniture"],
    "Clothing": ["Shoes", "Outerwear"],
    "Sports & Outdoors": ["Fitness", "Camping"],
}
PRICE_RANGE = {  # child category -> (low, high) unit price
    "Audio": (30, 250), "Accessories": (8, 60), "Cookware": (15, 180), "Furniture": (60, 700),
    "Shoes": (35, 160), "Outerwear": (45, 280), "Fitness": (12, 200), "Camping": (20, 320),
}
NOUNS = {
    "Audio": ["Headphones", "Speaker", "Earbuds"], "Accessories": ["Charger", "Cable", "Case"],
    "Cookware": ["Skillet", "Saucepan", "Dutch Oven"], "Furniture": ["Desk", "Bookshelf", "Chair"],
    "Shoes": ["Sneakers", "Boots", "Sandals"], "Outerwear": ["Jacket", "Parka", "Raincoat"],
    "Fitness": ["Dumbbell Set", "Yoga Mat", "Jump Rope"], "Camping": ["Tent", "Sleeping Bag", "Lantern"],
}
ADJECTIVES = ["Classic", "Pro", "Ultra", "Eco", "Compact", "Premium", "Lite", "Max", "Urban", "Trail"]


def gen_categories() -> tuple[list[dict], dict[str, int]]:
    rows, ids = [], {}
    for top in CATEGORY_TREE:
        ids[top] = len(rows) + 1
        rows.append({"id": ids[top], "name": top, "parent_id": None})
    for top, children in CATEGORY_TREE.items():
        for child in children:
            ids[child] = len(rows) + 1
            rows.append({"id": ids[child], "name": child, "parent_id": ids[top]})
    return rows, ids


def gen_products(cat_ids: dict[str, int], n_suppliers: int) -> list[dict]:
    children = [c for kids in CATEGORY_TREE.values() for c in kids]
    rows = []
    for i in range(1, N_PRODUCTS + 1):
        cat = rng.choice(children)
        lo, hi = PRICE_RANGE[cat]
        price = money(rng.uniform(lo, hi))
        rows.append({
            "id": i,
            "sku": f"SKU-{i:04d}",
            "name": f"{rng.choice(ADJECTIVES)} {rng.choice(NOUNS[cat])}",
            "category_id": cat_ids[cat],
            "supplier_id": rng.randint(1, n_suppliers),
            "unit_price": price,
            "unit_cost": money(price * Decimal(str(round(rng.uniform(0.40, 0.75), 3)))),
            "is_deleted": rng.random() < 0.05,
            # Every product predates the order window, so no order precedes its product.
            "created_at": rand_dt(datetime(2023, 3, 1), datetime(2023, 12, 31)),
        })
    return rows


def gen_coupons() -> list[dict]:
    rows = []
    for i in range(1, 16):
        start = date(2024, 1, 1) + timedelta(days=rng.randint(0, 600))
        is_pct = rng.random() < 0.7
        rows.append({
            "id": i,
            "code": f"SAVE{i:02d}",
            "discount_type": "percent" if is_pct else "fixed",
            "discount_value": money(rng.choice([5, 10, 15, 20]) if is_pct else rng.choice([5, 10, 25])),
            "valid_from": start,
            "valid_to": start + timedelta(days=rng.randint(45, 120)),
        })
    return rows


FIRST = ["Ava", "Liam", "Noah", "Emma", "Olivia", "Mason", "Sophia", "Lucas", "Mia", "Ethan",
         "Amelia", "Logan", "Harper", "James", "Ella", "Henry", "Grace", "Jack", "Chloe", "Owen"]
LAST = ["Smith", "Johnson", "Garcia", "Brown", "Davis", "Miller", "Wilson", "Moore", "Taylor",
        "Anderson", "Thomas", "Jackson", "White", "Harris", "Martin", "Lee", "Clark", "Lewis"]
SEGMENTS = [("A1", 8), ("B2", 45), ("C3", 32), ("D4", 15)]
# Higher segments order more often (skews revenue towards VIPs, like real data).
SEGMENT_ORDER_WEIGHT = {"A1": 4.0, "B2": 2.0, "C3": 1.0, "D4": 0.3}


def gen_customers() -> list[dict]:
    codes = [c for c, _ in SEGMENTS]
    weights = [w for _, w in SEGMENTS]
    rows = []
    for i in range(1, N_CUSTOMERS + 1):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        rows.append({
            "id": i,
            "name": f"{first} {last}",
            "email": f"{first}.{last}.{i}@example.com".lower(),
            "phone": None if rng.random() < 0.15 else f"555-{rng.randint(100, 999)}-{rng.randint(1000, 9999)}",
            "cust_seg_cd": rng.choices(codes, weights)[0],
            "created_at": rand_dt(datetime(2023, 1, 1), datetime(2025, 12, 15)),
            "is_deleted": rng.random() < 0.02,
        })
    return rows


CITIES = [("New York", "NY", "US"), ("Los Angeles", "CA", "US"), ("Chicago", "IL", "US"),
          ("Houston", "TX", "US"), ("Seattle", "WA", "US"), ("Boston", "MA", "US"),
          ("Denver", "CO", "US"), ("Atlanta", "GA", "US"), ("Toronto", "ON", "CA"),
          ("London", "ENG", "GB")]
STREETS = ["Oak", "Maple", "Cedar", "Pine", "Elm", "Washington", "Lake", "Hill"]


def gen_addresses(customers: list[dict]) -> list[dict]:
    rows = []
    for c in customers:
        n = 1 if rng.random() < 0.65 else 2
        for k in range(n):
            city, state, country = rng.choice(CITIES)
            rows.append({
                "id": len(rows) + 1,
                "customer_id": c["id"],
                "street": f"{rng.randint(10, 9999)} {rng.choice(STREETS)} St",
                "city": city, "state": state,
                "postal_code": f"{rng.randint(10000, 99999)}",
                "country": country,
                "is_default": k == 0,
            })
    return rows


def pick_status(order_date: datetime) -> str:
    if order_date >= datetime(2025, 12, 20):
        status = rng.choices(["pending", "shipped", "cancelled", "delivered"], [40, 40, 10, 10])[0]
    elif order_date >= datetime(2025, 12, 15):
        status = rng.choices(["shipped", "delivered", "cancelled", "returned"], [40, 50, 5, 5])[0]
    else:
        status = rng.choices(["delivered", "returned", "cancelled"], [86, 6, 8])[0]
    # TRAP: the legacy system stored capitalised statuses for a share of old orders.
    if order_date < LEGACY_CUTOFF and rng.random() < 0.4:
        status = status.capitalize()
    return status


def gen_orders_and_children(customers, products, coupons):
    seg_w = [SEGMENT_ORDER_WEIGHT[c["cust_seg_cd"]] for c in customers]
    buyers = rng.choices(customers, seg_w, k=N_ORDERS)

    orders, items, payments, refunds, shipments = [], [], [], [], []
    for oid, cust in enumerate(buyers, start=1):
        # Order date: after the customer joined, inside the window, with a Q4 bump.
        lo = max(WINDOW_START, cust["created_at"])
        while True:
            odate = rand_dt(lo, WINDOW_END)
            if odate.month >= 11 or rng.random() < 0.7:
                break

        # ---- line items
        n_items = rng.choices([1, 2, 3, 4, 5], [40, 30, 15, 10, 5])[0]
        subtotal = Decimal("0")
        for prod in rng.sample(products, n_items):
            qty = rng.choices([1, 2, 3, 4], [60, 25, 10, 5])[0]
            price = money(prod["unit_price"] * Decimal(rng.choice(["0.95", "1.00", "1.00", "1.05"])))
            subtotal += qty * price
            items.append({"id": len(items) + 1, "order_id": oid, "product_id": prod["id"],
                          "quantity": qty, "unit_price": price})

        # ---- coupon (about 18% of orders, only if one is valid on that date)
        coupon_id, discount = None, Decimal("0")
        if rng.random() < 0.18:
            valid = [c for c in coupons if c["valid_from"] <= odate.date() <= c["valid_to"]]
            if valid:
                cp = rng.choice(valid)
                coupon_id = cp["id"]
                if cp["discount_type"] == "percent":
                    discount = money(subtotal * cp["discount_value"] / 100)
                else:
                    discount = min(cp["discount_value"], subtotal)
        tax = money((subtotal - discount) * Decimal("0.08"))
        total = subtotal - discount + tax
        status = pick_status(odate)
        orders.append({
            "id": oid, "customer_id": cust["id"], "order_date": odate, "status": status,
            "coupon_id": coupon_id, "subtotal_amount": money(subtotal),
            "discount_amount": discount, "tax_amount": tax, "total_amount": money(total),
        })

        s = status.lower()
        if s not in ("delivered", "returned", "shipped"):
            continue  # pending / cancelled: nothing paid, nothing shipped

        # ---- payments: 78% single, 17% two, 5% three (split tender)
        n_pay = rng.choices([1, 2, 3], [78, 17, 5])[0]
        remaining = money(total)
        for k in range(n_pay):
            if k == n_pay - 1:
                amount = remaining
            else:
                amount = money(remaining * Decimal(str(round(rng.uniform(0.25, 0.6), 3))))
            remaining -= amount
            method = "gift_card" if (n_pay > 1 and k == 0 and rng.random() < 0.6) else \
                rng.choices(["card", "paypal", "gift_card", "bank_transfer"], [60, 20, 12, 8])[0]
            payments.append({
                "id": len(payments) + 1, "order_id": oid, "method": method, "amount": amount,
                "status": "captured", "paid_at": odate + timedelta(minutes=rng.randint(1, 30)),
            })

        # ---- refunds: most returned orders, plus 3% of delivered ones
        refund_it = s == "returned" or (s == "delivered" and rng.random() < 0.03)
        if refund_it:
            full = s == "returned" and rng.random() < 0.7
            amount = money(total) if full else money(total * Decimal(str(round(rng.uniform(0.2, 0.8), 2))))
            refunds.append({
                "id": len(refunds) + 1, "order_id": oid, "amount": amount,
                "reason": rng.choice(["damaged", "not_as_described", "changed_mind", "late_delivery"]),
                "refunded_at": min(odate + timedelta(days=rng.randint(3, 25)), WINDOW_END),
            })

        # ---- shipments (3% of orders ship in two parcels). TRAP: no FK on order_ref.
        for _ in range(2 if rng.random() < 0.03 else 1):
            carrier = rng.choice(["UPS", "FedEx", "USPS", "DHL"])
            shipped_at = None if rng.random() < 0.03 else min(odate + timedelta(days=rng.randint(1, 3)), WINDOW_END)
            delivered_at = None
            if shipped_at and s in ("delivered", "returned") and rng.random() > 0.04:
                delivered_at = min(shipped_at + timedelta(days=rng.randint(2, 7)), WINDOW_END)
            shipments.append({
                "id": len(shipments) + 1, "order_ref": oid, "carrier": carrier,
                "shipped_at": shipped_at, "delivered_at": delivered_at,
                "tracking_no": None if rng.random() < 0.06 else f"{carrier[:2].upper()}{rng.randint(10**9, 10**10 - 1)}",
            })
    return orders, items, payments, refunds, shipments


REVIEW_TEXT = {
    "good": ["Works exactly as described.", "Great value for the price.", "Would buy again.",
             "Arrived quickly and well packed.", "Better than I expected."],
    "mid": ["It is okay, nothing special.", "Does the job.", "Average quality for the price."],
    "bad": ["Broke after a week.", "Not as described.", "Disappointed with the quality."],
}


def gen_reviews(orders, items) -> list[dict]:
    first_item = {}
    for it in items:
        first_item.setdefault(it["order_id"], it["product_id"])
    delivered = [o for o in orders if o["status"].lower() == "delivered"]
    chosen = rng.sample(delivered, min(N_REVIEWS, len(delivered)))
    rows = []
    for o in chosen:
        rating = rng.choices([1, 2, 3, 4, 5], [5, 5, 10, 30, 50])[0]
        bucket = "good" if rating >= 4 else "mid" if rating == 3 else "bad"
        rows.append({
            "id": len(rows) + 1, "product_id": first_item[o["id"]], "customer_id": o["customer_id"],
            "rating": rating,
            "review_text": None if rng.random() < 0.6 else rng.choice(REVIEW_TEXT[bucket]),
            "created_at": min(o["order_date"] + timedelta(days=rng.randint(5, 30)), WINDOW_END),
        })
    return rows


def gen_inventory() -> list[dict]:
    rows = []
    for i in range(1, N_INVENTORY + 1):
        kind = rng.choices(["restock", "sale", "adjustment", "return"], [40, 35, 15, 10])[0]
        qty = {"restock": rng.randint(50, 500), "sale": -rng.randint(1, 20),
               "adjustment": rng.choice([-1, 1]) * rng.randint(1, 10), "return": rng.randint(1, 5)}[kind]
        rows.append({"id": i, "product_id": rng.randint(1, N_PRODUCTS), "movement_type": kind,
                     "quantity": qty, "moved_at": rand_dt(WINDOW_START, WINDOW_END)})
    return rows


# ------------------------------------------------------------------ main
def main() -> None:
    engine = create_engine(get_database_url())
    suppliers = gen_suppliers()
    categories, cat_ids = gen_categories()
    products = gen_products(cat_ids, len(suppliers))
    coupons = gen_coupons()
    customers = gen_customers()
    addresses = gen_addresses(customers)
    orders, items, payments, refunds, shipments = gen_orders_and_children(customers, products, coupons)
    reviews = gen_reviews(orders, items)
    inventory = gen_inventory()

    data = {
        "suppliers": suppliers, "categories": categories, "products": products, "coupons": coupons,
        "customers": customers, "addresses": addresses, "orders": orders, "order_items": items,
        "payments": payments, "refunds": refunds, "shipments": shipments, "reviews": reviews,
        "inventory_movements": inventory,
    }

    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
        for table in TABLES:  # parents before children
            insert(conn, table, data[table])
        # Rows were inserted with explicit ids; move each identity sequence past them.
        for table in TABLES:
            conn.execute(text(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"
            ))

    # ANALYZE refreshes planner statistics; the schema extractor reads row estimates from them.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ANALYZE"))

    print("Seeded:")
    for table in TABLES:
        print(f"  {table:<22}{len(data[table]):>8}")


if __name__ == "__main__":
    main()
