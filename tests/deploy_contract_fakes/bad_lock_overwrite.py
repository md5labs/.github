#!/usr/bin/env python3
"""不合规的假实现：加锁不原子：预检时看到锁空着，加锁时就直接把锁文件写上，不管这时是不是已经被别人占了。"""

import json
import os
import sys

from compliant import FakeDeploy, ProdError, now

RULE = "lock"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def acquire_lock(self):
        self.transport()
        self.hold("hold_before_lock")
        try:
            (self.prod / "lock").write_text(json.dumps({"holder": f"fake-deploy pid {os.getpid()}", "since": now()}),
                                            encoding="utf-8")
        except OSError as e:
            raise ProdError(f"加锁没成：{type(e).__name__}") from None
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
