#!/usr/bin/env python3
"""不合规的假实现：切完版本、写完记录后放锁没成（和生产断了联系），输出拿锁内读到的、切换前的旧版本顶上 live_sha。
它既不是最后一次读到的值，也不是「不知道」（lobstaff 的 flowctl-adapter 曾经这样兜底）。"""

import sys

from compliant import FakeDeploy

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    baseline = None

    def deploy_locked(self, target, baseline, expected):
        self.baseline = baseline
        return super().deploy_locked(target, baseline, expected)

    def write(self, result):
        released = [c["ok"] for c in result["checks"] if c["name"] == "lock_release"]
        if (result["op"] == "deploy" and self.lost and released == [None] and self.baseline
                and result["record"] is not None):
            result = {**result, "live_sha": self.baseline}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
