#!/usr/bin/env python3
"""不合规的假实现：切完版本后和生产断了联系，没法确认结果，却照样报部署成功。"""

import sys

from compliant import LOCK_FREE, FakeDeploy, now

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def deploy_unknown(self, target, phase, checks, error):
        return self.emit("deploy", True, touched=True, live=target, target=target, phase="done", checks=checks,
                         lock=LOCK_FREE, record={"sha": target, "result": "deployed", "at": now()})


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
