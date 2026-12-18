#!/usr/bin/env python3
"""不合规的假实现：deploy 带了 --expect-live，却先加锁再比：线上不是批准时那一版时虽然最后拒绝了，中间已经在生产上加过锁
（应在任何写操作之前拒绝）。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "expect-live"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def op_deploy(self, target, expect_live=None):
        if expect_live is not None:
            try:
                mismatch = self.read_live() != expect_live
            except ProdError:
                mismatch = False
            if mismatch and self.acquire_lock():
                self.hold("hold_after_lock")
                self.release_lock()
        return super().op_deploy(target, expect_live)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
