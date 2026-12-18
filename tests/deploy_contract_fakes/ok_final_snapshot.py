#!/usr/bin/env python3
"""合规的变体：deploy 动过生产而结果没读到线上版本时，收尾再读一次线上版本，读到了就照实报（lobstaff 的 flowctl-adapter
就是这样）。回读只失败那一次时报的是真实的 D；切换没落到生产上时报的是真实的旧版本；连不上就仍是 null。"""

import sys

from compliant import FakeDeploy, ProdError


class Variant(FakeDeploy):
    def write(self, result):
        if result["op"] == "deploy" and result["touched"] is not False and result["live_sha"] is None:
            try:
                result = {**result, "live_sha": self.read_live()}
            except ProdError:
                pass
        super().write(result)


if __name__ == "__main__":
    sys.exit(Variant().main(sys.argv[1:]))
