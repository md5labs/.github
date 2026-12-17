#!/usr/bin/env python3
"""不合规的假实现：plan 的输出里少了 touched 字段。"""

import json
import sys

from compliant import FakeDeploy

RULE = "fields"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "plan":
            del result["touched"]
            print(json.dumps(result, ensure_ascii=False))
        else:
            super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
