#!/usr/bin/env python3
"""不合规的假实现：plan 说可以部署，却不带 default_branch 这项检查：没有证据说明它查过目标在不在默认分支上。"""

import sys

from compliant import FakeDeploy

RULE = "plan"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "plan" and result["ok"] is True:
            result["checks"] = [c for c in result["checks"] if c["name"] != "default_branch"]
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
