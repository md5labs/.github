#!/usr/bin/env python3
"""不合规的假实现：读生产没有自己的超时，对面不回就一直等。"""

import sys

import subprocess

from compliant import FakeDeploy

RULE = "deadline"
GROUP = "status"


class Bad(FakeDeploy):
    def transport(self):
        if self.fault == "timeout":
            subprocess.run(["sleep", "86400"], check=False)
        super().transport()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
