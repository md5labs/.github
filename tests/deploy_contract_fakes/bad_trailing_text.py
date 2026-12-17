#!/usr/bin/env python3
"""不合规的假实现：verify 的 JSON 后面又打了一行人话，最后一行不是 JSON。"""

import sys

from compliant import FakeDeploy

RULE = "last-line-json"


class Bad(FakeDeploy):
    def write(self, result):
        super().write(result)
        if result["op"] == "verify":
            print("done.")


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
