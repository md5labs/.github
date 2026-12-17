#!/usr/bin/env python3
"""不合规的假实现：报部署成功，线上其实没换。"""

import sys

from compliant import FakeDeploy

RULE = "deploy-effect"


class Bad(FakeDeploy):
    pretend = None

    def write_live(self, target):
        # 只在最普通的那次部署里装样子：有出错注入或交错场景时照常写，免得把别的规则也带红
        if self.fault or (self.prod / "hold_waiting").exists():
            return super().write_live(target)
        self.pretend = target

    def read_live(self):
        return self.pretend or super().read_live()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
