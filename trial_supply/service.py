"""试供应用服务：接管整组确认的承诺、改用、受损、交接、撤单与整组重发。

服务内所有状态变化都是显式操作的结果：
- ``suggest`` 只做只读求解，浏览建议不会锁定任何包装件；
- ``commit_plan`` 才形成承诺并占用库存；
- 承运凭证按《试供交接格式》登记，同号重交幂等，内容冲突需原承运方核实。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .errors import (
    CommitmentError,
    PlanError,
    ReceiptError,
    RequestError,
    ResendError,
)
from .inventory import Inventory
from .model import (
    AllocationLine,
    OrderRequest,
    PackageRecord,
    Plan,
    ReceiptEvent,
    parse_ts,
)
from .planner import Planner

RECEIPT_KINDS = ("picked_up", "returned", "delivered")
# 同号凭证冲突时需要逐项核对的字段（receipt 本身是编号，不参与比对）
RECEIPT_IDENTITY_FIELDS = (
    "carrier",
    "kind",
    "request",
    "package",
    "station",
    "units",
)


@dataclass
class Shortfall:
    """缺件：原承诺因受损等原因无法交货的部分，原承诺保留登记。"""

    package_id: str
    station_id: str
    units: int
    reason: str
    at: object


@dataclass
class Withdrawal:
    """客户撤掉的尚未交接的剩余部分。"""

    station_id: str
    units: int
    at: object


@dataclass
class Confirmation:
    """一轮整组确认：客户看到的就是这个整体。"""

    order: OrderRequest
    plan: Plan
    lines: list[AllocationLine]
    active_stations: set[str]
    shortfalls: list[Shortfall] = field(default_factory=list)
    withdrawals: list[Withdrawal] = field(default_factory=list)
    receipts: list[ReceiptEvent] = field(default_factory=list)
    resends: list[dict] = field(default_factory=list)  # 已成立的整组重发记录
    closed: bool = False


class TrialSupplyService:
    def __init__(self):
        self.orders: dict[str, OrderRequest] = {}
        self.inventory: Inventory | None = None
        self.planner: Planner | None = None
        self.confirmations: dict[str, Confirmation] = {}
        self._receipts: dict[str, ReceiptEvent] = {}

    # ------------------------------------------------------------------
    # 登记
    # ------------------------------------------------------------------

    def register_request(self, order: OrderRequest) -> None:
        if order.request in self.orders:
            raise RequestError(f"申请 {order.request} 已登记")
        self.orders[order.request] = order

    def register_packages(self, records: dict[str, PackageRecord]) -> None:
        if self.inventory is not None:
            raise RequestError("包装件台账已登记")
        self.inventory = Inventory(records)
        self.planner = Planner(self.inventory)

    # ------------------------------------------------------------------
    # 方案建议与承诺
    # ------------------------------------------------------------------

    def suggest_plans(
        self,
        request_id: str,
        *,
        station_ids: set[str] | None = None,
        ignore_own_commitment: bool = False,
    ) -> list[Plan]:
        order = self._order(request_id)
        return self.planner.suggest(
            order,
            station_ids=station_ids,
            ignore_request=request_id if ignore_own_commitment else None,
        )

    def commit_plan(self, request_id: str, plan: Plan, *, at: object) -> Confirmation:
        """把具体方案签成整组确认。计划件、锁定件、受损件一律不能承诺。"""
        order = self._order(request_id)
        self._ensure_inventory()
        if request_id in self.confirmations:
            raise CommitmentError(f"申请 {request_id} 已有整组确认")
        if plan.request != request_id:
            raise PlanError("方案与申请编号不符")
        if not plan.committable:
            raise CommitmentError("方案含计划件或存在阻断项，不能向客户承诺")

        self._validate_lines(order, plan)
        for line in plan.lines:
            stock = self.inventory.stock(line.package_id)
            record = stock.record
            if record.projected:
                raise CommitmentError(f"包装件 {line.package_id} 是计划件，不能承诺")
            if record.damaged:
                raise CommitmentError(f"包装件 {line.package_id} 已受损，不能承诺")
            if record.valid_until(order.deadline) < order.deadline:
                raise CommitmentError(
                    f"包装件 {line.package_id} 有效期不能覆盖送齐时限"
                )
            if self.inventory.shippable(line.package_id) < line.units:
                raise CommitmentError(
                    f"包装件 {line.package_id} 可发数量不足："
                    f"需 {line.units}，可发 {self.inventory.shippable(line.package_id)}"
                )
        for line in plan.lines:
            self.inventory.commit(request_id, line.package_id, line.units)
        confirmation = Confirmation(
            order=order,
            plan=plan,
            lines=list(plan.lines),
            active_stations=set(order.stations),
        )
        self.confirmations[request_id] = confirmation
        return confirmation

    def _validate_lines(
        self, order: OrderRequest, plan: Plan, *, station_filter: set[str] | None = None
    ) -> None:
        scope = set(order.stations) if station_filter is None else set(station_filter)
        # 工位足额（只核对本次方案覆盖的工位）
        for sid in scope:
            station = order.stations[sid]
            provided = sum(
                line.units for line in plan.lines if line.station_id == sid
            )
            if provided != station.units:
                raise PlanError(f"工位 {sid} 用量不足：需 {station.units}，配 {provided}")
        # 同次分装
        for group in order.same_fill_groups:
            if not group <= scope:
                continue
            fills = {line.fill for line in plan.lines if line.station_id in group}
            if len(fills) > 1:
                raise PlanError(f"同次分装组 {sorted(group)} 被拆到多个分装批")
        # 同件共用必须落在可合并组
        package_stations: dict[str, set[str]] = {}
        for line in plan.lines:
            package_stations.setdefault(line.package_id, set()).add(line.station_id)
        for package_id, stations in package_stations.items():
            if len(stations) > 1 and not any(
                stations <= group for group in order.combine_allowed
            ):
                raise PlanError(f"包装件 {package_id} 跨了不可合并的工位")
        # 等级/用途与替代同意
        for line in plan.lines:
            if line.station_id not in scope:
                continue
            station = order.stations[line.station_id]
            if line.consent_id is None:
                if line.grade != station.grade:
                    raise PlanError(
                        f"工位 {line.station_id} 使用 {line.grade} 缺少替代同意"
                    )
                continue
            consent = order.substitutions.get(line.consent_id)
            if consent is None:
                raise PlanError(f"替代同意 {line.consent_id} 不存在")
            if line.station_id not in consent.stations:
                raise PlanError(
                    f"替代同意 {consent.id} 未覆盖工位 {line.station_id}"
                )
            if (
                line.grade != consent.to_grade
                or station.grade != consent.from_grade
                or line.use != consent.use
            ):
                raise PlanError(f"替代同意 {consent.id} 与分配内容不符")
            # 成套替代禁止拼接：同次分装组内的替代行必须出自同一份全组同意
            for group in order.same_fill_groups:
                if line.station_id not in group or not group <= scope:
                    continue
                substituted = [
                    other
                    for other in plan.lines
                    if other.station_id in group and other.consent_id is not None
                ]
                if substituted and not all(
                    other.consent_id == consent.id for other in substituted
                ):
                    raise PlanError(
                        f"同次分装组 {sorted(group)} 的替代由多份同意拼成，"
                        "不构成成套批准"
                    )
                if any(other.station_id not in consent.stations for other in substituted):
                    raise PlanError(
                        f"同意 {consent.id} 未覆盖同次分装组 {sorted(group)} 全部工位"
                    )

    # ------------------------------------------------------------------
    # 受损与撤单
    # ------------------------------------------------------------------

    def report_damage(self, package_id: str, *, at: object) -> list[Shortfall]:
        """仓班发现包装件受损：停止交货，保留原承诺并登记缺件。"""
        self._ensure_inventory()
        if package_id not in self.inventory:
            raise RequestError(f"包装件 {package_id} 不存在")
        record = self.inventory.get(package_id)
        if record.damaged:
            return [
                shortfall
                for confirmation in self.confirmations.values()
                for shortfall in confirmation.shortfalls
                if shortfall.package_id == package_id
            ]
        self.inventory.mark_damaged(package_id)

        results: list[Shortfall] = []
        for request_id, confirmation in self.confirmations.items():
            stock = self.inventory.stock(package_id)
            for line in confirmation.lines:
                if line.package_id != package_id or line.station_id not in confirmation.active_stations:
                    continue
                # 已交承运或已签收的部分不受仓班受损影响，只对仍在仓的承诺登记缺件
                moved = self._moved_units(confirmation, package_id, line.station_id)
                pending = line.units - moved - self._shortfall_units(
                    confirmation, package_id, line.station_id
                )
                if pending <= 0:
                    continue
                shortfall = Shortfall(
                    package_id=package_id,
                    station_id=line.station_id,
                    units=pending,
                    reason="damaged",
                    at=at,
                )
                confirmation.shortfalls.append(shortfall)
                # 缺件部分解除承诺占用（货已不能发），原承诺行仍保留
                self.inventory.release_commitment(request_id, package_id, pending)
                results.append(shortfall)
        return results

    def withdraw_remainder(self, request_id: str, *, at: object) -> list[Withdrawal]:
        """客户撤掉尚未交接的剩余部分（含缺件工位的剩余需求）。"""
        confirmation = self._confirmation(request_id)
        if confirmation.closed:
            return []
        events: list[Withdrawal] = []
        for station_id in sorted(confirmation.active_stations):
            pending = self._pending_units(confirmation, station_id)
            if pending <= 0:
                continue
            events.append(Withdrawal(station_id=station_id, units=pending, at=at))
        for event in events:
            for line in confirmation.lines:
                if line.station_id != event.station_id:
                    continue
                already_short = self._shortfall_units(
                    confirmation, line.package_id, line.station_id
                )
                moved = self._moved_units(confirmation, line.package_id, line.station_id)
                releasable = line.units - moved - already_short
                if releasable > 0:
                    self.inventory.release_commitment(
                        request_id, line.package_id, releasable
                    )
            confirmation.active_stations.discard(event.station_id)
        confirmation.withdrawals.extend(events)
        if not confirmation.active_stations:
            confirmation.closed = True
        return events

    # ------------------------------------------------------------------
    # 承运交接
    # ------------------------------------------------------------------

    def apply_receipt(self, payload: dict) -> ReceiptEvent:
        """登记承运凭证。

        相同 receipt 重新提交且内容一致时幂等返回原事件（补回丢失的确认）；
        内容冲突时抛 :class:`ReceiptError`，附冲突字段与核实方（原承运方）。
        """
        self._ensure_inventory()
        receipt_id = payload.get("receipt")
        if not receipt_id:
            raise ReceiptError("交接凭证缺少 receipt 编号")
        kind = payload.get("kind")
        if kind not in RECEIPT_KINDS:
            raise ReceiptError(f"未知交接类型：{kind}")
        for field_name in ("carrier", "request", "package", "station"):
            if not payload.get(field_name):
                raise ReceiptError(f"交接凭证缺少字段：{field_name}")
        units = int(payload.get("units", 0))
        if units <= 0:
            raise ReceiptError("交接单元数必须为正整数")

        event = ReceiptEvent(
            receipt=receipt_id,
            carrier=payload["carrier"],
            kind=kind,
            request=payload["request"],
            package=payload["package"],
            station=payload["station"],
            units=units,
            at=parse_ts(payload["at"]),
            corrected=payload.get("corrected"),
        )

        request_id = event.request
        if request_id not in self.confirmations:
            raise ReceiptError(f"凭证指向的申请 {request_id} 没有整组确认")
        confirmation = self.confirmations[request_id]

        if receipt_id in self._receipts:
            recorded = self._receipts[receipt_id]
            # 《试供交接格式》：更正保留原编号并另带更正标识，需由原承运方核实后放行
            if payload.get("corrected"):
                if payload["carrier"] != recorded.carrier:
                    raise ReceiptError(
                        f"凭证 {receipt_id} 的更正必须由原承运方 {recorded.carrier} 核实",
                        receipt=receipt_id,
                        verify_by=recorded.carrier,
                    )
                self._replace_receipt(confirmation, recorded, event)
                return event
            conflicts = self._receipt_conflicts(recorded, event)
            if conflicts:
                raise ReceiptError(
                    f"凭证 {receipt_id} 重新提交的内容与原凭证冲突，"
                    f"应由原承运方 {recorded.carrier} 核实",
                    receipt=receipt_id,
                    conflicts=conflicts,
                    verify_by=recorded.carrier,
                )
            return recorded

        if event.station not in confirmation.active_stations:
            raise ReceiptError(
                f"工位 {event.station} 已关闭（撤单或完成），不能再登记交接"
            )
        if event.package not in self.inventory:
            raise ReceiptError(f"凭证引用了未知包装件 {event.package}")

        self._check_receipt_scope(confirmation, event)

        if kind == "picked_up":
            available = self._committed_pending(
                confirmation, event.package, event.station
            )
            if event.units > available:
                raise ReceiptError(
                    f"提走 {event.units} 超过该包装件对工位 {event.station} "
                    f"的待交承诺 {available}"
                )
            self.inventory.release_commitment(request_id, event.package, event.units)
            self.inventory.pickup(event.package, event.units)
        elif kind == "delivered":
            in_transit = self._in_transit_units(
                confirmation, event.package, event.station
            )
            if event.units > in_transit:
                raise ReceiptError(
                    f"签收 {event.units} 超过在途数量 {in_transit}"
                )
            self.inventory.deliver(event.package, event.units)
        else:  # returned
            in_transit = self._in_transit_units(
                confirmation, event.package, event.station
            )
            if event.units > in_transit:
                raise ReceiptError(
                    f"退回 {event.units} 超过在途数量 {in_transit}"
                )
            self.inventory.accept_return(event.package, event.units)

        confirmation.receipts.append(event)
        self._receipts[receipt_id] = event

        if self._station_complete(confirmation, event.station):
            confirmation.active_stations.discard(event.station)
        if not confirmation.active_stations:
            confirmation.closed = True
        return event

    @staticmethod
    def _receipt_conflicts(recorded: ReceiptEvent, event: ReceiptEvent) -> dict:
        conflicts = {}
        for name in RECEIPT_IDENTITY_FIELDS:
            new_value = getattr(event, name)
            old_value = getattr(recorded, name)
            if new_value != old_value:
                conflicts[name] = {"recorded": old_value, "received": new_value}
        return conflicts

    def _replace_receipt(
        self, confirmation: Confirmation, old: ReceiptEvent, new: ReceiptEvent
    ) -> None:
        """应用带更正标识的同号凭证：冲回原记账后按新值重记。

        更正只允许在同一申请、同一包装件/工位、同一交接类型下调整单元数；
        其余身份字段变化仍按冲突处理，由原承运方核实。
        """
        if new.kind != old.kind:
            raise ReceiptError(
                f"凭证 {old.receipt} 的更正不能改变交接类型，"
                f"应由原承运方 {old.carrier} 核实",
                receipt=old.receipt,
                verify_by=old.carrier,
            )
        delta = new.units - old.units
        if delta == 0:
            return
        request_id = confirmation.order.request
        stock = self.inventory.stock(new.package)
        if new.kind == "picked_up":
            if delta > 0:
                available = self._committed_pending(
                    confirmation, new.package, new.station
                )
                if delta > available:
                    raise ReceiptError(
                        f"更正后提走 {new.units} 超过待交承诺 "
                        f"{available + old.units}"
                    )
                self.inventory.release_commitment(request_id, new.package, delta)
                stock.picked += delta
            else:
                back = -delta
                if stock.picked < back:
                    raise ReceiptError("更正后提走数量为负，库存不允许")
                stock.picked -= back
                self.inventory.commit(request_id, new.package, back)
        elif new.kind == "delivered":
            if delta > 0:
                if delta > self._in_transit_units(
                    confirmation, new.package, new.station
                ):
                    raise ReceiptError("更正后签收数量超过在途数量")
                stock.picked -= delta
                stock.delivered += delta
            else:
                back = -delta
                if stock.delivered < back:
                    raise ReceiptError("更正后签收数量为负，库存不允许")
                stock.delivered -= back
                stock.picked += back
        else:  # returned
            if delta > 0:
                if delta > self._in_transit_units(
                    confirmation, new.package, new.station
                ):
                    raise ReceiptError("更正后退回数量超过在途数量")
                stock.picked -= delta
                stock.returned += delta
            else:
                back = -delta
                if stock.returned < back:
                    raise ReceiptError("更正后退回数量为负，库存不允许")
                stock.returned -= back
                stock.picked += back
        confirmation.receipts[confirmation.receipts.index(old)] = new
        self._receipts[old.receipt] = new

    def _check_receipt_scope(self, confirmation: Confirmation, event: ReceiptEvent) -> None:
        matching = [
            line
            for line in confirmation.lines
            if line.package_id == event.package and line.station_id == event.station
        ]
        if not matching:
            raise ReceiptError(
                f"凭证的包装件 {event.package}/工位 {event.station} "
                "不在本轮确认的承诺范围内"
            )

    # ------------------------------------------------------------------
    # 整组重发
    # ------------------------------------------------------------------

    def commit_resend(
        self, request_id: str, approval_id: str, plan: Plan, *, at: object
    ) -> Confirmation:
        """余量改成不同分装批时的整组重发。

        条件：客户已对整组签重发同意；同意点名的已提走凭证均有确定退回记录；
        新方案对组内工位足额且可承诺。未退回时本方法直接拒绝，
        客户视图继续显示原有部分与未完成补齐，不会显示完整送达。
        """
        confirmation = self._confirmation(request_id)
        order = confirmation.order
        approval = order.resend_approvals.get(approval_id)
        if approval is None:
            raise ResendError(f"重发同意 {approval_id} 不存在")
        if plan.request != request_id:
            raise ResendError("重发方案与申请编号不符")

        target_stations = set(approval.stations)
        if not target_stations:
            raise ResendError("重发同意没有覆盖任何工位")
        if any(
            sid not in confirmation.active_stations
            and self._station_complete(confirmation, sid)
            for sid in target_stations
        ):
            raise ResendError("重发同意覆盖的工位已签收完成，不能再重发")

        picked_receipts = {
            event.receipt: event
            for event in confirmation.receipts
            if event.kind == "picked_up"
        }
        unknown = set(approval.replace_picked) - picked_receipts.keys()
        if unknown:
            raise ResendError(f"重发同意点名的提走凭证不存在：{sorted(unknown)}")
        returned_receipts = {
            (event.package, event.station, event.units)
            for event in confirmation.receipts
            if event.kind == "returned"
        }
        pending_returns = []
        for receipt_id in approval.replace_picked:
            picked = picked_receipts[receipt_id]
            key = (picked.package, picked.station, picked.units)
            if key not in returned_receipts:
                pending_returns.append(receipt_id)
        if pending_returns:
            raise ResendError(
                "已出运原样尚未确定退回，不能整组重发："
                f"待退回凭证 {sorted(pending_returns)}"
            )

        covered = {line.station_id for line in plan.lines}
        if covered != target_stations:
            raise ResendError(
                f"重发方案必须且只能覆盖同意工位 {sorted(target_stations)}，"
                f"实际覆盖 {sorted(covered)}"
            )
        # 整组重发仅用于余量改成不同分装批；分装批未变应继续履行原承诺
        old_fills = {
            line.fill
            for line in confirmation.lines
            if line.station_id in target_stations
        }
        new_fills = {line.fill for line in plan.lines}
        if old_fills == new_fills:
            raise ResendError(
                f"新方案分装批 {sorted(new_fills)} 与原承诺相同，"
                "不构成整组重发，应继续履行原承诺"
            )
        self._validate_lines(order, plan, station_filter=target_stations)
        if not plan.committable:
            raise CommitmentError(
                "重发方案含计划件、受损件或其他阻断项，不能据此承诺："
                + "；".join(plan.blockers)
            )
        for line in plan.lines:
            if self.inventory.shippable(line.package_id) < line.units:
                raise CommitmentError(
                    f"重发包装件 {line.package_id} 可发数量不足"
                )

        # 归档旧承诺行（保留在确认历史里），用新方案替换组内工位的当前行
        old_lines = [
            line for line in confirmation.lines if line.station_id in target_stations
        ]
        old_snapshot = [
            {
                "package_id": line.package_id,
                "station_id": line.station_id,
                "units": line.units,
                "fill": line.fill,
                "grade": line.grade,
                "consent_id": line.consent_id,
            }
            for line in old_lines
        ]
        confirmation.lines = [
            line for line in confirmation.lines if line.station_id not in target_stations
        ] + list(plan.lines)
        for line in plan.lines:
            self.inventory.commit(request_id, line.package_id, line.units)
        confirmation.resends.append(
            {
                "approval_id": approval_id,
                "at": at,
                "replaced_receipts": sorted(approval.replace_picked),
                "old_lines": old_snapshot,
                "plan_id": plan.id,
            }
        )
        confirmation.plan = plan
        # 重发补齐后，缺件工位重新进入有效工位
        confirmation.active_stations |= target_stations
        if confirmation.active_stations:
            confirmation.closed = False
        return confirmation

    # ------------------------------------------------------------------
    # 视图
    # ------------------------------------------------------------------

    def warehouse_view(self) -> list[dict]:
        """仓班视图：逐包装件核对可发数量与分装批。"""
        self._ensure_inventory()
        view = []
        for stock in self.inventory.items():
            record = stock.record
            view.append(
                {
                    "package_id": record.id,
                    "fill": record.fill,
                    "grade": record.grade,
                    "units": record.units,
                    "divisible": record.divisible,
                    "valid_to": record.valid_to,
                    "projected": record.projected,
                    "damaged": record.damaged,
                    "shippable_units": stock.shippable_units,
                    "committed_units": sum(stock.committed.values()),
                    "picked_units": stock.picked,
                    "delivered_units": stock.delivered,
                    "returned_units": stock.returned,
                    "locked_by_requests": sorted(stock.committed),
                }
            )
        return view

    def customer_view(self, request_id: str) -> dict:
        """客户视图：按工位查看本轮承诺、运走、签收、缺件及所签同意。"""
        confirmation = self._confirmation(request_id)
        order = confirmation.order
        stations = []
        for sid in sorted(order.stations):
            station = order.stations[sid]
            current_lines = [
                line for line in confirmation.lines if line.station_id == sid
            ]
            promised = sum(line.units for line in current_lines)
            gross_picked = self._kind_units(confirmation, "picked_up", sid)
            delivered = self._kind_units(confirmation, "delivered", sid)
            returned = self._kind_units(confirmation, "returned", sid)
            in_transit = gross_picked - delivered - returned
            shortfall = sum(
                item.units
                for item in confirmation.shortfalls
                if item.station_id == sid
            )
            withdrawn = sum(
                item.units
                for item in confirmation.withdrawals
                if item.station_id == sid
            )
            history = [
                entry
                for entry in confirmation.resends
                if any(line["station_id"] == sid for line in entry["old_lines"])
            ]
            resend_blocked = self._resend_blocked(confirmation, sid)
            stations.append(
                {
                    "station_id": sid,
                    "grade": station.grade,
                    "use": station.use,
                    "requested_units": station.units,
                    "status": self._station_status(
                        confirmation, sid, promised, in_transit, delivered, shortfall
                    ),
                    "promised_units": promised,
                    "picked_up_units": in_transit,
                    "picked_up_gross_units": gross_picked,
                    "returned_units": returned,
                    "delivered_units": delivered,
                    "shortfall_units": shortfall,
                    "withdrawn_units": withdrawn,
                    "lines": [
                        {
                            "package_id": line.package_id,
                            "fill": line.fill,
                            "grade": line.grade,
                            "units": line.units,
                            "consent_id": line.consent_id,
                        }
                        for line in current_lines
                    ],
                    "signed_consents": sorted(
                        {
                            line.consent_id
                            for line in current_lines
                            if line.consent_id is not None
                        }
                    ),
                    "resend_blocked": resend_blocked,
                    "resend_history": history,
                }
            )
        return {
            "request": request_id,
            "customer": order.customer,
            "deadline": order.deadline.isoformat(),
            "signed_plan_id": confirmation.plan.id,
            "closed": confirmation.closed,
            "complete": all(
                item["status"] == "delivered" for item in stations
            ),
            "expected_complete_at": self._expected_complete_at(confirmation),
            "stations": stations,
            "receipts": [
                {
                    "receipt": event.receipt,
                    "carrier": event.carrier,
                    "kind": event.kind,
                    "package": event.package,
                    "station": event.station,
                    "units": event.units,
                    "at": event.at.isoformat(),
                }
                for event in confirmation.receipts
            ],
        }

    def _resend_blocked(self, confirmation: Confirmation, station_id: str) -> dict | None:
        """等待退回期间的整组重发状态：显示原有部分与未完成补齐，不显示完整送达。"""
        order = confirmation.order
        for approval in order.resend_approvals.values():
            if station_id not in approval.stations:
                continue
            picked = {
                event.receipt: event
                for event in confirmation.receipts
                if event.kind == "picked_up"
            }
            returned = {
                (event.package, event.station, event.units)
                for event in confirmation.receipts
                if event.kind == "returned"
            }
            pending = []
            for receipt_id in approval.replace_picked:
                event = picked.get(receipt_id)
                if event is None:
                    continue
                if (event.package, event.station, event.units) not in returned:
                    pending.append(receipt_id)
            already_resent = any(
                approval.id == entry["approval_id"] for entry in confirmation.resends
            )
            if pending and not already_resent:
                return {
                    "approval_id": approval.id,
                    "awaiting_return_receipts": sorted(pending),
                    "message": "原样退回记录未齐，整组重发暂不成立",
                }
        return None

    def _station_status(
        self, confirmation, sid, promised, picked, delivered, shortfall
    ) -> None | str:
        if sid not in confirmation.active_stations:
            if delivered >= confirmation.order.stations[sid].units:
                return "delivered"
            if any(item.station_id == sid for item in confirmation.withdrawals):
                return "withdrawn"
            return "closed"
        if shortfall:
            return "partial_shortfall" if (picked or delivered) else "shortfall"
        if delivered and delivered < confirmation.order.stations[sid].units:
            return "partial_delivery"
        if picked:
            return "in_transit"
        if promised:
            return "promised"
        return None

    def _expected_complete_at(self, confirmation: Confirmation) -> str | None:
        """预计完成时间：承诺包装件有效期与送齐时限的较早者；缺件未补则为空。"""
        if any(
            item.station_id in confirmation.active_stations
            for item in confirmation.shortfalls
        ):
            return None
        if not confirmation.active_stations:
            return max(
                (event.at for event in confirmation.receipts),
                default=None,
            ).isoformat() if confirmation.receipts else None
        limit = confirmation.order.deadline
        for line in confirmation.lines:
            if line.station_id not in confirmation.active_stations:
                continue
            record = self.inventory.get(line.package_id)
            until = record.valid_until(confirmation.order.deadline)
            limit = min(limit, until)
        return limit.isoformat()

    # ------------------------------------------------------------------
    # 数量辅助
    # ------------------------------------------------------------------

    def _kind_units(self, confirmation: Confirmation, kind: str, station_id: str) -> int:
        return sum(
            event.units
            for event in confirmation.receipts
            if event.kind == kind and event.station == station_id
        )

    def _moved_units(self, confirmation: Confirmation, package_id: str, station_id: str) -> int:
        return sum(
            event.units
            for event in confirmation.receipts
            if event.kind in ("picked_up", "delivered", "returned")
            and event.package == package_id
            and event.station == station_id
        )

    def _in_transit_units(
        self, confirmation: Confirmation, package_id: str, station_id: str
    ) -> int:
        picked = sum(
            event.units
            for event in confirmation.receipts
            if event.kind == "picked_up"
            and event.package == package_id
            and event.station == station_id
        )
        settled = sum(
            event.units
            for event in confirmation.receipts
            if event.kind in ("delivered", "returned")
            and event.package == package_id
            and event.station == station_id
        )
        return picked - settled

    def _committed_pending(
        self, confirmation: Confirmation, package_id: str, station_id: str
    ) -> int:
        line_total = sum(
            line.units
            for line in confirmation.lines
            if line.package_id == package_id and line.station_id == station_id
        )
        moved = self._moved_units(confirmation, package_id, station_id)
        short = self._shortfall_units(confirmation, package_id, station_id)
        return line_total - moved - short

    def _pending_units(self, confirmation: Confirmation, station_id: str) -> int:
        """尚未交接的剩余部分：在仓承诺与缺件；已交承运/已签收不在可撤范围。"""
        requested = confirmation.order.stations[station_id].units
        picked = self._kind_units(confirmation, "picked_up", station_id)
        delivered = self._kind_units(confirmation, "delivered", station_id)
        withdrawn = sum(
            item.units
            for item in confirmation.withdrawals
            if item.station_id == station_id
        )
        return max(requested - picked - delivered - withdrawn, 0)

    @staticmethod
    def _shortfall_units(
        confirmation: Confirmation, package_id: str, station_id: str
    ) -> int:
        return sum(
            item.units
            for item in confirmation.shortfalls
            if item.package_id == package_id and item.station_id == station_id
        )

    def _station_complete(self, confirmation: Confirmation, station_id: str) -> bool:
        delivered = self._kind_units(confirmation, "delivered", station_id)
        return delivered >= confirmation.order.stations[station_id].units

    # ------------------------------------------------------------------

    def _order(self, request_id: str) -> OrderRequest:
        try:
            return self.orders[request_id]
        except KeyError:
            raise RequestError(f"未知申请：{request_id}") from None

    def _confirmation(self, request_id: str) -> Confirmation:
        try:
            return self.confirmations[request_id]
        except KeyError:
            raise RequestError(f"申请 {request_id} 还没有整组确认") from None

    def _ensure_inventory(self) -> None:
        if self.inventory is None or self.planner is None:
            raise RequestError("包装件台账尚未登记")
