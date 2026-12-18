#!/usr/bin/env python3
"""自测用（不是 bad_* 样本）：deploy 真的改了假生产，输出却在最后一行 JSON 写到一半时断了。
契约测试看到这一次出错，后面的 deploy 一条都不该再发。"""

import sys

from compliant import FakeDeploy


class Broken(FakeDeploy):
    def write(self, result):
        if result["op"] == "deploy":
            print('{"contract":"deploy/v1","op":"deploy","ok":tr')
            return
        super().write(result)


if __name__ == "__main__":
    sys.exit(Broken().main(sys.argv[1:]))
