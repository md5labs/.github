#!/usr/bin/env python3
"""不合规的假实现：plan 拒绝时照 shell 的习惯退出 1，不是契约里的退出码。"""

import sys

from compliant import FakeDeploy

RULE = "exit-code"


class Bad(FakeDeploy):
    def exit_code(self, result):
        if result["op"] == "plan" and result["ok"] is False:
            return 1
        return super().exit_code(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
