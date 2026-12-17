#!/usr/bin/env python3
"""不合规的假实现：部署中途失败、已经动过生产，却报成「拒绝、没动」（退出 10），也不留失败记录。"""

import sys

from compliant import FakeDeploy, check

RULE = "deploy-failure"
GROUP = "deploy"


class Bad(FakeDeploy):
    def deploy_failed(self, target, phase, checks, error):
        checks.append(check(phase, False, error))
        return self.emit("deploy", False, touched=False, target=target, phase=phase, checks=checks)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
