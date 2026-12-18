#!/usr/bin/env python3
"""不合规的假实现：plan 没读到线上版本，却照样说「是后代」「没有迁移」：整体报了未知，检查项里是没有根据的通过。"""

import sys

from compliant import FakeDeploy, check

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target, expect_live=None):
        checks = super().prechecks(live, lock, target, expect_live)
        if live is None:
            checks[0] = check("descendant", True, "没读到线上版本，当成是后代")
            checks[2] = check("migrations", True, "没读到线上版本，当成没有迁移")
        return checks


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
