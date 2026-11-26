"""测试夹具：构造可重复使用的申请、包装件与服务。"""
from trial_supply.model import (
    OrderRequest,
    Station,
    SubstitutionConsent,
    ResendApproval,
    build_packages,
    parse_ts,
)
from trial_supply.service import TrialSupplyService

DEADLINE = "2026-12-03T17:00:00+08:00"


def make_order(
    request="SO-1",
    *,
    stations=None,
    same_fill=None,
    combine=None,
    consents=(),
    resend_approvals=(),
    customer="F19",
    deadline=DEADLINE,
):
    rows = stations or [
        {"id": "D1", "units": 18, "grade": "P1", "use": "gel"},
        {"id": "D2", "units": 12, "grade": "P1", "use": "gel"},
        {"id": "P8", "units": 5, "grade": "P1", "use": "viscosity"},
    ]
    station_map = {
        row["id"]: Station(row["id"], row["units"], row["grade"], row["use"])
        for row in rows
    }
    return OrderRequest(
        request=request,
        customer=customer,
        deadline=parse_ts(deadline),
        stations=station_map,
        same_fill_groups=[frozenset(group) for group in (same_fill or [["D1", "D2"]])],
        combine_allowed=[frozenset(group) for group in (combine or [["D1", "D2"]])],
        substitutions={
            row["id"]: SubstitutionConsent(
                row["id"],
                frozenset(row["stations"]),
                row["from"],
                row["to"],
                row["use"],
                parse_ts(row["accepted_at"]),
            )
            for row in consents
        },
        resend_approvals={
            row["id"]: ResendApproval(
                row["id"],
                frozenset(row["stations"]),
                parse_ts(row["accepted_at"]),
                frozenset(row["replace_picked"]),
            )
            for row in resend_approvals
        },
    )


def make_packages(rows):
    return build_packages(rows)


def standard_packages():
    """与样例同构的完好包装件（不含损坏记录）。"""
    return make_packages(
        [
            {"id": "S1", "fill": "PT71", "grade": "P1", "units": 18,
             "divisible": False, "valid_to": "2026-12-08"},
            {"id": "S2", "fill": "PT71", "grade": "P1", "units": 12,
             "divisible": False, "valid_to": "2026-12-08"},
            {"id": "S3", "fill": "PT72", "grade": "P1", "units": 8,
             "divisible": True, "valid_to": "2026-12-06"},
            {"id": "S4", "fill": "Y13", "grade": "P2", "units": 31,
             "divisible": True, "valid_to": "2026-12-14"},
            {"id": "S5", "fill": "Y14", "grade": "P2", "units": 18,
             "divisible": False, "valid_to": "2026-12-18", "projected": True},
        ]
    )


def make_service(order=None, packages=None):
    service = TrialSupplyService()
    order = order or make_order()
    service.register_request(order)
    service.register_packages(packages or standard_packages())
    return service, order


def consent_u7():
    return {
        "id": "U7", "stations": ["D1"], "from": "P1", "to": "P2",
        "use": "gel", "accepted_at": "2026-12-03T09:05:00+08:00",
    }


def consent_u8():
    return {
        "id": "U8", "stations": ["D1", "D2"], "from": "P1", "to": "P2",
        "use": "gel", "accepted_at": "2026-12-03T11:02:00+08:00",
    }
