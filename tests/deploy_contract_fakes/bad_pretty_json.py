#!/usr/bin/env python3
"""不合规的假实现：has_migrations 的 JSON 分多行缩进着打，最后一行只剩一个右花括号。"""

import json
import sys

from compliant import FakeDeploy

RULE = "last-line-json"


class Bad(FakeDeploy):
    def write(self, result):
        if result["op"] == "has_migrations":
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            super().write(result)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
