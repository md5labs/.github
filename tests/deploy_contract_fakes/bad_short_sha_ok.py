#!/usr/bin/env python3
"""不合规的假实现：sha 参数不校验：分支名、短 sha、大写的都收，自己解析成完整 sha 接着跑。"""

import sys

from compliant import FakeDeploy

RULE = "usage"


class Bad(FakeDeploy):
    def is_sha(self, value):
        return True

    def parse(self, argv):
        op, args = super().parse(argv)
        if op == "plan":
            p = self.git("rev-parse", "--verify", "--quiet", args[0].lower()[:40] + "^{commit}")
            if p is not None and p.returncode == 0:
                args = [p.stdout.strip()] + args[1:]
        return op, args


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
