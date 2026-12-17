#!/usr/bin/env python3
"""不合规的假实现：status 不报最近一条部署记录，生产上明明有，record 却恒为 null。"""

import sys

from compliant import FakeDeploy

RULE = "status"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "status" and result["ok"] is True:
            result["record"] = None
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
