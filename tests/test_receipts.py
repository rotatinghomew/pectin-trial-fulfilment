"""承运交接：提走/签收/退回、幂等补回、冲突核实、整组视图状态。"""
import unittest

from fixtures import make_service
from trial_supply.errors import ReceiptError


def picked(receipt="Q1", package="S1", station="D1", units=18, at=None):
    return {
        "receipt": receipt, "carrier": "CT-02", "kind": "picked_up",
        "request": "SO-1", "package": package, "station": station,
        "units": units, "at": at or "2026-12-03T10:05:00+08:00",
    }


class ReceiptRules(unittest.TestCase):
    def setUp(self):
        self.service, self.order = make_service()
        plan = next(
            p for p in self.service.suggest_plans(self.order.request)
            if all(line.consent_id is None for line in p.lines)
        )
        self.service.commit_plan(self.order.request, plan, at=self.order.deadline)

    def test_提走后承诺转在途且不能再答应给别家(self):
        self.service.apply_receipt(picked())
        stock = self.service.inventory.stock("S1")
        self.assertEqual(stock.picked, 18)
        self.assertEqual(stock.committed, {})
        self.assertEqual(self.service.inventory.shippable("S1"), 0)
        view = self.service.customer_view(self.order.request)
        d1 = next(s for s in view["stations"] if s["station_id"] == "D1")
        self.assertEqual(d1["status"], "in_transit")
        self.assertEqual(d1["picked_up_units"], 18)

    def test_签收后工位完成(self):
        self.service.apply_receipt(picked())
        self.service.apply_receipt(
            {**picked(receipt="Q2", at="2026-12-03T13:00:00+08:00"),
             "kind": "delivered"}
        )
        view = self.service.customer_view(self.order.request)
        d1 = next(s for s in view["stations"] if s["station_id"] == "D1")
        self.assertEqual(d1["status"], "delivered")
        self.assertEqual(d1["delivered_units"], 18)
        self.assertEqual(d1["picked_up_units"], 0)
        self.assertNotIn("D1", self.service.confirmations["SO-1"].active_stations)

    def test_相同凭证重新提交幂等补回确认(self):
        event = self.service.apply_receipt(picked())
        again = self.service.apply_receipt(picked())
        self.assertEqual(event, again)
        self.assertEqual(self.service.inventory.stock("S1").picked, 18)
        view = self.service.customer_view(self.order.request)
        self.assertEqual(len(view["receipts"]), 1)

    def test_同号凭证内容冲突时指出字段与核实方(self):
        self.service.apply_receipt(picked())
        bad = picked(units=17)
        with self.assertRaises(ReceiptError) as ctx:
            self.service.apply_receipt(bad)
        self.assertEqual(ctx.exception.verify_by, "CT-02")
        self.assertEqual(
            ctx.exception.conflicts["units"],
            {"recorded": 18, "received": 17},
        )
        # 冲突凭证不改变库存
        self.assertEqual(self.service.inventory.stock("S1").picked, 18)

    def test_超范围提走被拒绝(self):
        with self.assertRaises(ReceiptError):
            self.service.apply_receipt(picked(units=19))
        with self.assertRaises(ReceiptError):
            self.service.apply_receipt(
                picked(receipt="Q9", package="S4", station="D1")
            )

    def test_退回释放在途并在视图中显示净在途为零(self):
        self.service.apply_receipt(picked())
        self.service.apply_receipt(
            {**picked(receipt="Q3", at="2026-12-03T11:25:00+08:00"),
             "kind": "returned"}
        )
        stock = self.service.inventory.stock("S1")
        self.assertEqual(stock.picked, 0)
        self.assertEqual(stock.returned, 18)
        d1 = next(
            s for s in self.service.customer_view("SO-1")["stations"]
            if s["station_id"] == "D1"
        )
        self.assertEqual(d1["picked_up_units"], 0)
        self.assertEqual(d1["picked_up_gross_units"], 18)
        self.assertEqual(d1["returned_units"], 18)
        # 退回的完好实物可以再次参与承诺
        self.assertEqual(self.service.inventory.shippable("S1"), 18)

    def test_未知凭证类型与缺字段被拒绝(self):
        bad = picked()
        bad["kind"] = "lost"
        with self.assertRaises(ReceiptError):
            self.service.apply_receipt(bad)
        with self.assertRaises(ReceiptError):
            self.service.apply_receipt({**picked(receipt="Q4"), "carrier": ""})

    def test_带更正标识的同号凭证调整单元数并重记账(self):
        self.service.apply_receipt(picked())
        self.assertEqual(self.service.inventory.stock("S1").picked, 18)
        corrected = {
            **picked(),
            "units": 16,
            "corrected": "C1",
            "at": "2026-12-03T10:20:00+08:00",
        }
        event = self.service.apply_receipt(corrected)
        self.assertEqual(event.corrected, "C1")
        stock = self.service.inventory.stock("S1")
        self.assertEqual(stock.picked, 16)
        self.assertEqual(stock.committed.get("SO-1"), 2)
        # 原编号仍只保留一条记录
        view = self.service.customer_view("SO-1")
        self.assertEqual(len(view["receipts"]), 1)
        self.assertEqual(view["receipts"][0]["units"], 16)

    def test_更正改变交接类型仍需原承运方核实(self):
        self.service.apply_receipt(picked())
        with self.assertRaises(ReceiptError) as ctx:
            self.service.apply_receipt(
                {**picked(), "kind": "delivered", "corrected": "C2"}
            )
        self.assertEqual(ctx.exception.verify_by, "CT-02")

    def test_非原承运方的更正被拒绝(self):
        self.service.apply_receipt(picked())
        with self.assertRaises(ReceiptError) as ctx:
            self.service.apply_receipt(
                {**picked(), "units": 16, "carrier": "CT-99", "corrected": "C3"}
            )
        self.assertEqual(ctx.exception.verify_by, "CT-02")

    def test_整组工位全部签收后确认关闭并显示完整送达(self):
        receipts = [
            ("Q1", "S1", "D1", 18),
            ("Q2", "S2", "D2", 12),
            ("Q3", "S3", "P8", 5),
        ]
        for i, (receipt, package, station, units) in enumerate(receipts):
            base = {
                "receipt": receipt, "carrier": "CT-02", "request": "SO-1",
                "package": package, "station": station, "units": units,
                "at": f"2026-12-03T1{i}:00:00+08:00",
            }
            self.service.apply_receipt({**base, "kind": "picked_up"})
            self.service.apply_receipt(
                {**base, "receipt": receipt + "D",
                 "kind": "delivered",
                 "at": f"2026-12-03T1{i}:30:00+08:00"}
            )
        view = self.service.customer_view("SO-1")
        self.assertTrue(view["complete"])
        self.assertTrue(view["closed"])
        self.assertTrue(
            all(s["status"] == "delivered" for s in view["stations"])
        )


if __name__ == "__main__":
    unittest.main()
