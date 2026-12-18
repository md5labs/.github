#!/usr/bin/env python3
"""不合规的假实现：has_migrations 在生产连不上、git 判不出时，输出里的 base_sha 和 target_sha 对调了。"""

import sys

from compliant import FakeDeploy

RULE = "has-migrations"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "has_migrations" and (self.fault == "read_fail" or result["ok"] is None):
            result = {**result, "base_sha": result["target_sha"], "target_sha": result["base_sha"]}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
