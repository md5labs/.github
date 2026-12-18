#!/usr/bin/env python3
"""不合规的接线：lost_after_write 照约定停在断点上，放行后却没真的断联，记录照样写成了，直到写完记录才断。
再叠上 bad_lost_record_misreported 的毛病：两种断联都写成了记录，「记录没写成却编一条」那条路就测不出来。
断联注入放行以后假生产不该再有任何写入，要判「故障没触发」。"""

import sys

from bad_lost_record_misreported import Bad as RecordMisreported

RULE = "fault-hit"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(RecordMisreported):
    pending_loss = False

    def lose_link(self):
        if self.fault != "lost_after_write":
            return super().lose_link()
        self.stop(self.fault)
        self.pending_loss = True

    def write_record(self, target, result):
        record = super().write_record(target, result)
        if self.pending_loss:
            self.lost = True
        return record


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
