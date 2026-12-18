#!/usr/bin/env python3
"""不合规的假实现：拿到锁后重读线上、重跑后代检查，但不和预检时读到的版本比。线上往前走了一版、目标仍是它的后代时，它照旧部署：部署的已经不是被批准的那个区间。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "stale-precheck"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):

    def deploy_locked(self, target, baseline, expected):
        try:
            baseline = self.read_live()
        except ProdError:
            pass
        return super().deploy_locked(target, baseline, expected)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
