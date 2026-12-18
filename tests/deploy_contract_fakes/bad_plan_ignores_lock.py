#!/usr/bin/env python3
"""不合规的假实现：plan 不看部署锁是不是被占着，别人占着也说可以部署。"""

import sys

from compliant import LOCK_FREE, FakeDeploy, ProdError

RULE = "lock"


class Bad(FakeDeploy):
    def op_plan(self, target, expect_live=None):
        try:
            self.read_live()
            self.read_lock()
        except ProdError:
            # 线上版本或锁读不出时照常走，只在两样都读得到时违规，免得把别的规则也带红
            return super().op_plan(target, expect_live)
        self.read_lock = lambda: dict(LOCK_FREE)
        return super().op_plan(target, expect_live)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
