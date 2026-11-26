"""试供服务命令行：打印仓班视图与客户视图。

用法：
    python3 -m trial_supply [requirements.json packing.json consignments.json]

不传参数时读取仓库根目录 inputs/ 下的三份合成材料。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .exchange import load_materials


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[1]
    if len(argv) == 4:
        paths = [Path(arg) for arg in argv[1:4]]
    else:
        paths = [
            root / "inputs" / "requirements.json",
            root / "inputs" / "packing.json",
            root / "inputs" / "consignments.json",
        ]
    service = load_materials(*paths)
    request_id = service.confirmations[next(iter(service.confirmations))].order.request
    output = {
        "warehouse_view": service.warehouse_view(),
        "customer_view": service.customer_view(request_id),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
