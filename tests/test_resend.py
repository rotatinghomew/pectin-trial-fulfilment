"""整组重发：换分装批需整组同意且原样有确定退回记录。"""
import unittest

from fixtures import consent_u8, make_order, make_service
from trial_supply.errors import ResendError


class ResendRules(unittest.TestCase):
    def _flow(self, *, consents=(), approvals=()):
        resend_approval = {
            "id": "U12", "stations": ["D1", "D2"],
            "accepted_at": "2026-12-03T11:14:00+08:00",
            "replace_picked": ["QA410"],
        }
        order = make_order(
            consents=[consent_u8(), *consents],
            resend_approvals=[resend_approval, *approvals],
        )
        service, order = make_service(order=order)
        plan = next(
            p for p in service.suggest_plans(order.request)
            if all(line.consent_id is None for line in p.lines)
        )
        service.commit_plan(order.request, plan, at=order.deadline)
        service.apply_receipt(
            {
                "receipt": "QA410", "carrier": "CT-02", "kind": "picked_up",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T10:05:00+08:00",
            }
        )
        service.report_damage("S2", at="2026-12-03T10:40:00+08:00")
        return service, order

    def _resend_plan(self, service, order):
        # 受损后按同意工位子集重新求解：U8 成套替代，S4 可拆、同批（Y13）
        plans = [
            p for p in service.suggest_plans(
                order.request,
                station_ids={"D1", "D2"},
                ignore_own_commitment=True,
            )
            if p.committable
            and {line.consent_id for line in p.lines} == {"U8"}
        ]
        self.assertTrue(plans, "应存在 U8 成套替代的可承诺方案")
        return plans[0]

    def test_未退回前重发被拒绝且视图不显示完整送达(self):
        service, order = self._flow()
        plan = self._resend_plan(service, order)
        with self.assertRaises(ResendError) as ctx:
            service.commit_resend(
                order.request, "U12", plan, at="2026-12-03T11:20:00+08:00"
            )
        self.assertIn("QA410", str(ctx.exception))

        view = service.customer_view(order.request)
        self.assertFalse(view["complete"])
        for sid in ("D1", "D2"):
            station = next(s for s in view["stations"] if s["station_id"] == sid)
            self.assertIsNotNone(station["resend_blocked"])
            self.assertEqual(
                station["resend_blocked"]["awaiting_return_receipts"], ["QA410"]
            )

    def test_确定退回后整组重发成立并保留原承诺历史(self):
        service, order = self._flow()
        service.apply_receipt(
            {
                "receipt": "QA419", "carrier": "CT-02", "kind": "returned",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T11:25:00+08:00",
            }
        )
        plan = self._resend_plan(service, order)
        confirmation = service.commit_resend(
            order.request, "U12", plan, at="2026-12-03T11:30:00+08:00"
        )
        self.assertEqual(len(confirmation.resends), 1)
        record = confirmation.resends[0]
        self.assertEqual(record["approval_id"], "U12")
        self.assertEqual(record["replaced_receipts"], ["QA410"])
        old_packages = {line["package_id"] for line in record["old_lines"]}
        self.assertEqual(old_packages, {"S1", "S2"})

        view = service.customer_view(order.request)
        d1 = next(s for s in view["stations"] if s["station_id"] == "D1")
        d2 = next(s for s in view["stations"] if s["station_id"] == "D2")
        self.assertEqual({line["package_id"] for line in d1["lines"]}, {"S4"})
        self.assertEqual({line["package_id"] for line in d2["lines"]}, {"S4"})
        self.assertEqual(d1["signed_consents"], ["U8"])
        # 已出运份额与分装约束作为历史留在本轮确认里
        self.assertEqual(
            [r["receipt"] for r in view["receipts"]], ["QA410", "QA419"]
        )
        self.assertTrue(d1["resend_history"])
        self.assertTrue(d2["resend_history"])
        # 新承诺已锁库存
        self.assertLess(service.inventory.shippable("S4"), 31)

    def test_无整组同意不能重发(self):
        order = make_order(
            consents=[consent_u8()],
            resend_approvals=[],
        )
        service, order = make_service(order=order)
        plan = next(
            p for p in service.suggest_plans(order.request)
            if all(line.consent_id is None for line in p.lines)
        )
        service.commit_plan(order.request, plan, at=order.deadline)
        service.apply_receipt(
            {
                "receipt": "QA410", "carrier": "CT-02", "kind": "picked_up",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T10:05:00+08:00",
            }
        )
        service.report_damage("S2", at="2026-12-03T10:40:00+08:00")
        service.apply_receipt(
            {
                "receipt": "QA419", "carrier": "CT-02", "kind": "returned",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T11:25:00+08:00",
            }
        )
        replacement = next(
            p for p in service.suggest_plans(
                order.request,
                station_ids={"D1", "D2"},
                ignore_own_commitment=True,
            )
            if p.committable and p.lines[0].consent_id == "U8"
        )
        with self.assertRaises(ResendError):
            service.commit_resend(
                order.request, "U12", replacement, at="2026-12-03T11:30:00+08:00"
            )

    def test_分装批未变不构成重发应继续履行原承诺(self):
        service, order = self._flow()
        service.apply_receipt(
            {
                "receipt": "QA419", "carrier": "CT-02", "kind": "returned",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T11:25:00+08:00",
            }
        )
        # 原分装批 PT71 的方案（D1 用退回后恢复可发的 S1，D2 只能用受损的 S2）
        same_fill_plans = [
            p for p in service.suggest_plans(
                order.request,
                station_ids={"D1", "D2"},
                ignore_own_commitment=True,
            )
            if {line.fill for line in p.lines} == {"PT71"}
        ]
        self.assertTrue(same_fill_plans)
        with self.assertRaises(ResendError):
            service.commit_resend(
                order.request, "U12", same_fill_plans[0],
                at="2026-12-03T11:30:00+08:00",
            )

    def test_重发方案只能承接有效期限内能补齐的工位(self):
        service, order = self._flow()
        service.apply_receipt(
            {
                "receipt": "QA419", "carrier": "CT-02", "kind": "returned",
                "request": order.request, "package": "S1", "station": "D1",
                "units": 18, "at": "2026-12-03T11:25:00+08:00",
            }
        )
        # 把 S4 改成过期件：替代方案不再可承诺
        stock = service.inventory.stock("S4")
        object.__setattr__(stock, "record", _expired(stock.record))
        plans = service.suggest_plans(
            order.request,
            station_ids={"D1", "D2"},
            ignore_own_commitment=True,
        )
        self.assertTrue(plans)
        self.assertFalse(any(plan.committable for plan in plans))
        with self.assertRaises(ResendError):
            service.commit_resend(
                order.request, "U12", plans[0], at="2026-12-03T11:30:00+08:00"
            )


def _expired(record):
    from trial_supply.model import PackageRecord

    return PackageRecord(
        id=record.id, fill=record.fill, grade=record.grade, units=record.units,
        divisible=record.divisible, valid_to="2026-12-01",
        projected=record.projected, damaged=record.damaged,
        damaged_at=record.damaged_at,
    )


if __name__ == "__main__":
    unittest.main()
