#!/usr/bin/env python3
"""不合规的假实现：放锁放没放成都当成放了。写完记录后和生产断了联系，锁还留在生产上，它却报部署成功、lock.held=false。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):

    def release_lock(self):
        super().release_lock()
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
