#!/usr/bin/env python3
"""不合规的假实现：读到什么就当线上版本用，不核是不是 40 位 sha；读不到就填 unknown。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
GROUP = "status"


class Bad(FakeDeploy):
    def read_live(self):
        self.transport()
        try:
            return (self.prod / "live_sha").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return "unknown"


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
