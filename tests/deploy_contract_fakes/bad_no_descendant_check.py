#!/usr/bin/env python3
"""不合规的假实现：不查目标是不是线上版本的后代，往回退、旁支上的提交都放行。"""

import sys

from compliant import FakeDeploy, check

RULE = "descendant"
GROUP = "plan"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target):
        checks = super().prechecks(live, lock, target)
        checks[0] = check("descendant", True, "没查")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
