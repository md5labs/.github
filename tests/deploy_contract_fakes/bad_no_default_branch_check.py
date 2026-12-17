#!/usr/bin/env python3
"""不合规的假实现：不查目标在不在默认分支上，没合并的分支也放行。"""

import sys

from compliant import FakeDeploy, check

RULE = "default-branch"
GROUP = "plan"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target):
        checks = super().prechecks(live, lock, target)
        checks[1] = check("default_branch", True, "没查")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
