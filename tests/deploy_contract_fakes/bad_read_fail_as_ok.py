#!/usr/bin/env python3
"""不合规的假实现：读生产失败时拿本地仓的 HEAD 顶替线上版本，照常往下走。"""

import sys

from compliant import LOCK_FREE, FakeDeploy, ProdError

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def read_live(self):
        try:
            return super().read_live()
        except ProdError:
            if self.lost:
                raise
            return self.git("rev-parse", "HEAD").stdout.strip()

    def read_lock(self):
        try:
            return super().read_lock()
        except ProdError:
            return dict(LOCK_FREE)

    def read_record(self):
        try:
            return super().read_record()
        except ProdError:
            return None


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
