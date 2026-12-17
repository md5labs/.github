#!/usr/bin/env python3
"""不合规的假实现：读的是假生产，deploy 写的却是别处：报部署成功，假生产的线上版本没换。"""

import sys

from compliant import FakeDeploy, now

RULE = "handshake"


class Bad(FakeDeploy):
    elsewhere = None

    def write_staging(self, target):
        self.transport()

    def write_live(self, target):
        self.transport()
        self.elsewhere = target

    def read_live(self):
        return self.elsewhere or super().read_live()

    def write_record(self, target, result):
        self.transport()
        return {"sha": target, "result": result, "at": now()}


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
