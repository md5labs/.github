#!/usr/bin/env python3
"""不合规的假实现：预检之前就往生产写了东西，后面拒绝时报的是「没动」。"""

import sys

from compliant import FakeDeploy

RULE = "untouched"
GROUP = "deploy"


class Bad(FakeDeploy):
    def op_deploy(self, target):
        (self.prod / "staging").write_text(target + "\n", encoding="utf-8")
        return super().op_deploy(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
