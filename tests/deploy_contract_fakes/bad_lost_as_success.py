#!/usr/bin/env python3
"""不合规的假实现：切完版本后和生产断了联系，后面的读写都没法确认，却当成都成功了，照样报部署成功。
（断了就是断了：记录、放锁其实都没落到生产上，只是它自己以为成了。）"""

import sys

from compliant import FakeDeploy, now

RULE = "unknown-on-fault"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):

    def transport(self):
        if not self.lost:
            super().transport()

    def write_record(self, target, result):
        if self.lost:
            return {"sha": target, "result": result, "at": now()}
        return super().write_record(target, result)

    def release_lock(self):
        if self.lost:
            return True
        return super().release_lock()


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
