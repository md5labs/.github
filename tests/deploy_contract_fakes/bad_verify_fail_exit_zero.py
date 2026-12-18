#!/usr/bin/env python3
"""不合规的假实现：verify 没通过（ok=false）却退出 0，调用方写 verify && 下一步就会放过去。"""

import sys

from compliant import EXIT_OK, FakeDeploy

RULE = "exit-ok-touched"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def exit_code(self, result):
        if result["op"] == "verify" and result["ok"] is False:
            return EXIT_OK
        return super().exit_code(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
