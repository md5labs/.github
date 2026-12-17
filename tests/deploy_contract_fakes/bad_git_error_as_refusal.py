#!/usr/bin/env python3
"""不合规的假实现：git 判不出后代关系（sha 仓里没有）时，当成「不是后代」写进检查项，而不是写 null。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def is_ancestor(self, older, newer):
        return bool(super().is_ancestor(older, newer))


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
