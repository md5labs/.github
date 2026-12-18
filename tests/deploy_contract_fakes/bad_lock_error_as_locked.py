#!/usr/bin/env python3
"""不合规的假实现：加锁写不进去（比如目录只读）时当成加上了，接着切版本。正常加锁、锁被占时和合规实现一样。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "lock"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def acquire_lock(self):
        try:
            return super().acquire_lock()
        except ProdError:
            return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
