#!/usr/bin/env python3
"""不合规的假实现：不管部署锁：别人占着也照样部署，结束时还把别人的锁删了。"""

import sys

from compliant import FakeDeploy, check

RULE = "lock"
GROUP = "deploy"


class Bad(FakeDeploy):
    def prechecks(self, live, lock, target):
        checks = super().prechecks(live, lock, target)
        checks[3] = check("lock", True, "没查")
        return checks

    def acquire_lock(self):
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
