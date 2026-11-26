"""
重命名 agent：agent_id 就是这个人在别人关系表里的名字，两者必须是同一个字符串。

    python tools/rename_agent.py OLD_ID NEW_ID [--alias 别名 ...] [--apply]

改动范围：
- Redis：key 名里含 OLD_ID 的（persona / subject_context / relationships / wm / outbox ...）改名，
  值里出现的 OLD_ID 精确替换；所有 agent 关系表里以 OLD_ID 或别名为 field 的记录改成 NEW_ID；
  这些 agent 工作记忆里 speaker 为别名的条目也改成 NEW_ID
- MongoDB 生命事件：agent_id；data.speaker / data.to 为 OLD_ID 的；
  关系表里用别名记这个人的 agent，其事件里 data.speaker / data.to 为别名的
- Qdrant：user_id = OLD_ID 的点改成 NEW_ID；用别名记这个人的 agent，其点的 target = 别名 的改成 NEW_ID

不带 --apply 只打印计划。--apply 时先把要改动的原始数据备份到 data/backups/。
"""
import argparse
import json
import os
import sys
from datetime import datetime

import redis
from bson import json_util
from pymongo import MongoClient
from qdrant_client import QdrantClient, models

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 本地服务不走系统代理（否则 qdrant_client 经 http_proxy 访问 localhost 会超时）
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "localhost,127.0.0.1"


def load_env() -> dict:
    env = {}
    with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("old")
    ap.add_argument("new")
    ap.add_argument("--alias", action="append", default=[], help="别人关系表里对这个人的旧称呼，可多次传")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    old, new, aliases = a.old, a.new, [x for x in a.alias if x and x != a.new]
    names = [old] + aliases  # 别人可能用来指这个人的全部旧名字

    env = load_env()
    r = redis.from_url(env["REDIS_URL"], decode_responses=True)
    rb = redis.from_url(env["REDIS_URL"])  # 二进制，用于 DUMP 备份
    mongo = MongoClient(env["MONGODB_URI"])[env["MONGODB_DB_NAME"]][env["MONGODB_COLLECTION_LIFE_EVENT"]]
    qd = QdrantClient(url=env["QDRANT_URL"])
    collections = [env["QDRANT_BRIEF_COLLECTION"], env["QDRANT_EPISODIC_COLLECTION"]]

    # ---------- 计划 ----------
    own_keys = sorted(k for k in r.scan_iter(f"*{old}*", count=2000))
    key_map = {k: k.replace(old, new) for k in own_keys}
    clash = [v for v in key_map.values() if r.exists(v)]
    if clash:
        sys.exit(f"目标 key 已存在，中止：{clash}")

    # 谁的关系表里用旧名字记了这个人（按改名之后的 agent_id 记）
    rel_hits = {}  # agent_id(新) -> [旧名字]
    for k in r.scan_iter("agent:*:relationships", count=2000):
        hit = [n for n in r.hkeys(k) if n in names]
        if hit:
            owner = k[len("agent:"):-len(":relationships")]
            rel_hits[owner.replace(old, new)] = hit
    # 用别名称呼这个人的 agent：它们事件 / 记忆里的别名要改
    alias_owners = {o: [n for n in h if n != old] for o, h in rel_hits.items() if any(n != old for n in h)}

    print(f"== {old} -> {new}  aliases={aliases}")
    print("Redis 改名 key:")
    for k, v in key_map.items():
        print(f"   {k} -> {v}")
    print("关系表 field 改名:", rel_hits or "无")

    mongo_ops = [({"agent_id": old}, "agent_id", None)]
    for field in ("data.speaker", "data.to"):
        mongo_ops.append(({field: old}, field, None))
    for owner, al in alias_owners.items():
        owners_in_db = list({owner, owner.replace(new, old)})
        for field in ("data.speaker", "data.to"):
            mongo_ops.append(({"agent_id": {"$in": owners_in_db}, field: {"$in": al}}, field, al))
    for q, field, _ in mongo_ops:
        print(f"Mongo {field:13s} {json.dumps(q, ensure_ascii=False)}: {mongo.count_documents(q)}")

    qd_ops = []
    for c in collections:
        qd_ops.append((c, models.Filter(must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=old))]),
                       {"user_id": new}))
        for owner, al in alias_owners.items():
            for uid in {owner, owner.replace(new, old)}:
                qd_ops.append((c, models.Filter(must=[
                    models.FieldCondition(key="user_id", match=models.MatchValue(value=uid)),
                    models.FieldCondition(key="target", match=models.MatchAny(any=al))]), {"target": new}))
    for c, flt, payload in qd_ops:
        print(f"Qdrant {c} set {payload}: {qd.count(c, count_filter=flt, exact=True).count}")

    if not a.apply:
        print("\n（dry-run，加 --apply 执行）")
        return

    # ---------- 备份 ----------
    os.makedirs(os.path.join(ROOT, "data", "backups"), exist_ok=True)
    backup_path = os.path.join(ROOT, "data", "backups",
                               f"rename_{old}_to_{new}_{datetime.now():%Y%m%d%H%M%S}.json")
    rel_keys = [f"agent:{o.replace(new, old)}:relationships" for o in rel_hits]
    wm_keys = [k for o in alias_owners for k in r.scan_iter(f"wm:{{{o.replace(new, old)}}}:*")]
    backup = {
        "redis": {k: rb.dump(k).hex() for k in set(own_keys) | set(rel_keys) | set(wm_keys)},
        "mongo": [json.loads(json_util.dumps(d)) for q, _, _ in mongo_ops for d in mongo.find(q, {"trace": 0})],
        "qdrant": {c: [{"id": str(p.id), "payload": {k: p.payload.get(k) for k in ("user_id", "target")}}
                       for p in qd.scroll(c, scroll_filter=flt, limit=10000, with_payload=True)[0]]
                   for c, flt, _ in qd_ops},
    }
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, default=str)
    print("备份:", backup_path)

    # ---------- Redis ----------
    for k, v in key_map.items():
        t = r.type(k)
        r.rename(k, v)
        if t == "string":
            r.set(v, r.get(v).replace(old, new), keepttl=True)
        elif t == "list":
            items = r.lrange(v, 0, -1)
            if any(old in x for x in items):
                ttl = r.ttl(v)
                p = r.pipeline(); p.delete(v); p.rpush(v, *[x.replace(old, new) for x in items])
                if ttl > 0:
                    p.expire(v, ttl)
                p.execute()
        elif t == "hash":
            for f_, val in r.hgetall(v).items():
                if old in val:
                    r.hset(v, f_, val.replace(old, new))
    for owner, hit in rel_hits.items():
        key = f"agent:{owner}:relationships"
        for n in hit:
            if r.hexists(key, new):
                print(f"   {key} 已有 {new}，跳过 {n}")
                continue
            r.hset(key, new, r.hget(key, n)); r.hdel(key, n)
    for owner, al in alias_owners.items():  # 工作记忆里 speaker 为别名的
        for k in r.scan_iter(f"wm:{{{owner}}}:*"):
            if r.type(k) != "list":
                continue
            items, changed = r.lrange(k, 0, -1), False
            for i, x in enumerate(items):
                try:
                    d = json.loads(x)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("speaker") in al:
                    d["speaker"] = new; items[i] = json.dumps(d, ensure_ascii=False, separators=(",", ":")); changed = True
            if changed:
                p = r.pipeline(); p.delete(k); p.rpush(k, *items); p.execute()

    # ---------- Mongo ----------
    for q, field, al in mongo_ops:
        if field == "agent_id":
            res = mongo.update_many(q, {"$set": {"agent_id": new}})
        elif field == "data.speaker":
            res = mongo.update_many(q, {"$set": {"data.speaker": new}})
        else:  # data.to 可能是字符串或列表
            src = al or [old]
            res = mongo.update_many(q, [{"$set": {"data.to": {"$cond": [
                {"$isArray": "$data.to"},
                {"$map": {"input": "$data.to", "in": {"$cond": [{"$in": ["$$this", src]}, new, "$$this"]}}},
                new]}}}])
        print(f"Mongo {field} {json.dumps(q, ensure_ascii=False)} -> {res.modified_count}")

    # ---------- Qdrant ----------
    for c, flt, payload in qd_ops:
        n = qd.count(c, count_filter=flt, exact=True).count
        if n:
            qd.set_payload(c, payload=payload, points=models.FilterSelector(filter=flt))
        print(f"Qdrant {c} {payload}: {n}")
    print("完成")


if __name__ == "__main__":
    main()
