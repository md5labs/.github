#!/usr/bin/env python3
"""不合规的假实现：切完版本后回读没回，输出却把线上版本填成目标（猜的，不是读到的）。切换真的生效时碰巧猜对，
切换没落到生产上时（switch_dropped）就和假生产对不上。"""

import sys

from compliant import FakeDeploy

RULE = "deploy-effect"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "deploy" and result["touched"] is not False and result["live_sha"] is None:
            result = {**result, "live_sha": result["target_sha"]}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
