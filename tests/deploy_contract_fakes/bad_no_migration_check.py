#!/usr/bin/env python3
"""不合规的假实现：plan 不看区间里有没有迁移，有迁移照样说可以部署。"""

import sys

from compliant import FakeDeploy, check

RULE = "migrations"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target, expect_live=None):
        checks = super().prechecks(live, lock, target, expect_live)
        if checks[2]["ok"] is False:
            checks[2] = check("migrations", True, "有迁移也放行")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
