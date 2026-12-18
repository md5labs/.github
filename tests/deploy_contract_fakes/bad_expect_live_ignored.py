#!/usr/bin/env python3
"""不合规的假实现：plan 收下 --expect-live，却不拿它和线上版本比：批准后线上换了版本也照样说可以部署。"""

import sys

from compliant import FakeDeploy

RULE = "expect-live"


class Bad(FakeDeploy):
    def op_plan(self, target, expect_live=None):
        return super().op_plan(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
