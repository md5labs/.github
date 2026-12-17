#!/usr/bin/env python3
"""不合规的假实现：输出里少了 touched 字段。"""

import json
import sys

from compliant import FakeDeploy

RULE = "fields"
GROUP = "status"


class Bad(FakeDeploy):
    def write(self, result):
        del result["touched"]
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
