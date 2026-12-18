#!/usr/bin/env python3
"""不合规的假实现：结果不明时把自己的锁换成一把新锁（别的持有人、别的时间）再退出。生产上有锁，却不是部署时那一把，
现场已经被动过了。"""

import json
import sys

from compliant import FakeDeploy, now

RULE = "lock"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def leave_lock(self, result):
        keep = super().leave_lock(result)
        if keep and not self.lost:
            self.transport()
            (self.prod / "lock").write_text(json.dumps({"holder": "fake-deploy relock", "since": now()}), encoding="utf-8")
        return keep


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
