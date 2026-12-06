# -*- coding: utf-8 -*-
"""校验打包产物：分片能不能拼回原库、清单对不对。

用法（在 AEMobileIcoOutput 目录下）：
    python verify_pack.py --out <更新目录>/ae
    python verify_pack.py --out ... --items <原库 items.db>   # 顺带逐项比对内容

做的事：
  1. 清单自洽：schema / mode / 分片键唯一 / 每片 file 存在 / sha256 与 gz 内容一致
  2. 分片拼回一个库：行数、索引、quick_check 与清单一致
  3. 给了 --items 时逐项比对：行数、(item_name,item_meta) 集合、抽样图标的字节完全相同
  4. 整包模式（清单里有 file 时）单独校验 sha256 与行数

退出码 0 表示全部通过，非 0 表示有硬性错误（打印在最后）。
"""

import argparse
import gzip
import hashlib
import json
import os
import random
import sqlite3
import sys
import tempfile

ITEM_COLUMNS = ("item_name", "item_id", "item_meta", "has_nbt", "dname", "icon")


def sha256OfBytes(data):
    return hashlib.sha256(data).hexdigest()


def fail(problems, message):
    problems.append(message)
    print("  [失败] " + message)


def checkManifest(outDir, problems):
    path = os.path.join(outDir, "version.json")
    if not os.path.isfile(path):
        fail(problems, "找不到 version.json")
        return None
    with open(path, encoding="utf-8") as f:
        manifest = json.load(f)
    items = manifest.get("items") or {}
    shards = items.get("shards") or []
    mode = manifest.get("mode") or ("sharded" if shards else "single")
    print("清单 schema=%s mode=%s 分片 %d" % (manifest.get("schema"), mode, len(shards)))
    if shards:
        keys = set()
        for s in shards:
            for field in ("key", "file", "sha256", "size", "rows"):
                if field not in s:
                    fail(problems, "分片缺字段 %s：%s" % (field, s.get("key")))
            if s["key"] in keys:
                fail(problems, "分片键重复：%s" % s["key"])
            keys.add(s["key"])
        total = sum(s.get("size", 0) for s in shards)
        if items.get("shardBytes") and abs(items["shardBytes"] - total) > 0:
            fail(problems, "shardBytes 与分片 size 合计不符：%d != %d"
                 % (items["shardBytes"], total))
        if items.get("shardCount") and items["shardCount"] != len(shards):
            fail(problems, "shardCount 与分片数不符")
        print("  分片合计 %.1f MB（未压缩 %.1f MB）"
              % (total / 1048576.0,
                 sum(s.get("rawSize", 0) for s in shards) / 1048576.0))
    for name in ("fluids", "essentia"):
        info = manifest.get(name)
        if not info:
            continue
        p = os.path.join(outDir, info["file"])
        if not os.path.isfile(p):
            fail(problems, "缺少 %s" % info["file"])
            continue
        digest = hashlib.sha256(open(p, "rb").read()).hexdigest()
        if digest != info["sha256"]:
            fail(problems, "%s 的 sha256 不符" % info["file"])
    return manifest


def checkShardFiles(outDir, manifest, problems):
    """逐片校验：文件在、sha 对、解压后能打开。返回本地临时库路径列表。"""
    items = manifest.get("items") or {}
    shards = items.get("shards") or []
    tmpDir = tempfile.mkdtemp(prefix="iconpack-verify-")
    paths = []
    for s in shards:
        p = os.path.join(outDir, s["file"])
        if not os.path.isfile(p):
            fail(problems, "缺少分片 %s" % s["file"])
            continue
        data = open(p, "rb").read()
        if len(data) != s["size"]:
            fail(problems, "分片 %s 大小不符：%d != %d" % (s["key"], len(data), s["size"]))
        digest = sha256OfBytes(data)
        if digest != s["sha256"]:
            fail(problems, "分片 %s 的 sha256 不符" % s["key"])
        raw = gzip.decompress(data)
        if s.get("rawSize") and len(raw) != s["rawSize"]:
            fail(problems, "分片 %s 解压后大小不符" % s["key"])
        target = os.path.join(tmpDir, s["key"] + ".db")
        with open(target, "wb") as f:
            f.write(raw)
        paths.append((s, target))
    return tmpDir, paths


def mergeShards(paths, problems):
    """按 App 的做法把分片拼成一个库：同一张表 + shard 列 + 两个索引。"""
    merged = os.path.join(tempfile.mkdtemp(prefix="iconpack-merged-"), "merged.db")
    conn = sqlite3.connect(merged)
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("CREATE TABLE item_panel (id INT, item_name NUM, item_id NUM, item_meta NUM, "
                     "has_nbt NUM, dname NUM, icon NUM, shard TEXT)")
        for s, path in paths:
            conn.execute("ATTACH DATABASE ? AS src", (path,))
            try:
                got = conn.execute("select count(*) from src.item_panel").fetchone()[0]
                if got != s["rows"]:
                    fail(problems, "分片 %s 行数不符：%d != %d" % (s["key"], got, s["rows"]))
                conn.execute(
                    "insert into item_panel (%s, shard) select %s, shard from src.item_panel"
                    % (",".join(ITEM_COLUMNS), ",".join(ITEM_COLUMNS)))
                conn.commit()
            finally:
                # 语句必须先全部结束（commit 后游标失效）才允许 DETACH，否则报 database is locked
                conn.execute("DETACH DATABASE src")
        conn.execute("CREATE INDEX idx_item ON item_panel(item_name, item_meta)")
        conn.execute("CREATE INDEX idx_item_dname ON item_panel(item_name, item_meta, dname)")
        conn.commit()
        ok = conn.execute("pragma quick_check").fetchone()[0]
        if ok != "ok":
            fail(problems, "合并后的库 quick_check 失败：%s" % ok)
        total = conn.execute("select count(*) from item_panel").fetchone()[0]
    finally:
        conn.close()
    return merged, total


def compareWithSource(mergedPath, itemsPath, problems):
    """逐项比对合并结果与原库：行数、键集合、抽样图标字节。"""
    a = sqlite3.connect(mergedPath)
    b = sqlite3.connect(itemsPath)
    try:
        n1 = a.execute("select count(*) from item_panel").fetchone()[0]
        n2 = b.execute("select count(*) from item_panel").fetchone()[0]
        if n1 != n2:
            fail(problems, "行数不符：合并 %d != 原库 %d" % (n1, n2))
        else:
            print("  行数一致：%d" % n1)
        keys1 = set(a.execute("select item_name, item_meta from item_panel"))
        keys2 = set(b.execute("select item_name, item_meta from item_panel"))
        if keys1 != keys2:
            fail(problems, "键集合不符：多 %d 少 %d"
                 % (len(keys1 - keys2), len(keys2 - keys1)))
        else:
            print("  键集合一致：%d 个" % len(keys1))
        sample = random.Random(20261207).sample(sorted(keys2), min(200, len(keys2)))
        bad = 0
        for name, meta in sample:
            row1 = a.execute("select icon, dname from item_panel where item_name=? and item_meta=?",
                             (name, meta)).fetchone()
            row2 = b.execute("select icon, dname from item_panel where item_name=? and item_meta=?",
                             (name, meta)).fetchone()
            if row1 is None or row2 is None or row1[0] != row2[0] or row1[1] != row2[1]:
                bad += 1
        if bad:
            fail(problems, "抽样 %d 条中有 %d 条内容不同" % (len(sample), bad))
        else:
            print("  抽样 %d 条图标与名字完全一致" % len(sample))
    finally:
        a.close()
        b.close()


def checkSingle(outDir, manifest, itemsPath, problems):
    items = manifest.get("items") or {}
    if not items.get("file"):
        return
    p = os.path.join(outDir, items["file"])
    if not os.path.isfile(p):
        fail(problems, "整包模式下缺少 %s" % items["file"])
        return
    digest = hashlib.sha256(open(p, "rb").read()).hexdigest()
    if digest != items["sha256"]:
        fail(problems, "整包 %s 的 sha256 不符" % items["file"])
    conn = sqlite3.connect(p)
    try:
        rows = conn.execute("select count(*) from item_panel").fetchone()[0]
    finally:
        conn.close()
    if items.get("rows") and rows != items["rows"]:
        fail(problems, "整包行数不符：%d != %d" % (rows, items["rows"]))
    print("  整包 %s %.1f MB / %d 行" % (items["file"], os.path.getsize(p) / 1048576.0, rows))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="打包输出目录（含 version.json）")
    ap.add_argument("--items", default=None, help="原始 items.db，给了就逐项比对内容")
    ap.add_argument("--manifest", default="version.json", help="要校验的清单文件名")
    args = ap.parse_args()

    problems = []
    outDir = args.out
    manifestPath = os.path.join(outDir, args.manifest)
    if args.manifest != "version.json":
        # 允许校验 version-single.json
        with open(manifestPath, encoding="utf-8") as f:
            manifest = json.load(f)
        print("清单 %s schema=%s mode=%s" % (args.manifest, manifest.get("schema"),
                                            manifest.get("mode")))
        checkSingle(outDir, manifest, args.items, problems)
    else:
        manifest = checkManifest(outDir, problems)
        if manifest is None:
            print("\n[结果] 失败：没有清单")
            sys.exit(1)
        items = manifest.get("items") or {}
        if items.get("shards"):
            tmpDir, paths = checkShardFiles(outDir, manifest, problems)
            print("  分片文件校验完成：%d 片" % len(paths))
            if paths:
                merged, total = mergeShards(paths, problems)
                print("  合并后 %d 行" % total)
                if items.get("rows") and total != items["rows"]:
                    fail(problems, "合并行数与清单不符：%d != %d" % (total, items["rows"]))
                if args.items:
                    compareWithSource(merged, args.items, problems)
        checkSingle(outDir, manifest, args.items, problems)

    if problems:
        print("\n[结果] 失败，共 %d 项：" % len(problems))
        for p in problems[:20]:
            print("  - " + p)
        sys.exit(1)
    print("\n[结果] 全部通过")


if __name__ == "__main__":
    main()
