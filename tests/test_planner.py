"""求解器规则：同次分装、可合并、可拆/不可拆、有效期、替代同意与计划件。"""
import unittest

from fixtures import (
    consent_u7,
    consent_u8,
    make_order,
    make_packages,
    make_service,
    standard_packages,
)
from trial_supply.inventory import Inventory
from trial_supply.planner import Planner
from trial_supply.model import build_request
from trial_supply.service import TrialSupplyService


class PlannerRules(unittest.TestCase):
    def test_原方案可承诺且按同次分装同批(self):
        service, order = make_service()
        plans = service.suggest_plans(order.request)
        self.assertTrue(plans)
        plan = next(
            p for p in plans if all(line.consent_id is None for line in p.lines)
        )
        self.assertTrue(plan.committable)
        fills = {
            line.fill for line in plan.lines if line.station_id in {"D1", "D2"}
        }
        self.assertEqual(fills, {"PT71"})
        self.assertEqual(plan.station_units("D1"), 18)
        self.assertEqual(plan.station_units("D2"), 12)
        self.assertEqual(plan.station_units("P8"), 5)

    def test_不可拆件只能整件给用量恰好相等的工位(self):
        packages = make_packages(
            [
                {"id": "S1", "fill": "PT71", "grade": "P1", "units": 20,
                 "divisible": False, "valid_to": "2026-12-08"},
                {"id": "S3", "fill": "PT72", "grade": "P1", "units": 40,
                 "divisible": True, "valid_to": "2026-12-06"},
                {"id": "S6", "fill": "PT73", "grade": "P1", "units": 12,
                 "divisible": True, "valid_to": "2026-12-06"},
                {"id": "S7", "fill": "PT74", "grade": "P1", "units": 8,
                 "divisible": True, "valid_to": "2026-12-06"},
            ]
        )
        order = make_order(same_fill=[], combine=[])
        plans = Planner(Inventory(packages)).suggest(order)
        # S1 标称 20 与任何工位用量都不相等，不能进入任何方案
        self.assertTrue(plans)
        for plan in plans:
            self.assertNotIn("S1", plan.packages())

    def test_可拆件共用工位必须落在可合并组(self):
        packages = make_packages(
            [
                {"id": "S3", "fill": "PT72", "grade": "P1", "units": 40,
                 "divisible": True, "valid_to": "2026-12-06"},
            ]
        )
        # D1 与 P8 不在任何 combine_allowed 集合内；同时去掉同次分装约束
        order = make_order(same_fill=[], combine=[["D1", "D2"]])
        plans = Planner(Inventory(packages)).suggest(order)
        for plan in plans:
            stations = {}
            for line in plan.lines:
                stations.setdefault(line.package_id, set()).add(line.station_id)
            for shared in stations.values():
                if len(shared) > 1:
                    self.assertTrue(
                        shared <= {"D1", "D2"},
                        "不可合并的工位不能共用一个可拆件",
                    )

    def test_有效期不能覆盖送齐时限的包装件被排除(self):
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
        order = make_order()
        plans = Planner(Inventory(packages)).suggest(order)
        for plan in plans:
            self.assertNotIn("S1", plan.packages())

    def test_计划件只进建议且方案不可承诺(self):
        packages = make_packages(
            [
                {"id": "S5", "fill": "Y14", "grade": "P1", "units": 40,
                 "divisible": True, "valid_to": "2026-12-18", "projected": True},
            ]
        )
        order = make_order(same_fill=[], combine=[["D1", "D2", "P8"]])
        plans = Planner(Inventory(packages)).suggest(order)
        self.assertTrue(plans)
        for plan in plans:
            self.assertFalse(plan.committable)
            self.assertTrue(plan.not_physical)
            self.assertTrue(any("projected" in text for text in plan.blockers))

    def test_整组替代必须由覆盖全组的一份同意支撑(self):
        # 只有单工位同意 U7 时，同次分装组 D1/D2 不存在成套替代方案
        order = make_order(consents=[consent_u7()])
        packages = standard_packages()
        plans = Planner(Inventory(packages)).suggest(order)
        for plan in plans:
            consent_ids = {line.consent_id for line in plan.lines if line.consent_id}
            self.assertNotIn(
                "U7",
                consent_ids & {line.consent_id for line in plan.lines
                               if line.station_id == "D2"},
            )
            substituted = [
                line for line in plan.lines
                if line.station_id in {"D1", "D2"} and line.consent_id
            ]
            if substituted:
                self.fail("单工位同意不能拼成同次分装组的成套替代")

    def test_覆盖全组的同意可以产生成套替代方案(self):
        order = make_order(consents=[consent_u7(), consent_u8()])
        plans = Planner(Inventory(standard_packages())).suggest(order)
        u8_plans = [
            plan for plan in plans
            if {line.consent_id for line in plan.lines if line.station_id in {"D1", "D2"}}
            == {"U8"}
        ]
        self.assertTrue(u8_plans)
        for plan in u8_plans:
            self.assertTrue(plan.committable)
            grades = {
                line.grade for line in plan.lines
                if line.station_id in {"D1", "D2"}
            }
            self.assertEqual(grades, {"P2"})

    def test_同意只对列出的工位有效(self):
        order = make_order(consents=[consent_u7()])  # U7 只含 D1
        service = TrialSupplyService()
        service.register_request(order)
        service.register_packages(standard_packages())
        plans = service.suggest_plans(order.request)
        for plan in plans:
            for line in plan.lines:
                if line.consent_id == "U7":
                    self.assertEqual(line.station_id, "D1")

    def test_方案编号稳定且内容相同的方案去重(self):
        service, order = make_service()
        first = service.suggest_plans(order.request)
        second = service.suggest_plans(order.request)
        self.assertEqual([p.id for p in first], [p.id for p in second])
        self.assertEqual(len({p.id for p in first}), len(first))

    def test_样例需求可由交换格式直接构造(self):
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        data = json.loads((root / "inputs" / "requirements.json").read_text("utf-8"))
        order = build_request(data)
        self.assertEqual(order.request, "SO-14")
        self.assertEqual(set(order.stations), {"D1", "D2", "P8"})
        self.assertIn("U7", order.substitutions)
        self.assertIn("U12", order.resend_approvals)


if __name__ == "__main__":
    unittest.main()
