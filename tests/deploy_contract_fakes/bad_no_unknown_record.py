#!/usr/bin/env python3
"""不合规的假实现：动过生产后结果未知时，明明写得进去，却不留 unknown 记录：事后从生产上看不出有过这次部署。"""

import sys

from compliant import FakeDeploy, check

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def deploy_unknown(self, target, phase, checks, error):
        checks.append(check("read_production", None, error))
        checks.append(check("record", None, "没写"))
        return self.result("deploy", None, touched=True, target=target, phase=phase, checks=checks)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
