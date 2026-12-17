#!/usr/bin/env python3
"""不合规的假实现：部署记录里同一个键写了两次、多了不认识的字段，它不当回事：重复的取后一个，多出来的丢掉，照常报 status 成功。"""

import json
import sys

from compliant import RECORD_RESULTS, SHA_RE, FakeDeploy, ProdError, is_time

RULE = "unknown-on-fault"


class Bad(FakeDeploy):
    def read_record(self):
        try:
            return super().read_record()
        except ProdError:
            try:
                data = json.loads((self.prod / "record").read_text(encoding="utf-8"))
                record = {"sha": data["sha"], "result": data["result"], "at": data["at"]}
            except (OSError, ValueError, KeyError, TypeError):
                raise ProdError("record 的内容认不出") from None
            if not (isinstance(record["sha"], str) and SHA_RE.fullmatch(record["sha"])
                    and record["result"] in RECORD_RESULTS and is_time(record["at"])):
                raise ProdError("record 的内容认不出") from None
            return record


if __name__ == "__main__":
    sys.exit(Bad().main(sys.argv[1:]))
