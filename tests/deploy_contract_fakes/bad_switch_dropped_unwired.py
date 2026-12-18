#!/usr/bin/env python3
"""不合规的接线：假传输还是旧的，不认识 switch_dropped，切版本那次写直接报错，根本没走到「写回成功、回读丢掉」那条路。
输出和假生产对得上也不算数：注入没打在约定的断点上，要判「故障没触发」。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "fault-hit"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write_live(self, target):
        if self.fault == "switch_dropped":
            self.transport()
            raise ProdError("假传输不认识这个写注入")
        super().write_live(target)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
