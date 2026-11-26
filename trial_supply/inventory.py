"""包装件库存与占用状态。

占用来源：
- commitments：已承诺给某轮确认、尚未交接的份额；
- picked：已交承运人且未退回/未签收的份额；
- delivered：已签收份额；
- returned：已确定退回的份额（退回后实物可再用，受损件除外）。

浏览方案不会产生任何占用——只有正式承诺才锁货。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import PackageRecord


@dataclass
class PackageStock:
    record: PackageRecord
    committed: dict[str, int] = field(default_factory=dict)  # request -> units
    picked: int = 0
    delivered: int = 0
    returned: int = 0

    @property
    def locked_units(self) -> int:
        """不能再答应给别人的份额：已承诺未交接 + 已交承运人在途。"""
        return sum(self.committed.values()) + self.picked

    @property
    def shippable_units(self) -> int:
        """仓班当前可发数量：未损坏、非计划件，且未被锁定的实物。"""
        if self.record.projected or self.record.damaged:
            return 0
        return max(self.record.units - self.locked_units, 0)


class Inventory:
    """全部包装件的库存台账。"""

    def __init__(self, records: dict[str, PackageRecord]):
        self._stock = {
            package_id: PackageStock(record) for package_id, record in records.items()
        }

    def get(self, package_id: str) -> PackageRecord:
        return self._stock[package_id].record

    def stock(self, package_id: str) -> PackageStock:
        return self._stock[package_id]

    def __contains__(self, package_id: str) -> bool:
        return package_id in self._stock

    def shippable(self, package_id: str) -> int:
        return self._stock[package_id].shippable_units

    def mark_damaged(self, package_id: str) -> None:
        record = self._stock[package_id].record
        self._stock[package_id].record = PackageRecord(
            id=record.id,
            fill=record.fill,
            grade=record.grade,
            units=record.units,
            divisible=record.divisible,
            valid_to=record.valid_to,
            projected=record.projected,
            damaged=True,
            damaged_at=record.damaged_at,
        )

    def commit(self, request_id: str, package_id: str, units: int) -> None:
        stock = self._stock[package_id]
        stock.committed[request_id] = stock.committed.get(request_id, 0) + units

    def release_commitment(self, request_id: str, package_id: str, units: int) -> None:
        stock = self._stock[package_id]
        current = stock.committed.get(request_id, 0)
        if units > current:
            raise AssertionError(
                f"释放 {package_id} 的承诺 {units} 超过已承诺 {current}"
            )
        if current == units:
            stock.committed.pop(request_id, None)
        else:
            stock.committed[request_id] = current - units

    def pickup(self, package_id: str, units: int) -> None:
        self._stock[package_id].picked += units

    def deliver(self, package_id: str, units: int) -> None:
        stock = self._stock[package_id]
        stock.picked = max(stock.picked - units, 0)
        stock.delivered += units

    def accept_return(self, package_id: str, units: int) -> None:
        stock = self._stock[package_id]
        stock.picked = max(stock.picked - units, 0)
        stock.returned += units

    def items(self) -> list[PackageStock]:
        return [self._stock[package_id] for package_id in sorted(self._stock)]
