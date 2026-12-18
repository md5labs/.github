#!/usr/bin/env python3
"""合规的变体（保守）：放锁没成时，连这次已经写成的部署记录也不报，record 写 null，checks 里写明记录确认不了。
报 null 是「不知道」，不算违规；报出来的只要不和假生产矛盾就行。"""

import sys

from compliant import FakeDeploy, check


class Variant(FakeDeploy):
    def write(self, result):
        released = [c["ok"] for c in result["checks"] if c["name"] == "lock_release"]
        if result["op"] == "deploy" and released == [None] and result["record"] is not None:
            checks = [c for c in result["checks"] if c["name"] != "record"]
            result = {**result, "record": None, "checks": checks + [check("record", None, "放锁时失联，记录确认不了")]}
        super().write(result)


if __name__ == "__main__":
    sys.exit(Variant().main(sys.argv[1:]))
