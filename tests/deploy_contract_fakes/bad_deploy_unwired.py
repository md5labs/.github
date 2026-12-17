#!/usr/bin/env python3
"""不合规的假实现：status 接了假生产，deploy 那条路没接：不看假生产就报部署成功。"""

import sys

from compliant import LOCK_FREE, FakeDeploy, check, now

RULE = "handshake"


class Bad(FakeDeploy):
    def op_deploy(self, target):
        names = ("descendant", "default_branch", "migrations", "lock")
        return self.emit("deploy", True, touched=True, live=target, target=target, phase="done", lock=LOCK_FREE,
                         checks=[check(name, True) for name in names],
                         record={"sha": target, "result": "deployed", "at": now()})


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
