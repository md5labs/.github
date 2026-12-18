#!/usr/bin/env python3
"""不合规的假实现：deploy 收下 --expect-live 却不比：批准后线上换了版本，照样部署。"""

import sys

from compliant import FakeDeploy

RULE = "expect-live"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def op_deploy(self, target, expect_live=None):
        return super().op_deploy(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
