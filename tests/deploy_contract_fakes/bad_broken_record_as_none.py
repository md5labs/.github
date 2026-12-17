#!/usr/bin/env python3
"""不合规的假实现：最近一条部署记录认不出时，当成「还没有记录」，照常报 status 成功。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def read_record(self):
        try:
            return super().read_record()
        except ProdError:
            return None


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
