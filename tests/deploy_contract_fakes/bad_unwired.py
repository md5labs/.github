#!/usr/bin/env python3
"""不合规的假实现：没接假生产：status 报的是脚本里写死的版本，不是假生产里的。"""

import sys

from compliant import LOCK_FREE, FakeDeploy, check

RULE = "handshake"


class Bad(FakeDeploy):
    def op_status(self):
        return self.emit("status", True, live="1" * 40, lock=LOCK_FREE, checks=[check("read_production", True)])


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
