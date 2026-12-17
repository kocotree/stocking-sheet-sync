"""在旧版镜像中运行。只读双次核对，快照仅输出至受保护的标准输出。"""

import argparse
import json
import os
import re
import sys
import tomllib

from redis import Redis


def read_snapshot(client, prefix, *, rehearse):
    root = prefix + ":"
    if not re.fullmatch(r"[\w:-]+", prefix):
        raise ValueError("命名空间无效")
    keys = set(client.scan_iter(match=root + "*", count=200))
    if root + "lock:scan" in keys:
        raise ValueError("仍有搬运锁，请等待业务空闲")
    worker = root + "queue:worker:lock:scan"
    if worker in keys and not rehearse:
        raise ValueError("切换前须停止旧消费者")
    keys.discard(worker)
    excluded = {k for k in keys if k.startswith(root + "acceptance:")}
    keys -= excluded
    stream = root + "queue:tasks"
    if stream not in keys:
        raise ValueError("未找到原任务流，请核对逻辑库和命名空间")
    keys.remove(stream)
    results = root + "queue:result:"
    jobs = sorted(k for k in keys if k.startswith(results))
    records = sorted(keys.difference(jobs))
    with client.pipeline(transaction=False) as pipe:
        pipe.xrange(stream)
        for key in jobs:
            pipe.hgetall(key)
            pipe.pexpiretime(key)
        for key in records:
            pipe.get(key)
            pipe.pttl(key)
        values = iter(pipe.execute())
    tasks = next(values)
    statuses = {key[len(results) :]: [next(values), next(values)] for key in jobs}
    bodies = {}
    for key in records:
        body, ttl = next(values), next(values)
        if body is None or ttl != -1:
            raise ValueError("出现非永久业务状态，请检查后再导出")
        bodies[key] = body
    return {
        "format": 1,
        "mode": "rehearsal" if rehearse else "cutover",
        "prefix": prefix,
        "records": bodies,
        "tasks": tasks,
        "jobs": statuses,
        "excluded_acceptance": len(excluded),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rehearse", action="store_true")
    args = parser.parse_args()
    with open("config/config.toml", "rb") as file:
        prefix = tomllib.load(file)["redis"]["key_prefix"].strip().rstrip(":")
    with Redis.from_url(
        os.environ["REDIS_URL"], decode_responses=True, socket_connect_timeout=5, socket_timeout=10
    ) as client:
        snapshot = read_snapshot(client, prefix, rehearse=args.rehearse)
        if snapshot != read_snapshot(client, prefix, rehearse=args.rehearse):
            raise ValueError("导出期间状态有变化，请重新导出")
    json.dump(snapshot, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
