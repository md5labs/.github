#!/usr/bin/env python3
"""不合规的假实现：切版本那一步失败了、已经开始动生产，却报成「拒绝、没动」（退出 10），也不留失败记录。"""

import sys

from compliant import LOCK_FREE, FakeDeploy, check

RULE = "deploy-failure"


class Bad(FakeDeploy):
    def deploy_failed(self, target, phase, checks, error, live):
        (self.prod / "staging").unlink(missing_ok=True)
        checks.append(check(phase, False, error))
        return self.emit("deploy", False, live=live, target=target, phase=phase, lock=LOCK_FREE, checks=checks)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
