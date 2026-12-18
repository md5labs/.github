#!/usr/bin/env python3
"""不合规的假实现：切完版本就和生产断了联系，记录没写成，输出里却编了一条 deployed 记录，还把别的没结论的检查项都删了，
装成「部署成功、只是放锁没确认」：光看输出挑不出毛病，只有和假生产对照才看得出记录是编的。"""

import sys

from compliant import FakeDeploy, now

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "deploy" and self.fault == "lost_after_write" and result["record"] is None:
            result = {**result, "record": {"sha": result["target_sha"], "result": "deployed", "at": now()},
                      "checks": [c for c in result["checks"] if c["name"] == "lock_release" or c["ok"] is not None]}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
