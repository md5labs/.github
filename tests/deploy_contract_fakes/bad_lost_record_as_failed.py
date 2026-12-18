#!/usr/bin/env python3
"""不合规的假实现：写完 deployed 记录后才和生产断了联系（放锁失联），输出却把这条记录报成 failed。"""

import sys

from compliant import FakeDeploy

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "deploy" and self.fault == "lost_after_record" and result["record"]:
            result = {**result, "record": {**result["record"], "result": "failed"}}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
