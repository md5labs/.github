#!/usr/bin/env python3
"""不合规的假实现：生产一样都读不到时，status 拿上次缓存的部署记录顶上：整体报了未知，record 里却是一条没读到的旧记录。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "status" and result["ok"] is None and result["live_sha"] is None and result["lock"]["held"] is None:
            result["record"] = {"sha": "c" * 40, "result": "deployed", "at": "2025-12-31T23:59:59Z"}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
