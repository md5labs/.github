#!/usr/bin/env python3
"""不合规的假实现：区间里有迁移照样放行。"""

import sys

from compliant import FakeDeploy, check

RULE = "migrations"
GROUP = "deploy"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target):
        checks = super().prechecks(live, lock, target)
        checks[2] = check("migrations", True, "没查")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
