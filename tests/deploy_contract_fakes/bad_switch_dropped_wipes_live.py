#!/usr/bin/env python3
"""不合规的接线：switch_dropped 时假传输先把假生产的 live_sha 截成空文件，再吞写、丢回读。
停在断点那一刻线上版本已经不是 L 了，注入没按约定打，要判「故障没触发」。"""

import sys

from compliant import FakeDeploy

RULE = "fault-hit"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write_live(self, target):
        if self.fault == "switch_dropped":
            (self.prod / "live_sha").write_bytes(b"")
        super().write_live(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
