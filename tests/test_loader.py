"""交换材料加载器：用仓库内合成样例端到端接管一轮试供。"""
import json
import unittest
from pathlib import Path

from trial_supply.exchange import load_materials

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"


class SampleTakeover(unittest.TestCase):
    def setUp(self):
        self.service = load_materials(
            INPUTS / "requirements.json",
            INPUTS / "packing.json",
            INPUTS / "consignments.json",
        )
        self.view = self.service.customer_view("SO-14")

    def test_原承诺在受损前签出且受损后保留缺件(self):
        d2 = next(s for s in self.view["stations"] if s["station_id"] == "D2")
        self.assertEqual(d2["status"], "shortfall")
        self.assertEqual(d2["shortfall_units"], 12)
        self.assertEqual(d2["lines"][0]["package_id"], "S2")
        warehouse = {row["package_id"]: row for row in self.service.warehouse_view()}
        self.assertTrue(warehouse["S2"]["damaged"])
        self.assertEqual(warehouse["S2"]["shippable_units"], 0)

    def test_已提走后退回的份额与凭证留在本轮确认(self):
        d1 = next(s for s in self.view["stations"] if s["station_id"] == "D1")
        self.assertEqual(d1["picked_up_gross_units"], 18)
        self.assertEqual(d1["returned_units"], 18)
        self.assertEqual(d1["picked_up_units"], 0)
        receipts = {row["receipt"]: row["kind"] for row in self.view["receipts"]}
        self.assertEqual(receipts, {"QA410": "picked_up", "QA419": "returned"})
        # 退回的完好 S1 重新可发
        warehouse = {row["package_id"]: row for row in self.service.warehouse_view()}
        self.assertEqual(warehouse["S1"]["shippable_units"], 18)

    def test_未完成前不显示完整送达(self):
        self.assertFalse(self.view["complete"])
        self.assertFalse(self.view["closed"])

    def test_计划件只出现在建议中从未进入承诺(self):
        confirmation = self.service.confirmations["SO-14"]
        self.assertNotIn("S5", {line.package_id for line in confirmation.lines})
        # 计划件在仓班口径永远没有可发数量
        warehouse = {row["package_id"]: row for row in self.service.warehouse_view()}
        self.assertTrue(warehouse["S5"]["projected"])
        self.assertEqual(warehouse["S5"]["shippable_units"], 0)
        # 任何建议方案只要含计划件就不可承诺
        suggestions = self.service.suggest_plans(
            "SO-14", station_ids={"D1", "D2"}, ignore_own_commitment=True
        )
        for plan in suggestions:
            if "S5" in plan.packages():
                self.assertFalse(plan.committable)
                self.assertTrue(plan.not_physical)

    def test_整组重发同意在退回已齐后可执行(self):
        # 样例中 QA419 已完成退回，U12 覆盖 D1/D2 并点名 QA410
        plan = next(
            p for p in self.service.suggest_plans(
                "SO-14",
                station_ids={"D1", "D2"},
                ignore_own_commitment=True,
            )
            if p.committable
            and {line.consent_id for line in p.lines} == {"U8"}
        )
        confirmation = self.service.commit_resend(
            "SO-14", "U12", plan, at="2026-12-03T11:30:00+08:00"
        )
        self.assertEqual(confirmation.resends[0]["replaced_receipts"], ["QA410"])
        view = self.service.customer_view("SO-14")
        for sid in ("D1", "D2"):
            station = next(s for s in view["stations"] if s["station_id"] == sid)
            self.assertEqual(
                {line["package_id"] for line in station["lines"]}, {"S4"}
            )

    def test_凭证重交幂等与冲突核实(self):
        payload = json.loads((INPUTS / "consignments.json").read_text("utf-8"))
        picked = next(row for row in payload if row["receipt"] == "QA410")
        event = self.service.apply_receipt(dict(picked))
        again = self.service.apply_receipt(dict(picked))
        self.assertEqual(event.receipt, again.receipt)

        from trial_supply.errors import ReceiptError

        with self.assertRaises(ReceiptError) as ctx:
            self.service.apply_receipt({**picked, "units": 9})
        self.assertEqual(ctx.exception.verify_by, "CT-02")
        self.assertIn("units", ctx.exception.conflicts)


if __name__ == "__main__":
    unittest.main()
