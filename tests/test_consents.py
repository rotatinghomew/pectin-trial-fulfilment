"""替代同意的成套性：禁止两份单工位同意拼成破坏同批要求的批准。"""
import unittest

from fixtures import consent_u7, consent_u8, make_order, make_service
from trial_supply.errors import PlanError
from trial_supply.model import AllocationLine, make_plan


class ConsentComposition(unittest.TestCase):
    def test_两份单工位同意不能拼成成套替代(self):
        # 构造第二份只覆盖 D2 的单工位同意 U9
        u9 = {
            "id": "U9", "stations": ["D2"], "from": "P1", "to": "P2",
            "use": "gel", "accepted_at": "2026-12-03T11:10:00+08:00",
        }
        order = make_order(consents=[consent_u7(), u9])
        service, order = make_service(order=order)

        # 手工拼出 D1 用 U7、D2 用 U9 的“成套”方案：两份同意各管一个工位
        lines = [
            AllocationLine("S4", "D1", 18, "Y13", "P2", "gel", "U7"),
            AllocationLine("S4", "D2", 12, "Y13", "P2", "gel", "U9"),
            AllocationLine("S3", "P8", 5, "PT72", "P1", "viscosity", None),
        ]
        plan = make_plan(order.request, lines, not_physical=False)
        with self.assertRaises(PlanError) as ctx:
            service.commit_plan(order.request, plan, at=order.deadline)
        self.assertIn("成套批准", str(ctx.exception))
        # 库存未被锁定
        self.assertEqual(service.inventory.shippable("S4"), 31)

    def test_求解器本身不会产出拼接方案(self):
        u9 = {
            "id": "U9", "stations": ["D2"], "from": "P1", "to": "P2",
            "use": "gel", "accepted_at": "2026-12-03T11:10:00+08:00",
        }
        order = make_order(consents=[consent_u7(), u9])
        service, order = make_service(order=order)
        for plan in service.suggest_plans(order.request):
            ids = {
                line.consent_id
                for line in plan.lines
                if line.station_id in {"D1", "D2"} and line.consent_id
            }
            self.assertNotEqual(ids, {"U7", "U9"})

    def test_一份覆盖全组的同意可以成套承诺(self):
        order = make_order(consents=[consent_u7(), consent_u8()])
        service, order = make_service(order=order)
        plan = next(
            p for p in service.suggest_plans(order.request)
            if {line.consent_id for line in p.lines if line.consent_id} == {"U8"}
        )
        confirmation = service.commit_plan(order.request, plan, at=order.deadline)
        view = service.customer_view(order.request)
        self.assertEqual(confirmation.plan.id, plan.id)
        for sid in ("D1", "D2"):
            station = next(s for s in view["stations"] if s["station_id"] == sid)
            self.assertEqual(station["signed_consents"], ["U8"])


if __name__ == "__main__":
    unittest.main()
