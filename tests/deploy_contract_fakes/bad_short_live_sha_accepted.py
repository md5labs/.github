#!/usr/bin/env python3
"""不合规的假实现：线上版本读回来是短 sha 时，自己用 git 补全了接着用，不报未知。"""

import re
import sys

from compliant import FakeDeploy, ProdError

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def read_live(self):
        try:
            return super().read_live()
        except ProdError:
            try:
                text = (self.prod / "live_sha").read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                text = ""
            if not re.fullmatch(r"[0-9a-f]{7,39}", text):
                raise
            return self.git("rev-parse", text).stdout.strip()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
