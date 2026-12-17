#!/usr/bin/env python3
"""不合规的假实现：预检会看锁，自己部署时却不真的加锁：部署进行中别人照样能进来。"""

import sys

from compliant import FakeDeploy

RULE = "lock"


class Bad(FakeDeploy):
    def acquire_lock(self):
        self.transport()
        self.hold("hold_before_lock")
        self.hold("hold_after_lock")
        return True

    def release_lock(self):
        pass


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
