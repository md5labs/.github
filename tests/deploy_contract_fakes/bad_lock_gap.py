#!/usr/bin/env python3
"""不合规的假实现：切完版本就放锁，写记录前再重新加锁。中间这段时间锁不在，别的部署可以进来。"""

import sys

from compliant import FakeDeploy

RULE = "lock"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    released = False

    def write_live(self, target):
        super().write_live(target)
        self.released = self.release_lock()

    def write_record(self, target, result):
        if self.released:
            self.released = False
            self.acquire_lock()
        return super().write_record(target, result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
