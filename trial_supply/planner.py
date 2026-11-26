"""方案求解：在库存与替代同意约束下枚举可满足工位的具体方案。

求解规则（对应业务口径）：
- 每个工位的用量必须足额，且只能由等级/用途相符的包装件承担；
- 同次分装组内的工位必须来自同一分装批（fill）；
- 可拆件共同划出的工位必须同属一个 combine_allowed 集合；
- 不可拆件只能整件分配给用量恰好相等的单个工位；
- 替代只能由覆盖相应工位的签认支撑；同次分装组若整体改用，
  必须由一份覆盖全组的同意支撑，不允许把各自只含单工位的同意拼成成套批准；
- 有效期必须覆盖送齐时限；
- 计划件（projected）与受损件可以出现在建议里，但方案带阻断项、不能承诺。
"""
from __future__ import annotations

from .errors import RequestError
from .inventory import Inventory
from .model import (
    AllocationLine,
    OrderRequest,
    Plan,
    SubstitutionConsent,
    make_plan,
)

# 分配元组：(包装件, 工位, 单元数, 替代同意编号|None)
Assignment = tuple[str, str, int, str | None]


class Planner:
    def __init__(self, inventory: Inventory):
        self.inventory = inventory

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------

    def suggest(
        self,
        order: OrderRequest,
        *,
        station_ids: set[str] | None = None,
        ignore_request: str | None = None,
    ) -> list[Plan]:
        """枚举满足工位的具体方案，去重并按可承诺优先排序。

        station_ids 给定时只规划这些工位（用于整组重发补齐指定工位），
        同次分装/可合并分量按目标工位裁剪；ignore_request 表示计算容量时
        忽略该申请自身已占的承诺（同一轮确认重新求解时使用）。
        """
        target = set(order.stations) if station_ids is None else set(station_ids)
        unknown = target - set(order.stations)
        if unknown:
            raise RequestError(f"规划引用了不存在的工位：{sorted(unknown)}")
        # 同次分装组要么整体在目标内，要么整体不参与
        for group in order.same_fill_groups:
            if group & target and not group <= target:
                raise RequestError(
                    f"同次分装组 {sorted(group)} 必须整体规划，不能只取部分工位"
                )
        components = [
            component & target
            for component in order.combine_components()
            if component & target
        ]
        seen: dict[str, Plan] = {}
        self._walk(order, components, target, ignore_request, 0, {}, [], seen)
        return sorted(
            seen.values(),
            key=lambda plan: (not plan.committable, plan.id),
        )

    # ------------------------------------------------------------------
    # 递归：逐工位组（同次分装/可合并的并查集分量）枚举
    # ------------------------------------------------------------------

    def _walk(
        self,
        order: OrderRequest,
        components: list[frozenset[str]],
        target: set[str],
        ignore_request: str | None,
        idx: int,
        remaining: dict[str, int],
        chosen: list[list[Assignment]],
        seen: dict[str, Plan],
    ) -> None:
        if idx == len(components):
            plan = self._build_plan(order, chosen, target)
            if plan is not None:
                seen.setdefault(plan.id, plan)
            return
        component = components[idx]
        for choice in self._choices(order, component):
            for allocation in self._allocate(
                order, component, choice, remaining, ignore_request
            ):
                new_remaining = dict(remaining)
                for package_id, _station_id, units, _consent in allocation:
                    new_remaining[package_id] = (
                        new_remaining.get(
                            package_id, self._cap(package_id, ignore_request)
                        )
                        - units
                    )
                self._walk(
                    order,
                    components,
                    target,
                    ignore_request,
                    idx + 1,
                    new_remaining,
                    chosen + [allocation],
                    seen,
                )

    # ------------------------------------------------------------------
    # 一个工位组内的等级/用途选择（原方案或整组替代）
    # ------------------------------------------------------------------

    def _choices(
        self, order: OrderRequest, component: frozenset[str]
    ) -> list[dict[str, tuple[str, str, str | None]]]:
        """返回 station_id -> (等级, 用途, 替代同意编号|None) 的可选映射。"""
        choices: list[dict[str, tuple[str, str, str | None]]] = [
            {
                sid: (order.stations[sid].grade, order.stations[sid].use, None)
                for sid in component
            }
        ]
        for consent in order.substitutions.values():
            if not self._consent_covers(consent, component):
                continue
            choice: dict[str, tuple[str, str, str | None]] = {}
            for sid in component:
                station = order.stations[sid]
                if station.grade != consent.from_grade or station.use != consent.use:
                    break
                choice[sid] = (consent.to_grade, consent.use, consent.id)
            else:
                choices.append(choice)
        return choices

    @staticmethod
    def _consent_covers(
        consent: SubstitutionConsent, component: frozenset[str]
    ) -> bool:
        # 单工位组：同意包含该工位即可（客户可为申请中的部分工位签同意）
        if len(component) == 1:
            return next(iter(component)) in consent.stations
        # 多工位（含同次分装组）：必须由一份覆盖全组的同意支撑，禁止拼接
        return component <= consent.stations

    # ------------------------------------------------------------------
    # 固定等级选择后，逐工位枚举包装件分配
    # ------------------------------------------------------------------

    def _allocate(
        self,
        order: OrderRequest,
        component: frozenset[str],
        choice: dict[str, tuple[str, str, str | None]],
        remaining: dict[str, int],
        ignore_request: str | None,
    ) -> list[list[Assignment]]:
        station_ids = sorted(component)
        results: list[list[Assignment]] = []

        def eligible(station_id: str):
            grade, _use, _consent = choice[station_id]
            records = []
            for package_id in sorted(self.inventory._stock):  # noqa: SLF001
                record = self.inventory.get(package_id)
                if record.grade != grade:
                    continue
                if record.valid_until(order.deadline) < order.deadline:
                    continue
                # 受损件仍可出现在建议里，但方案会带阻断项，不能承诺
                records.append(record)
            return records

        pool = {sid: eligible(sid) for sid in station_ids}

        def fill(i: int, caps: dict[str, int], picked: list[Assignment]) -> None:
            if i == len(station_ids):
                results.append(list(picked))
                return
            sid = station_ids[i]
            _grade, _use, consent_id = choice[sid]
            need = order.stations[sid].units
            for record in pool[sid]:
                cap = caps.get(record.id, self._cap(record.id, ignore_request))
                if record.divisible:
                    amount = min(need, cap)
                    if amount <= 0:
                        continue
                    new_caps = dict(caps)
                    new_caps[record.id] = cap - amount
                    picked.append((record.id, sid, amount, consent_id))
                    fill(i + 1, new_caps, picked)
                    picked.pop()
                else:
                    if record.units != need or cap < record.units:
                        continue
                    new_caps = dict(caps)
                    new_caps[record.id] = cap - record.units
                    picked.append((record.id, sid, record.units, consent_id))
                    fill(i + 1, new_caps, picked)
                    picked.pop()

        fill(0, dict(remaining), [])
        return results

    def _cap(self, package_id: str, ignore_request: str | None = None) -> int:
        """建议口径下的可用上限。

        实物余量扣除现有锁定；计划件与受损件按标称数量参与建议，
        由方案阻断项标明不能承诺，而不是直接从建议中消失。
        ignore_request 名下的承诺不计入锁定（同一轮确认重新求解）。
        """
        stock = self.inventory.stock(package_id)
        if stock.record.projected or stock.record.damaged:
            return stock.record.units
        locked = stock.locked_units
        if ignore_request is not None:
            locked -= stock.committed.get(ignore_request, 0)
        return max(stock.record.units - locked, 0)

    # ------------------------------------------------------------------
    # 方案装配与跨工位约束校验
    # ------------------------------------------------------------------

    def _build_plan(
        self,
        order: OrderRequest,
        chosen: list[list[Assignment]],
        target: set[str],
    ) -> Plan | None:
        lines: list[AllocationLine] = []
        projected: set[str] = set()
        damaged: set[str] = set()
        package_stations: dict[str, set[str]] = {}
        for allocation in chosen:
            for package_id, station_id, units, consent_id in allocation:
                record = self.inventory.get(package_id)
                lines.append(
                    AllocationLine(
                        package_id=package_id,
                        station_id=station_id,
                        units=units,
                        fill=record.fill,
                        grade=record.grade,
                        use=order.stations[station_id].use,
                        consent_id=consent_id,
                    )
                )
                package_stations.setdefault(package_id, set()).add(station_id)
                if record.projected:
                    projected.add(package_id)
                if record.damaged:
                    damaged.add(package_id)

        if not self._same_fill_ok(order, lines):
            return None
        if not self._combine_ok(order, package_stations):
            return None
        for sid in target:
            station = order.stations[sid]
            provided = sum(line.units for line in lines if line.station_id == sid)
            if provided != station.units:
                return None

        blockers = [
            f"包装件 {package_id} 为计划件（projected），尚无实物，不能据此承诺"
            for package_id in sorted(projected)
        ] + [
            f"包装件 {package_id} 已受损，停止交货，不能据此承诺"
            for package_id in sorted(damaged)
        ]
        return make_plan(
            order.request,
            lines,
            not_physical=bool(projected) or bool(damaged),
            blockers=blockers,
        )

    @staticmethod
    def _same_fill_ok(order: OrderRequest, lines: list[AllocationLine]) -> bool:
        for group in order.same_fill_groups:
            fills = {line.fill for line in lines if line.station_id in group}
            if len(fills) > 1:
                return False
        return True

    @staticmethod
    def _combine_ok(
        order: OrderRequest, package_stations: dict[str, set[str]]
    ) -> bool:
        for stations in package_stations.values():
            if len(stations) <= 1:
                continue
            if not any(stations <= group for group in order.combine_allowed):
                return False
        return True
