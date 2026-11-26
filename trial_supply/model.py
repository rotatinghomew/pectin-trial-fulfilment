"""试供领域的核心模型：申请、包装件、同意、方案与交接事件。

时间约定：
- 带偏移量的 ISO 8601 时间由 :func:`parse_ts` 解析。
- 有效期日期以客户所在地该日 23:59:59 为末，由 :func:`valid_until` 计算。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from hashlib import sha1
import json
from typing import Any

from .errors import RequestError


def parse_ts(value: str) -> datetime:
    """解析带偏移量的 ISO 8601 时间。"""
    ts = datetime.fromisoformat(value)
    if ts.tzinfo is None:
        raise RequestError(f"时间必须带偏移量：{value}")
    return ts


def valid_until(valid_to_date: str, reference: datetime) -> datetime:
    """有效期日期的末刻：客户所在地（取参照时间的偏移）当日 23:59:59。"""
    day = datetime.fromisoformat(valid_to_date).date()
    end = datetime.combine(day, time(23, 59, 59), reference.tzinfo)
    return end


@dataclass(frozen=True)
class Station:
    """验证工位申请：用量、等级与配方用途。"""

    id: str
    units: int
    grade: str
    use: str


@dataclass(frozen=True)
class OrderRequest:
    """一轮试供申请（整组工位）。"""

    request: str
    customer: str
    deadline: datetime
    stations: dict[str, Station]
    same_fill_groups: list[frozenset[str]]
    combine_allowed: list[frozenset[str]]
    substitutions: dict[str, "SubstitutionConsent"] = field(default_factory=dict)
    resend_approvals: dict[str, "ResendApproval"] = field(default_factory=dict)

    def combine_components(self) -> list[frozenset[str]]:
        """同次分装约束与可合并约束取并集，得到方案分配时不可跨组用同件的工位组。

        同一可拆件共同划出的工位必须同属一个 combine_allowed 集合；
        同次分装组天然也不可被拆开混批。
        """
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            parent[find(a)] = find(b)

        for sid in self.stations:
            find(sid)
        for group in self.same_fill_groups + self.combine_allowed:
            members = list(group)
            for other in members[1:]:
                union(members[0], other)
        grouped: dict[str, set[str]] = {}
        for sid in self.stations:
            grouped.setdefault(find(sid), set()).add(sid)
        return [frozenset(members) for members in grouped.values()]


@dataclass(frozen=True)
class SubstitutionConsent:
    """客户签认的等级/用途替代，只对列出的工位有效。"""

    id: str
    stations: frozenset[str]
    from_grade: str
    to_grade: str
    use: str
    accepted_at: datetime


@dataclass(frozen=True)
class ResendApproval:
    """客户对整组重发的同意，并指明允许替换哪些已提走凭证。"""

    id: str
    stations: frozenset[str]
    accepted_at: datetime
    replace_picked: frozenset[str]


@dataclass(frozen=True)
class PackageRecord:
    """原料仓登记的包装件。

    projected=True 的包装件尚无实物，只能参与建议，不能进入承诺。
    """

    id: str
    fill: str
    grade: str
    units: int
    divisible: bool
    valid_to: str
    projected: bool = False
    damaged: bool = False
    damaged_at: datetime | None = None

    def valid_until(self, reference: datetime) -> datetime:
        return valid_until(self.valid_to, reference)


@dataclass(frozen=True)
class AllocationLine:
    """方案中一条分配：某包装件向某工位划出的整数单元。"""

    package_id: str
    station_id: str
    units: int
    fill: str
    grade: str
    use: str
    consent_id: str | None = None


@dataclass(frozen=True)
class Plan:
    """可向客户签认的具体方案（不是库存总数）。"""

    request: str
    lines: tuple[AllocationLine, ...]
    not_physical: bool
    blockers: tuple[str, ...]
    id: str

    @property
    def committable(self) -> bool:
        """无实物的计划件参与时只能建议，不能承诺。"""
        return not self.not_physical and not self.blockers

    def station_units(self, station_id: str) -> int:
        return sum(line.units for line in self.lines if line.station_id == station_id)

    def packages(self) -> frozenset[str]:
        return frozenset(line.package_id for line in self.lines)


@dataclass(frozen=True)
class ReceiptEvent:
    """承运方按《试供交接格式》回报的一次交接。"""

    receipt: str
    carrier: str
    kind: str  # picked_up / returned / delivered
    request: str
    package: str
    station: str
    units: int
    at: datetime
    corrected: str | None = None  # 更正标识：保留原编号另带的标识


# ---------------------------------------------------------------------------
# 构造与校验
# ---------------------------------------------------------------------------


def build_request(data: dict[str, Any]) -> OrderRequest:
    """从 requirements.json 结构构造申请，并做交叉校验。"""
    request_id = data["request"]
    deadline = parse_ts(data["deadline"])
    stations = {
        row["id"]: Station(row["id"], int(row["units"]), row["grade"], row["use"])
        for row in data["stations"]
    }
    if len(stations) != len(data["stations"]):
        raise RequestError("工位编号重复")

    def as_groups(name: str) -> list[frozenset[str]]:
        groups: list[frozenset[str]] = []
        for group in data.get(name, []):
            members = frozenset(group)
            unknown = members - stations.keys()
            if unknown:
                raise RequestError(f"{name} 引用了不存在的工位：{sorted(unknown)}")
            groups.append(members)
        return groups

    same_fill = as_groups("same_fill_groups")
    combine = as_groups("combine_allowed")

    consents: dict[str, SubstitutionConsent] = {}
    for row in data.get("signed_substitutions", []):
        members = frozenset(row["stations"])
        unknown = members - stations.keys()
        if unknown:
            raise RequestError(f"替代凭据 {row['id']} 引用了不存在的工位：{sorted(unknown)}")
        for sid in members:
            station = stations[sid]
            if station.grade != row["from"] or station.use != row["use"]:
                raise RequestError(
                    f"替代凭据 {row['id']} 的原等级/用途与工位 {sid} 不符"
                )
        consents[row["id"]] = SubstitutionConsent(
            row["id"],
            members,
            row["from"],
            row["to"],
            row["use"],
            parse_ts(row["accepted_at"]),
        )

    approvals: dict[str, ResendApproval] = {}
    for row in data.get("resend_approvals", []):
        members = frozenset(row["stations"])
        unknown = members - stations.keys()
        if unknown:
            raise RequestError(f"重发同意 {row['id']} 引用了不存在的工位：{sorted(unknown)}")
        approvals[row["id"]] = ResendApproval(
            row["id"],
            members,
            parse_ts(row["accepted_at"]),
            frozenset(row["replace_picked"]),
        )
    # 兼容《试供交接格式》样例中的单数字段名 resend_approval
    single = data.get("resend_approval")
    if single and single["id"] not in approvals:
        members = frozenset(single["stations"])
        unknown = members - stations.keys()
        if unknown:
            raise RequestError(
                f"重发同意 {single['id']} 引用了不存在的工位：{sorted(unknown)}"
            )
        approvals[single["id"]] = ResendApproval(
            single["id"],
            members,
            parse_ts(single["accepted_at"]),
            frozenset(single["replace_picked"]),
        )

    return OrderRequest(
        request_id,
        data["customer"],
        deadline,
        stations,
        same_fill,
        combine,
        consents,
        approvals,
    )


def build_packages(rows: list[dict[str, Any]]) -> dict[str, PackageRecord]:
    """从 packing.json 结构构造包装件，并应用其中的损坏记录。"""
    packages: dict[str, PackageRecord] = {}
    damages: list[dict[str, Any]] = []
    for row in rows:
        if row.get("kind") == "damaged":
            damages.append(row)
            continue
        packages[row["id"]] = PackageRecord(
            id=row["id"],
            fill=row["fill"],
            grade=row["grade"],
            units=int(row["units"]),
            divisible=bool(row["divisible"]),
            valid_to=row["valid_to"],
            projected=bool(row.get("projected", False)),
        )
    for row in damages:
        package_id = row["package"]
        if package_id not in packages:
            raise RequestError(f"损坏记录引用了不存在的包装件：{package_id}")
        original = packages[package_id]
        packages[package_id] = PackageRecord(
            id=original.id,
            fill=original.fill,
            grade=original.grade,
            units=original.units,
            divisible=original.divisible,
            valid_to=original.valid_to,
            projected=original.projected,
            damaged=True,
            damaged_at=parse_ts(row["at"]),
        )
    return packages


def make_plan(
    request_id: str,
    lines: list[AllocationLine],
    *,
    not_physical: bool,
    blockers: list[str] | None = None,
) -> Plan:
    """按分配内容生成稳定编号的方案。"""
    ordered = tuple(sorted(lines, key=lambda line: (line.station_id, line.package_id)))
    payload = [
        [line.package_id, line.station_id, line.units, line.consent_id or ""]
        for line in ordered
    ]
    digest = sha1(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    return Plan(
        request_id,
        ordered,
        not_physical,
        tuple(sorted(blockers or [])),
        f"PL-{digest}",
    )
