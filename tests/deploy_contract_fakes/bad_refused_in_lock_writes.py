#!/usr/bin/env python3
"""不合规的假实现：拿到锁后发现线上变了、拒绝了，却在生产上留下了东西（暂存目录），报的还是「没动」。"""

import sys

from compliant import FakeDeploy

RULE = "untouched"


class Bad(FakeDeploy):

    def deploy_locked(self, target, baseline):
        result = super().deploy_locked(target, baseline)
        if result["ok"] is False and result["touched"] is False:
            (self.prod / "staging").write_text(target + "\n", encoding="utf-8")
        return result


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
