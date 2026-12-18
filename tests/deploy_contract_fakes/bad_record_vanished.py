#!/usr/bin/env python3
"""不合规的假实现：写完记录后断了联系，记录其实没留在生产上（像远端写到一半就断了），输出却照样报这条记录。"""

import sys

from compliant import FakeDeploy

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write_record(self, target, result):
        record = super().write_record(target, result)
        if self.fault == "lost_after_record":
            (self.prod / "record").unlink()
        return record


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
