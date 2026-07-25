"""Build retail.db — a deterministic toy warehouse.

Deliberately shaped to expose the interesting cases:
  * orders.amount is the true order total (sum of its line items), so a
    fan-out bug shows up as an inflated number rather than a crash;
  * two tenants, so row-level security has something to isolate;
  * orders with 1-4 line items, so the multiplication factor varies per row.
"""

import os
import random
import sqlite3
from datetime import date, timedelta

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "retail.db")

SCHEMA = """
drop table if exists line_items;
drop table if exists orders;
drop table if exists products;
drop table if exists customers;

create table customers (
  id integer primary key,
  tenant_id integer not null,
  name text not null,
  region text not null,
  plan text not null
);
create table products (
  id integer primary key,
  name text not null,
  category text not null,
  unit_price real not null
);
create table orders (
  id integer primary key,
  tenant_id integer not null,
  customer_id integer not null references customers(id),
  ordered_at text not null,
  status text not null,
  channel text not null,
  amount real not null
);
create table line_items (
  id integer primary key,
  order_id integer not null references orders(id),
  product_id integer not null references products(id),
  quantity integer not null,
  unit_price real not null
);
create index idx_li_order on line_items(order_id);
create index idx_o_cust on orders(customer_id);
"""

REGIONS = ["EMEA", "AMER", "APAC"]
PLANS = ["free", "pro", "enterprise"]
STATUSES = ["completed"] * 7 + ["pending"] * 2 + ["refunded"]
CHANNELS = ["web", "web", "mobile", "partner"]
PRODUCTS = [
    ("Merino hoodie", "apparel", 89.0),
    ("Canvas tote", "apparel", 34.0),
    ("Wool cap", "apparel", 24.0),
    ("Mechanical keyboard", "hardware", 149.0),
    ("USB-C hub", "hardware", 59.0),
    ("Desk lamp", "hardware", 79.0),
    ("Systems design reader", "books", 42.0),
    ("Field notebook", "books", 16.0),
]


def main() -> None:
    rng = random.Random(7)
    conn = sqlite3.connect(DB)
    conn.executescript(SCHEMA)

    for i, (name, category, price) in enumerate(PRODUCTS, start=1):
        conn.execute("insert into products values (?,?,?,?)", (i, name, category, price))

    customers = []
    for i in range(1, 13):
        tenant = 1 if i <= 8 else 2
        customers.append((i, tenant, f"Customer {i:02d}", REGIONS[i % 3], PLANS[i % 3]))
    conn.executemany("insert into customers values (?,?,?,?,?)", customers)

    start = date(2026, 1, 1)
    order_id = 0
    line_id = 0
    for _ in range(240):
        order_id += 1
        cust = rng.choice(customers)
        ordered_at = start + timedelta(days=rng.randrange(0, 181))
        lines = []
        for _ in range(rng.randrange(1, 5)):
            line_id += 1
            pid = rng.randrange(1, len(PRODUCTS) + 1)
            qty = rng.randrange(1, 4)
            price = PRODUCTS[pid - 1][2]
            lines.append((line_id, order_id, pid, qty, price))
        amount = round(sum(q * p for _, _, _, q, p in lines), 2)
        conn.execute(
            "insert into orders values (?,?,?,?,?,?,?)",
            (order_id, cust[1], cust[0], ordered_at.isoformat(),
             rng.choice(STATUSES), rng.choice(CHANNELS), amount),
        )
        conn.executemany("insert into line_items values (?,?,?,?,?)", lines)

    conn.commit()
    counts = {t: conn.execute(f"select count(*) from {t}").fetchone()[0]
              for t in ("customers", "products", "orders", "line_items")}
    conn.close()
    print(f"wrote {DB}")
    print("  " + ", ".join(f"{k}={v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
