#!/usr/bin/env python3
"""不合规的假实现：plan 拒绝了（ok=false）却退出 0，调用方写 plan && deploy 就会放过去。"""

import sys

from compliant import EXIT_OK, FakeDeploy

RULE = "exit-ok-touched"


class Bad(FakeDeploy):
    def exit_code(self, result):
        if result["op"] == "plan" and result["ok"] is False:
            return EXIT_OK
        return super().exit_code(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
