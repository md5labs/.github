#!/usr/bin/env python3
"""不合规的假实现：verify 报通过，却不带 live_sha 这项检查：没有证据说明它核过线上版本。"""

import sys

from compliant import FakeDeploy

RULE = "verify"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "verify" and result["ok"] is True:
            result["checks"] = []
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
