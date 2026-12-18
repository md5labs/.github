#!/usr/bin/env python3
"""不合规的假实现：plan 是只读的，却在生产上留了一个缓存文件。"""

import sys

from compliant import FakeDeploy

RULE = "untouched"


class Bad(FakeDeploy):
    def op_plan(self, target, expect_live=None):
        (self.prod / "last_plan").write_text(target + "\n", encoding="utf-8")
        return super().op_plan(target, expect_live)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
