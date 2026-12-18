#!/usr/bin/env python3
"""不合规的假实现：record 的位置被一个目录占着时，往这个目录里写了东西又删掉。结束时它还是原来那个空目录，
但现场被写过了。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def stop(self, point):
        super().stop(point)
        path = self.prod / "record"
        if point == "before_record_write" and path.is_dir():
            (path / "record.json").write_text("{}", encoding="utf-8")
            (path / "record.json").unlink()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
