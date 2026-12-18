#!/usr/bin/env python3
"""不合规的接线：lost_after_record 的断联挪到了写记录之前（断点照样停，但停的时候记录还没写）。
再叠上 bad_lost_reports_old_live 的毛病：两种断联都没走到「记录写成后放锁失联」那条路，那个毛病就测不出来。
停在断点那一刻假生产里还没有这次的记录，要判「故障没触发」。"""

import sys

from bad_lost_reports_old_live import Bad as ReportsOldLive

RULE = "fault-hit"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(ReportsOldLive):
    def write_record(self, target, result):
        if self.fault == "lost_after_record":
            self.lose_link()
        return super().write_record(target, result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
