#!/usr/bin/env python3
"""不合规的假实现：git 出错时当成「没有迁移」。"""

import sys

from compliant import FakeDeploy

RULE = "unknown-on-fault"
GROUP = "has_migrations"


class Bad(FakeDeploy):
    def migration_files(self, base, head):
        return super().migration_files(base, head) or []


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
