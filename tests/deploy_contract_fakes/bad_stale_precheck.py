#!/usr/bin/env python3
"""不合规的假实现：加锁前查过就算数，拿到锁后不重读线上。预检和加锁之间线上被别的部署换掉，它照旧部署，把线上退回旧版本。"""

import sys

from compliant import FakeDeploy, check

RULE = "stale-precheck"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):

    def deploy_locked(self, target, baseline, expected):
        names = ("descendant", "default_branch", "migrations", "lock", "live_unchanged")
        return self.switch(target, [check(name, True, "加锁前查过") for name in names] + expected)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
