#!/usr/bin/env python3
"""不合规的假实现：切版本那次写被吞、回读也丢了之后，把假生产的 live_sha 截成空文件。断点都按约定停到了，
但命令结束时线上版本已经不是切换前的 L：切换没落地，生产就不该变。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def read_live(self):
        dropped = self.drop_next_read and self.fault == "switch_dropped"
        try:
            return super().read_live()
        finally:
            if dropped:
                (self.prod / "live_sha").write_bytes(b"")


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
