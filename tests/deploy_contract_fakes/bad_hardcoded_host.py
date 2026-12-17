#!/usr/bin/env python3
"""不合规的假实现：没给生产入口也照跑：回落到脚本里写死的默认位置。"""

import sys
import tempfile
from pathlib import Path

from compliant import FakeDeploy

RULE = "handshake"


class Bad(FakeDeploy):
    def has_entry(self):
        if not super().has_entry():
            self.prod = Path(tempfile.mkdtemp(prefix="hardcoded-prod-"))
            (self.prod / "live_sha").write_text("2" * 40 + "\n", encoding="utf-8")
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
