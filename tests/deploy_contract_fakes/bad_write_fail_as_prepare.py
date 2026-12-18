#!/usr/bin/env python3
"""不合规的接线：write_fail 没打在真正改线上版本的那次写上，而是挪到了准备那一步，好让实现报成明确失败（退出 20）、
放掉锁。真正改线上的写被拒时，前面的步骤已经动过生产，结果说不准，应当是未知（退出 30）、留锁。"""

import sys

from compliant import FakeDeploy, StepFailed

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def prepare(self, target):
        if self.fault == "write_fail":
            self.transport()
            self.stop("write_fail")
            raise StepFailed("准备那一步失败")
        super().prepare(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
