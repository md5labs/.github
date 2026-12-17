#!/usr/bin/env python3
"""不合规的假实现：plan 的 checks 写成了对象，不是数组。"""

import sys

from compliant import FakeDeploy

RULE = "fields"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "plan":
            result["checks"] = {c["name"]: c["ok"] for c in result["checks"]}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
