"""承诺与库存：承诺即锁、浏览不锁、受损留缺件、撤单、有效期承诺限制。"""
import unittest

from fixtures import make_order, make_packages, make_service
from trial_supply.errors import CommitmentError, PlanError, RequestError


class CommitmentRules(unittest.TestCase):
    def test_浏览建议不锁定库存(self):
        service, order = make_service()
        before = service.warehouse_view()
        service.suggest_plans(order.request)
        service.suggest_plans(order.request)
        after = service.warehouse_view()
        self.assertEqual(before, after)

    def test_承诺后库存被锁定且其他申请不能再答应同一份额(self):
        service, order = make_service()
        plan = next(
            p for p in service.suggest_plans(order.request)
            if all(line.consent_id is None for line in p.lines)
        )
        service.commit_plan(order.request, plan, at=order.deadline)
        self.assertEqual(service.inventory.shippable("S1"), 0)
        self.assertEqual(service.inventory.shippable("S2"), 0)
        self.assertEqual(service.inventory.shippable("S3"), 3)

        other = make_order(request="SO-2")
        service.register_request(other)
        # S1/S2 已锁定，SO-2 的同结构需求不存在可承诺方案
        self.assertFalse(
            [p for p in service.suggest_plans("SO-2") if p.committable]
        )

    def test_计划件方案不能承诺(self):
        packages = make_packages(
            [
                {"id": "S5", "fill": "Y14", "grade": "P1", "units": 40,
                 "divisible": True, "valid_to": "2026-12-18", "projected": True},
            ]
        )
        service, order = make_service(
            order=make_order(same_fill=[], combine=[["D1", "D2", "P8"]]),
            packages=packages,
        )
        plans = service.suggest_plans(order.request)
        self.assertTrue(plans)
        with self.assertRaises(CommitmentError):
            service.commit_plan(order.request, plans[0], at=order.deadline)

    def test_有效期不覆盖时限的方案不能承诺(self):
        packages = make_packages(
            [
                {"id": "S1", "fill": "PT71", "grade": "P1", "units": 18,
                 "divisible": False, "valid_to": "2026-12-02"},
                {"id": "S2", "fill": "PT71", "grade": "P1", "units": 12,
                 "divisible": False, "valid_to": "2026-12-08"},
                {"id": "S3", "fill": "PT72", "grade": "P1", "units": 8,
                 "divisible": True, "valid_to": "2026-12-06"},
            ]
        )
        service, order = make_service(packages=packages)
        plans = [p for p in service.suggest_plans(order.request) if p.committable]
        self.assertFalse(plans)

    def test_同一申请不能重复承诺(self):
        service, order = make_service()
        plan = service.suggest_plans(order.request)[0]
        service.commit_plan(order.request, plan, at=order.deadline)
        with self.assertRaises(CommitmentError):
            service.commit_plan(order.request, plan, at=order.deadline)


class DamageAndWithdrawal(unittest.TestCase):
    def _committed_service(self):
        service, order = make_service()
        plan = next(
            p for p in service.suggest_plans(order.request)
            if all(line.consent_id is None for line in p.lines)
        )
        service.commit_plan(order.request, plan, at=order.deadline)
        return service, order

    def test_受损停止交货并保留原承诺与缺件(self):
        service, order = self._committed_service()
        shortfalls = service.report_damage(
            "S2", at="2026-12-03T10:40:00+08:00"
        )
        self.assertEqual(len(shortfalls), 1)
        self.assertEqual(shortfalls[0].station_id, "D2")
        self.assertEqual(shortfalls[0].units, 12)
        self.assertEqual(service.inventory.shippable("S2"), 0)

        view = service.customer_view(order.request)
        d2 = next(s for s in view["stations"] if s["station_id"] == "D2")
        self.assertEqual(d2["status"], "shortfall")
        self.assertEqual(d2["shortfall_units"], 12)
        # 原承诺行仍然可见，没有被未批准的替代件替换
        self.assertEqual(d2["lines"][0]["package_id"], "S2")
        self.assertEqual(d2["signed_consents"], [])
        # 缺件工位无法给出预计完成时间
        self.assertIsNone(view["expected_complete_at"])
        self.assertFalse(view["complete"])

    def test_等待改用期间未受损的承诺继续保留(self):
        service, order = self._committed_service()
        service.report_damage("S2", at="2026-12-03T10:40:00+08:00")
        view = service.customer_view(order.request)
        p8 = next(s for s in view["stations"] if s["station_id"] == "P8")
        self.assertEqual(p8["status"], "promised")
        self.assertEqual(p8["promised_units"], 5)
        self.assertEqual(service.inventory.shippable("S3"), 3)

    def test_客户可撤掉尚未交接的剩余部分并释放库存(self):
        service, order = self._committed_service()
        service.report_damage("S2", at="2026-12-03T10:40:00+08:00")
        events = service.withdraw_remainder(
            order.request, at="2026-12-03T12:00:00+08:00"
        )
        # 尚无任何交接，三个工位的剩余部分都可撤
        self.assertEqual({event.station_id for event in events}, {"D1", "D2", "P8"})
        # S3 的 5 个承诺单元被释放，恢复 8 个可发；S1 也恢复可发
        self.assertEqual(service.inventory.shippable("S3"), 8)
        self.assertEqual(service.inventory.shippable("S1"), 18)
        view = service.customer_view(order.request)
        self.assertTrue(view["closed"])
        for sid in ("D1", "D2", "P8"):
            station = next(s for s in view["stations"] if s["station_id"] == sid)
            self.assertEqual(station["status"], "withdrawn")

    def test_已交承运的份额不能被撤掉(self):
        service, order = self._committed_service()
        service.apply_receipt(
            {
                "receipt": "Q1", "carrier": "CT", "kind": "picked_up",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T10:05:00+08:00",
            }
        )
        events = service.withdraw_remainder(
            order.request, at="2026-12-03T12:00:00+08:00"
        )
        self.assertNotIn("D1", {event.station_id for event in events})
        d1 = next(
            s for s in service.customer_view(order.request)["stations"]
            if s["station_id"] == "D1"
        )
        self.assertEqual(d1["status"], "in_transit")


class WarehouseView(unittest.TestCase):
    def test_仓班视图包含分装批与可发数量(self):
        service, order = make_service()
        row = next(
            item for item in service.warehouse_view() if item["package_id"] == "S3"
        )
        self.assertEqual(row["fill"], "PT72")
        self.assertEqual(row["shippable_units"], 8)
        self.assertFalse(row["projected"])
        projected = next(
            item for item in service.warehouse_view() if item["package_id"] == "S5"
        )
        self.assertTrue(projected["projected"])
        self.assertEqual(projected["shippable_units"], 0)


if __name__ == "__main__":
    unittest.main()
