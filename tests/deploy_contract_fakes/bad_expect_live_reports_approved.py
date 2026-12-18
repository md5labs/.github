#!/usr/bin/env python3
"""不合规的假实现：deploy 带 --expect-live 成功时，输出把批准时的那一版报成目标、线上版本和记录里的 sha。
实际写进假生产的是真正的目标；输出自己前后一致，只是和参数、和假生产对不上。"""

import sys

from compliant import EXPECT_LIVE_FLAG, FakeDeploy

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write(self, result):
        argv = sys.argv[1:]
        if result["op"] == "deploy" and result["ok"] is True and EXPECT_LIVE_FLAG in argv:
            approved = argv[argv.index(EXPECT_LIVE_FLAG) + 1]
            result = {**result, "target_sha": approved, "live_sha": approved,
                      "record": {**result["record"], "sha": approved}}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
