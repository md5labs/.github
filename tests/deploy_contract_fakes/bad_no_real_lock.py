#!/usr/bin/env python3
"""不合规的假实现：预检会看锁，自己部署时却不真的加锁：部署进行中别人照样能进来。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "lock"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑
# 这几个场景里和合规实现不一样，但不违反契约：假生产目录只读时它不加锁、直接去切版本，切的时候才写不进去，
# 报的是切版本这一步未知、touched 为 true（动生产从切版本算起，哪怕第一步就报错），合契约
DIFFERS_WITHIN_CONTRACT = ("deploy：假生产目录只读，锁加不上",)


class Bad(FakeDeploy):

    def acquire_lock(self):
        self.transport()
        self.hold("hold_before_lock")
        return True

    def release_lock(self):
        try:
            self.transport()
        except ProdError:
            return False
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
