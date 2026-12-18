#!/usr/bin/env python3
"""不合规的接线：旧传输在 switch_dropped 时写直接报错，却先把后一个断点 readback_dropped 的标记建好，再停在
switch_dropped 上，放行后报错，根本没走到回读。当前断点还没放行，后面的断点就已经出现了，要判「故障没触发」。"""

import sys
import time

from compliant import FakeDeploy, ProdError

RULE = "fault-hit"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write_live(self, target):
        if self.fault == "switch_dropped":
            self.transport()
            (self.prod / "readback_dropped.waiting").touch()
            self.stop("switch_dropped")
            time.sleep(0.15)
            raise ProdError("假传输不认识这个写注入")
        super().write_live(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
