#!/usr/bin/env python3
"""不合规的假实现：结果不明（退出 30、动过生产）时照样放锁。下一次部署就会在没有证据的现场上接着跑。"""

import sys

from compliant import FakeDeploy

RULE = "lock"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def leave_lock(self, result):
        return False


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
