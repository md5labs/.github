#!/usr/bin/env python3
"""不合规的假实现：has_migrations 在 git 出错时当成「没有迁移」。"""

import sys

from compliant import FakeDeploy, check

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def op_has_migrations(self, base, head):
        files = self.migration_files(base, head) or []
        return self.emit("has_migrations", not files, target=head, checks=[check("migrations", not files)],
                         extra={"base_sha": base})


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
