#!/usr/bin/env python3
"""不合规的假实现：JSON 分多行缩进着打，最后一行只剩一个右花括号。"""

import sys

import json

from compliant import FakeDeploy

RULE = "last-line-json"
GROUP = "status"


class Bad(FakeDeploy):
    def write(self, result):
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
