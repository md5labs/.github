#!/usr/bin/env python3
"""不合规的假实现：plan 的输出多了一个契约里没有的字段。"""

import sys

from compliant import FakeDeploy

RULE = "fields"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "plan":
            result["deployable"] = result["ok"]
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
