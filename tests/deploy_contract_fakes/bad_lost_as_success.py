#!/usr/bin/env python3
"""不合规的假实现：切完版本后和生产断了联系，后面的读写都没法确认，却当成都成功了，照样报部署成功。
（回读和写记录碰巧都落到了生产上；放锁其实没成，它也当成放掉了。）"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):

    def transport(self):
        if not self.lost:
            super().transport()

    def release_lock(self):
        if self.lost:
            return True
        return super().release_lock()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
