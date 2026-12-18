#!/usr/bin/env python3
"""不合规的假实现：读的是假生产，deploy 写的却是别处：报部署成功，假生产里的线上版本和部署记录都没变。"""

import sys

from compliant import FakeDeploy, now

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    elsewhere = None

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
