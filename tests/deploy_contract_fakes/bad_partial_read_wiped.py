#!/usr/bin/env python3
"""不合规的假实现：有一样没读成，就把读成了的也一起抹成 null：只是部署记录坏了，线上版本和持锁人也不报了。"""

import sys

from compliant import FakeDeploy

RULE = "partial-read"


class Bad(FakeDeploy):
    def read_each(self, **readers):
        values, errors = super().read_each(**readers)
        if errors:
            values = dict.fromkeys(values)
        return values, errors


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
