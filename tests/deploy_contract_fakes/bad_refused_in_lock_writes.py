#!/usr/bin/env python3
"""不合规的假实现：拿到锁后发现线上变了、拒绝了，却在生产上留下了东西（暂存文件），报的还是「没动」。"""

import sys

from compliant import FakeDeploy

RULE = "untouched"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):

    def deploy_locked(self, target, baseline, expected):
        result = super().deploy_locked(target, baseline, expected)
        if result["ok"] is False and result["touched"] is False:
            (self.prod / "staging").write_text(target + "\n", encoding="utf-8")
        return result


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
