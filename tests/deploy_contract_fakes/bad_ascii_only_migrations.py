#!/usr/bin/env python3
"""不合规的假实现：判迁移时用不带 -z 的 git diff：中文文件名被 git 加了引号转义，按目录匹配就漏掉了。"""

import sys

from compliant import FakeDeploy

RULE = "migrations"


class Bad(FakeDeploy):
    def migration_files(self, base, head):
        p = self.git("diff", "--name-only", base, head)
        if p is None or p.returncode != 0:
            return None
        return [path for path in p.stdout.splitlines() if "migrations" in path.split("/")[:-1]]


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
