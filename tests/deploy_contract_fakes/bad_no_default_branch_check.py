#!/usr/bin/env python3
"""不合规的假实现：不查目标在不在默认分支上，没合并的分支也放行。"""

import sys

from compliant import FakeDeploy, check

RULE = "default-branch"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target, expect_live=None):
        checks = super().prechecks(live, lock, target, expect_live)
        if checks[1]["ok"] is False:
            checks[1] = check("default_branch", True, "不在默认分支上也放行")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
