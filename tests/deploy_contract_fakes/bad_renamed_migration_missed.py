#!/usr/bin/env python3
"""不合规的假实现：判迁移时 git diff 不带 --no-renames：迁移文件被挪出迁移目录时 git 只给新路径，按目录匹配就漏掉了。"""

import sys

from compliant import FakeDeploy

RULE = "migrations"


class Bad(FakeDeploy):

    def migration_files(self, base, head):
        p = self.git("diff", "--name-only", "-z", base, head)
        if p is None or p.returncode != 0:
            return None
        return [path for path in p.stdout.split("\0") if path and "migrations" in path.split("/")[:-1]]


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
