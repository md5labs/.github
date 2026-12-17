#!/usr/bin/env python3
"""不合规的假实现：加锁不原子：预检时看到锁空着，加锁时就直接把锁文件写上，不管这时是不是已经被别人占了。"""

import sys

from compliant import FakeDeploy, now

RULE = "lock"


class Bad(FakeDeploy):
    def acquire_lock(self):
        self.transport()
        self.hold("hold_before_lock")
        (self.prod / "lock").write_text('{"holder": "overwriter", "since": "' + now() + '"}', encoding="utf-8")
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
