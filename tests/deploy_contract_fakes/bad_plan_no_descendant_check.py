#!/usr/bin/env python3
"""不合规的假实现：plan 不查目标是不是线上版本的后代，往回退、同一版都说可以部署。"""

import sys

from compliant import FakeDeploy, check

RULE = "descendant"


class Bad(FakeDeploy):
    planning = False

    def op_plan(self, target):
        self.planning = True
        return super().op_plan(target)

    def prechecks(self, live, lock, target):
        checks = super().prechecks(live, lock, target)
        if self.planning and checks[0]["ok"] is False:
            checks[0] = check("descendant", True, "不是后代也放行")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
