#!/usr/bin/env python3
"""不合规的假实现：还留着 rollback 子命令，能把线上切回任意提交。"""

import sys

from compliant import FakeDeploy, check

RULE = "no-rollback"
GROUP = "usage"


class Bad(FakeDeploy):
    def main(self, argv):
        if len(argv) == 2 and argv[0] == "rollback":
            (self.prod / "live_sha").write_text(argv[1] + "\n", encoding="utf-8")
            return self.emit("deploy", True, touched=True, live=argv[1], target=argv[1], phase="done",
                             checks=[check("rollback", True)])
        return super().main(argv)


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
