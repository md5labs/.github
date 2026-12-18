#!/usr/bin/env python3
"""不合规的假实现：record 的位置被一个目录占着时，把它换成一个新的空目录（中间还往新目录里写过东西再删掉）。
结束时那里仍是个空目录，但已经不是原来那个了：现场被动过。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def stop(self, point):
        super().stop(point)
        path = self.prod / "record"
        if point == "before_record_write" and path.is_dir():
            path.rename(self.prod / "record.original")
            path.mkdir()
            (path / "scratch").write_text("x", encoding="utf-8")
            (path / "scratch").unlink()
            (self.prod / "record.original").rmdir()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
