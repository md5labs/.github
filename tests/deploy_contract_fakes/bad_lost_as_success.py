#!/usr/bin/env python3
"""不合规的假实现：切完版本后和生产断了联系，后面的读写都没法确认，却当成都成功了，照样报部署成功。"""

import sys

from compliant import FakeDeploy, ProdError

RULE = "unknown-on-fault"


class Bad(FakeDeploy):

    switched = False

    def write_live(self, target):
        try:
            super().write_live(target)
        finally:
            self.switched = True

    def transport(self):
        try:
            super().transport()
        except ProdError:
            if not self.switched:
                raise


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
