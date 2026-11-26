"""核对业务方交换材料的格式和来源引用。"""
from pathlib import Path
import json
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(name):
    return json.loads((ROOT / "inputs" / (name + ".json")).read_text(encoding="utf-8"))


class Exchanges(unittest.TestCase):
    def test_分装批量与交接引用(self):
        order, packing = source("requirements"), source("packing")
        stock = {row["id"]: row for row in packing}
        picked, returned = source("consignments")
        self.assertEqual(picked["request"], order["request"])
        self.assertEqual(picked["package"], returned["package"])
        self.assertEqual(picked["units"], returned["units"])
        damaged = next(row for row in packing if row.get("kind") == "damaged")
        self.assertEqual(stock[damaged["package"]]["fill"], stock[picked["package"]]["fill"])
        self.assertTrue(any(row.get("projected") for row in packing))
        self.assertEqual(order["resend_approval"]["replace_picked"], [picked["receipt"]])
