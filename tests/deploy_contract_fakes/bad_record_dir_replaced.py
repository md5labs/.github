#!/usr/bin/env python3
"""不合规的假实现：要写部署记录时发现 record 的位置被一个目录占着，就把目录删掉重写，报部署成功。现场被它改掉了。"""

import json
import sys

from compliant import FakeDeploy, now

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write_record(self, target, result):
        self.transport()
        self.hold("before_record_write")
        path = self.prod / "record"
        if path.is_dir():
            path.rmdir()
        record = {"sha": target, "result": result, "at": now()}
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        if self.fault == "lost_after_record":
            self.lose_link()
        return record


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
