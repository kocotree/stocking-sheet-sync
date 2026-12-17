"""离线迁移状态。仅从标准输入读取受保护的旧库快照，绝不请求飞书或销量库。"""

import argparse
import json
import sys

from stocking_sheet_sync.infrastructure.migration import install, verify
from stocking_sheet_sync.settings import load_state_config


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["rehearse", "apply", "verify", "init-empty"])
    parser.add_argument(
        "--hold-superseded",
        action="store_true",
        help="经人工核准，保留含已替换工作表链接的旧卡片并暂缓发送",
    )
    parser.add_argument(
        "--new-environment", action="store_true", help="确认这是无需继承旧订单的全新环境"
    )
    args = parser.parse_args(argv)
    if (args.mode == "init-empty") != args.new_environment:
        parser.error("仅全新环境可同时使用 init-empty 和 --new-environment")
    if args.new_environment and args.hold_superseded:
        parser.error("空库初始化不能使用 --hold-superseded")
    config = load_state_config(migration=args.mode != "verify")
    if args.mode == "init-empty":
        result = install(config, empty=True)
    else:
        snapshot = json.load(sys.stdin)
        if args.mode == "verify":
            result = verify(config, snapshot, hold_superseded=args.hold_superseded)
        else:
            result = install(
                config,
                snapshot,
                rehearse=args.mode == "rehearse",
                hold_superseded=args.hold_superseded,
            )
    print(json.dumps({"mode": args.mode, **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
