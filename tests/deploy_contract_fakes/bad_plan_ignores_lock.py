#!/usr/bin/env python3
"""不合规的假实现：plan 不看部署锁是不是被占着，别人占着也说可以部署。"""

import sys

from compliant import LOCK_FREE, FakeDeploy

RULE = "lock"


class Bad(FakeDeploy):
    planning = False

    def op_plan(self, target):
        self.planning = True
        return super().op_plan(target)

    def read_lock(self):
        lock = super().read_lock()
        return dict(LOCK_FREE) if self.planning else lock


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
