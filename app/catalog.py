"""Seed data. Prices are integer cents. A (quantity, finish) pair with no row is unsupported."""
from __future__ import annotations

from .db import Database

PRODUCT = ("business_card", "Business Cards",
           "3.5 x 2 in, 14pt cardstock, full-colour both sides.",
           "business card cards stationery print")

FINISHES = [("matte", "Matte", 1), ("gloss", "Gloss", 2), ("soft_touch", "Soft-touch laminate", 3)]

# quantity -> {finish: price_cents}. Soft-touch is not offered at 100.
PRICES = {
    100:  {"matte": 2400, "gloss": 2600},
    250:  {"matte": 3900, "gloss": 4200, "soft_touch": 5900},
    500:  {"matte": 5900, "gloss": 6400, "soft_touch": 8900},
    1000: {"matte": 9900, "gloss": 10900, "soft_touch": 14900},
}

DELIVERY = [  # id, label, business days, cents, sort
    ("standard", "Standard delivery", 5, 599, 1),
    ("express", "Express delivery", 2, 1499, 2),
    ("pickup", "Store pickup", 3, 0, 3),
]


def seed(db: Database) -> None:
    with db.tx() as c:
        if c.execute("SELECT 1 FROM products LIMIT 1").fetchone():
            return
        c.execute("INSERT INTO products VALUES (?,?,?,?)", PRODUCT)
        c.executemany("INSERT INTO finishes VALUES (?,?,?)", FINISHES)
        for qty, by_finish in PRICES.items():
            for finish, cents in by_finish.items():
                c.execute("INSERT INTO prices VALUES (?,?,?,?)", (PRODUCT[0], qty, finish, cents))
        c.executemany("INSERT INTO delivery_options VALUES (?,?,?,?,?)", DELIVERY)
