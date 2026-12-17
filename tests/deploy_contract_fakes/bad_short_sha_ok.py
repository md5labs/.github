#!/usr/bin/env python3
"""不合规的假实现：sha 参数不校验，分支名、短 sha 都收。"""

import sys

from compliant import FakeDeploy

RULE = "usage"
GROUP = "usage"


class Bad(FakeDeploy):
    def is_sha(self, value):
        return True


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
