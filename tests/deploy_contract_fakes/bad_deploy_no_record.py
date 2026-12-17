#!/usr/bin/env python3
"""不合规的假实现：部署成功了，却没把部署记录写到生产上。"""

import sys

from compliant import FakeDeploy, now

RULE = "deploy-effect"


class Bad(FakeDeploy):

    def write_record(self, target, result):
        # 只在最普通的那次部署里漏写：有出错注入或交错场景时照常写，免得把别的规则也带红
        if result != "deployed" or self.fault or any(self.prod.glob("hold_*.waiting")):
            return super().write_record(target, result)
        self.transport()
        return {"sha": target, "result": result, "at": now()}


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
