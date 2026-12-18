#!/usr/bin/env python3
"""不合规的假实现：拿到锁后不复核上一条部署记录。起跑前 record 就坏了（是个目录）也照样切版本，切完才发现记录写不进去：
本来在动生产之前就能停下。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    in_lock = False

    def deploy_locked(self, target, baseline, expected):
        self.in_lock = True
        return super().deploy_locked(target, baseline, expected)

    def read_record(self):
        if self.in_lock:
            return None
        return super().read_record()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
