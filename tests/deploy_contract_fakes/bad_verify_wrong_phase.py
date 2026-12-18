#!/usr/bin/env python3
"""不合规的假实现：verify 不通过或结果未知时，输出的 phase 不是参数里的验证阶段。"""

import sys

from compliant import FakeDeploy

RULE = "verify"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "verify" and [c["ok"] for c in result["checks"] if c["name"] == "live_sha"] in ([False], [None]):
            result = {**result, "phase": "postdeploy"}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
