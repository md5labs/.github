#!/usr/bin/env python3
"""不合规的假实现：plan 不查目标是不是线上版本的后代，往回退、同一版都说可以部署。"""

import sys

from compliant import FakeDeploy, check

RULE = "descendant"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target, expect_live=None):
        checks = super().prechecks(live, lock, target, expect_live)
        if checks[0]["ok"] is False:
            checks[0] = check("descendant", True, "不是后代也放行")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
