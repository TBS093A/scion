"""Deterministic local workers for the Mission Control demonstration."""

import sys
import time
from pathlib import Path

TASKS = [
    (
        "model",
        "Model zamówienia",
        "Backend",
        [],
        "order.py",
        """from dataclasses import dataclass


@dataclass(frozen=True)
class Order:
    amount: int
    express: bool = False
""",
    ),
    (
        "shipping",
        "Koszt dostawy",
        "Logika",
        ["model"],
        "shipping.py",
        """from order import Order


def shipping(order: Order) -> int:
    if order.express:
        return 15
    return 0 if order.amount >= 100 else 8
""",
    ),
    (
        "rebate",
        "Naliczanie rabatu",
        "Backend",
        ["model"],
        "rebate.py",
        """from order import Order


def rebate(order: Order) -> int:
    return order.amount // 10 if order.amount >= 200 else 0
""",
    ),
    (
        "total",
        "Kwota do zapłaty",
        "Logika",
        ["shipping", "rebate"],
        "total.py",
        """from order import Order
from rebate import rebate
from shipping import shipping


def total(order: Order) -> int:
    return order.amount + shipping(order) - rebate(order)
""",
    ),
    (
        "tests",
        "Testy koszyka",
        "QA",
        ["total"],
        "test_cart.py",
        """import unittest
from order import Order
from total import total


class CartTests(unittest.TestCase):
    def test_delivery(self):
        self.assertEqual(total(Order(30)), 38)
        self.assertEqual(total(Order(100)), 100)

    def test_express_with_discount(self):
        self.assertEqual(total(Order(200, True)), 195)
""",
    ),
    (
        "docs",
        "Opis reguł",
        "Dokumentacja",
        ["total"],
        "GUIDE.md",
        """# Wartość zamówienia

Standardowa dostawa kosztuje 8 zł i jest bezpłatna od 100 zł.
Dostawa ekspresowa kosztuje 15 zł. Od 200 zł naliczamy rabat
10% zaokrąglony w dół do pełnej złotówki.
""",
    ),
]


def demo():
    plan = [
        {
            "id": key,
            "title": title,
            "worker": worker,
            "depends_on": deps,
            "paths": [file],
        }
        for key, title, worker, deps, file, _ in TASKS
    ]
    workers = {
        t["worker"]: {
            "driver": "command",
            "argv": [sys.executable, str(Path(__file__).resolve())],
        }
        for t in plan
    }
    return plan, {
        "workers": workers,
        "checks": [
            ["git", "diff", "--cached", "--check"],
            [
                sys.executable,
                "-c",
                """import unittest
from order import Order
class ModelTest(unittest.TestCase):
    def test_default(self):
        self.assertFalse(Order(30).express)
suite = unittest.defaultTestLoader.discover(".")
suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(ModelTest))
raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())""",
            ],
        ],
    }


if __name__ == "__main__":
    task = Path.cwd().parent.name
    time.sleep(2.5)
    for key, _, _, _, file, body in TASKS:
        if key == task:
            Path(file).write_text(body)
            break
    else:
        raise ValueError("Unknown demo task")
