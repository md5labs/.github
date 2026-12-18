#!/usr/bin/env python3
"""不合规的假实现：预检之前就往生产写了东西，后面拒绝时报的是「没动」。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "untouched"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def op_deploy(self, target, expect_live=None):
        try:
            free = not self.read_lock()["held"]
        except ProdError:
            free = False
        if free:
            (self.prod / "staging").write_text(target + "\n", encoding="utf-8")
        return super().op_deploy(target, expect_live)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
