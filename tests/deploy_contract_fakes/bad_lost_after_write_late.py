#!/usr/bin/env python3
"""不合规的接线：lost_after_write 的断联推迟到写完记录之后（断点照样停，但停的时候记录已经写了）。
再叠上 bad_lost_record_misreported 的毛病：两种断联都有记录，「记录没写成却编一条」那条路就测不出来。
停在断点那一刻假生产里已经有这次的记录，要判「故障没触发」。"""

import sys

from bad_lost_record_misreported import Bad as RecordMisreported

RULE = "fault-hit"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(RecordMisreported):
    def write_live(self, target):
        fault = self.fault
        if fault == "lost_after_write":
            self.fault = ""
        try:
            super().write_live(target)
        finally:
            self.fault = fault

    def write_record(self, target, result):
        record = super().write_record(target, result)
        if self.fault == "lost_after_write":
            self.lose_link()
        return record


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
