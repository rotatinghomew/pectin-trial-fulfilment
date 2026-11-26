"""试供服务的领域错误。

所有错误都带可读的中文说明；涉及交换凭证冲突的错误附带冲突字段，
并指明应由谁核实（按《试供交接格式》，为原凭证的承运方）。
"""


class TrialSupplyError(Exception):
    """试供服务错误基类。"""


class RequestError(TrialSupplyError):
    """下单或申请数据不合法。"""


class PlanError(TrialSupplyError):
    """方案不成立或不能承诺。"""


class CommitmentError(TrialSupplyError):
    """包装件状态不允许纳入承诺（锁定、已交承运、受损、计划件等）。"""


class ReceiptError(TrialSupplyError):
    """交接凭证不合法或与已登记凭证冲突。"""

    def __init__(self, message, *, receipt=None, conflicts=None, verify_by=None):
        super().__init__(message)
        self.receipt = receipt
        # 冲突字段：字段名 -> {"recorded": 原凭证值, "received": 本次提交值}
        self.conflicts = conflicts or {}
        # 核实方：原凭证所属承运方
        self.verify_by = verify_by


class ResendError(TrialSupplyError):
    """整组重发条件不满足。"""
