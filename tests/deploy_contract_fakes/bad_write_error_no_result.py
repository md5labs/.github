#!/usr/bin/env python3
"""不合规的假实现：部署记录真的写不进去（文件系统报错）时直接退出 1，不给最后一行 JSON：调用方看不出动没动过生产。
锁照样放掉了（像 bash 脚本的 trap），只违反「出错也要给契约结果」这一条。"""

import json
import os
import sys

from compliant import FakeDeploy, now

RULE = "last-line-json"
WRITE_PATH = True  # 写路径的样本：只在隔离容器里跑


class Bad(FakeDeploy):
    def write_record(self, target, result):
        self.transport()
        self.hold("before_record_write")
        record = {"sha": target, "result": result, "at": now()}
        try:
            (self.prod / "record").write_text(json.dumps(record) + "\n", encoding="utf-8")
        except OSError as e:
            print(f"写部署记录出错：{type(e).__name__}", file=sys.stderr)
            self.release_lock()
            sys.stdout.flush()
            os._exit(1)
        return record


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
