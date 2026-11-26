"""从《试供交接格式》的三份 JSON 材料加载并驱动服务。

加载按记录中的时间点重放，保证服务状态与各方记录一致：
1. 先忽略损坏记录，在完好库存上由求解器给出方案，签可承诺的原方案；
2. 再按时间顺序应用损坏事件与承运凭证。

这样样例中“受损前已签原承诺、已提走部分货物”的情形可以被完整接管。
加载器只做接管，不替销售做方案选择：需要指定方案时可在返回的服务上
用 :meth:`TrialSupplyService.suggest_plans` 与 ``commit_plan`` 自行选择。
"""
from __future__ import annotations

import json
from pathlib import Path

from .errors import CommitmentError
from .model import build_packages, build_request
from .service import TrialSupplyService


def load_materials(requirements_path, packing_path, consignments_path) -> TrialSupplyService:
    requirements = json.loads(Path(requirements_path).read_text(encoding="utf-8"))
    packing_rows = json.loads(Path(packing_path).read_text(encoding="utf-8"))
    consignments = json.loads(Path(consignments_path).read_text(encoding="utf-8"))

    service = TrialSupplyService()
    order = build_request(requirements)
    service.register_request(order)

    damage_rows = [row for row in packing_rows if row.get("kind") == "damaged"]
    healthy_rows = [row for row in packing_rows if row.get("kind") != "damaged"]
    service.register_packages(build_packages(healthy_rows))

    plans = service.suggest_plans(order.request)
    committable = [plan for plan in plans if plan.committable]
    if not committable:
        raise CommitmentError(
            f"申请 {order.request} 在完好库存上也没有可承诺方案，"
            "仅有建议方案，等待配齐后再签"
        )
    # 默认接管口径：优先不含替代的原方案；销售也可在服务上另行选择
    original = next(
        (
            plan
            for plan in committable
            if all(line.consent_id is None for line in plan.lines)
        ),
        committable[0],
    )
    first_event_at = min(
        [row["at"] for row in damage_rows]
        + [row["at"] for row in consignments],
        default=order.deadline.isoformat(),
    )
    service.commit_plan(order.request, original, at=first_event_at)

    events = [
        ("damage", row, row["at"]) for row in damage_rows
    ] + [
        ("receipt", row, row["at"]) for row in consignments
    ]
    for kind, payload, _at in sorted(events, key=lambda item: item[2]):
        if kind == "damage":
            service.report_damage(payload["package"], at=payload["at"])
        else:
            service.apply_receipt(payload)
    return service
