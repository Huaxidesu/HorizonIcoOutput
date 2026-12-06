# -*- coding: utf-8 -*-
"""图标库打包器：把建好的库打成 App 可下载的更新包。

导出与打包是两个独立阶段：
  1. 导出 / 建库 —— mod 的 /aemobileicons dump 产出 PNG，scripts/ 下的脚本建成 .db
  2. 打包（本脚本）—— 把 .db 打成更新包，模式二选一

两种模式（App 侧也只认一种）：
  single   整包：items.db 原样分发（约 190MB），App 整包下载后整体替换。
  sharded  散文件：items.db 按 modid 分桶切片，App 只下载变动的分片后本地合并。
           流体库 2.0MB、源质库 0.24MB 本身不大，两种模式下都保持单文件。

用法（在 AEMobileIcoOutput 目录下）：
    python pack_icons.py --out <更新目录>/ae --mode all       # 两种都出（默认）
    python pack_icons.py --out <更新目录>/ae --mode sharded   # 只出散文件包
    python pack_icons.py --out <更新目录>/ae --mode single    # 只出整包
    python pack_icons.py --out ... --version 2026.12.07-1 --note "补矿石图标"

产物（<out> 目录下）：
    version.json           当前模式的清单（sharded 为 schema 3，single 为 schema 2）
    version-single.json    --mode all 时额外写出的整包清单，把更新源指向它即走整包
    icons/items.db(.gz)    整包模式的物品库
    icons/fluids.db(.gz)   流体库
    icons/essentia.db(.gz) 源质库
    icons/shards/<key>-<sha12>.db.gz   散文件模式的分片

分片规则
--------
每个 modid 按图标总量除以 --shard-size 得到桶数 N，行按
sha1("item_name\0item_meta") % N 落桶。桶内成员因此与其它物品的增删无关：
补一个图标只会重写它所在的那一桶，不会连带重算后续分片。

分片按内容寻址：文件名后缀是 gz 内容的 sha256 前 12 位，内容不变文件名就不变，
git 里没变的分片不会产生新对象，push 只传真正改动的分片。
每次打包会删除清单已不引用的旧分片（--keep-old 可保留）。
"""

import argparse
import glob
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
ASSETS = os.path.join(ROOT, "AEMobileApp", "assets")
DEFAULT_ITEMS = os.path.join(ASSETS, "items.db")
DEFAULT_FLUIDS = os.path.join(ASSETS, "fluids.db")
DEFAULT_ESSENTIA = os.path.join(ASSETS, "essentia.db")

# 单片未压缩上限。图标是 PNG，gzip 后约为原来的 0.8 倍，
# 8MB 的片压完约 6.5MB，低于各 git 平台常见的单文件上限。
DEFAULT_SHARD_SIZE = 8 * 1024 * 1024
# 单片 gz 超过这个值就告警（多数 git 平台单文件上限在 10MB 级）
SHARD_WARN_BYTES = 9 * 1024 * 1024

SHARD_DIR = "icons/shards"

# 列顺序与 AEMobileApp/src/db.ts 的查询、scripts/build_item_icons.py 的建表一致
ITEM_COLUMNS = ("item_name", "item_id", "item_meta", "has_nbt", "dname", "icon")


def sha256Of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sanitize(part):
    """与 mod 端 GuiIconDumper.sanitize 一致：文件名只保留安全字符。"""
    return re.sub(r"[^A-Za-z0-9._-]", "_", part)


def modidOf(itemName):
    """item_name 形如 gregtech:gt.metaitem.01，取冒号前作为分片分组键。"""
    i = itemName.find(":")
    return itemName[:i] if i > 0 else "_other"


def bucketOf(name, meta, buckets):
    """桶号：与其它物品无关的稳定散列，保证补图标不会重排整组。"""
    if buckets <= 1:
        return 0
    raw = ("%s\0%d" % (name, meta)).encode("utf-8")
    return int(hashlib.sha1(raw).hexdigest()[:8], 16) % buckets


# ---------------------------------------------------------------- 单文件库


def packOne(name, path, outDir, version, counts):
    """把一个库复制进 icons/ 并生成 gz，返回清单条目。"""
    if not os.path.isfile(path):
        return None
    rawSize = os.path.getsize(path)
    digest = sha256Of(path)
    target = os.path.join(outDir, "icons", "%s.db" % name)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if os.path.abspath(target) != os.path.abspath(path):
        with open(path, "rb") as src, open(target, "wb") as dst:
            for chunk in iter(lambda: src.read(4 * 1024 * 1024), b""):
                dst.write(chunk)
    gzPath = target + ".gz"
    with open(target, "rb") as src, gzip.GzipFile(gzPath, "wb", compresslevel=6, mtime=0) as dst:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            dst.write(chunk)
    info = {
        "version": version,
        "sha256": digest,
        "size": rawSize,
        "file": "icons/%s.db" % name,
        "gzFile": "icons/%s.db.gz" % name,
        "gzSize": os.path.getsize(gzPath),
    }
    info.update(counts.get(name, {}))
    return info


# ---------------------------------------------------------------- 分片


def readItems(dbPath):
    conn = sqlite3.connect(dbPath)
    try:
        return conn.execute(
            "select %s from item_panel order by rowid" % ",".join(ITEM_COLUMNS)).fetchall()
    finally:
        conn.close()


def groupShards(rows, shardSize):
    """按 modid 分组、组内按稳定散列分桶，返回 [(modid, bucket, buckets, rows), ...]。"""
    groups = {}
    order = []
    sizes = {}
    for row in rows:
        modid = modidOf(row[0])
        if modid not in groups:
            groups[modid] = []
            sizes[modid] = 0
            order.append(modid)
        groups[modid].append(row)
        sizes[modid] += len(row[5]) if row[5] is not None else 0

    shards = []
    for modid in order:
        buckets = max(1, (sizes[modid] + shardSize - 1) // shardSize)
        parts = {}
        for row in groups[modid]:
            b = bucketOf(row[0], row[2], buckets)
            parts.setdefault(b, []).append(row)
        for b in sorted(parts):
            shards.append((modid, b + 1, buckets, parts[b]))
    return shards


def writeShard(rows, targetBase, key):
    """把一批行写成独立的小 sqlite 库，返回 (路径, 字节数)。

    分片库多一列 shard：App 合并进主库后靠它定位「这一批行属于哪个分片」，
    增量更新时按 shard 整片删除再整片插入，不必逐行比对。
    """
    tmp = targetBase + ".db"
    if os.path.exists(tmp):
        os.remove(tmp)
    conn = sqlite3.connect(tmp)
    try:
        conn.execute("PRAGMA page_size=4096")
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("CREATE TABLE item_panel (id INT, item_name NUM, item_id NUM, "
                     "item_meta NUM, has_nbt NUM, dname NUM, icon NUM, shard TEXT)")
        conn.executemany(
            "insert into item_panel (%s, shard) values (?,?,?,?,?,?,?)" % ",".join(ITEM_COLUMNS),
            [row + (key,) for row in rows])
        conn.commit()
    finally:
        conn.close()
    return tmp, os.path.getsize(tmp)


def buildShards(itemsPath, outDir, version, counts, shardSize, keepOld):
    """把物品库切成内容寻址的分片，返回清单里的 items 段。"""
    rows = readItems(itemsPath)
    shards = groupShards(rows, shardSize)
    shardDir = os.path.join(outDir, SHARD_DIR)
    os.makedirs(shardDir, exist_ok=True)
    tmpDir = os.path.join(outDir, ".shard-tmp")
    os.makedirs(tmpDir, exist_ok=True)

    entries = []
    used = set()
    oversized = []
    for modid, bucket, buckets, chunk in shards:
        key = "%s-%d" % (sanitize(modid), bucket)
        rawPath, rawSize = writeShard(chunk, os.path.join(tmpDir, key), key)
        with open(rawPath, "rb") as src:
            data = src.read()
        os.remove(rawPath)
        payload = gzip.compress(data, 6, mtime=0)
        digest = hashlib.sha256(payload).hexdigest()
        fileName = "%s-%s.db.gz" % (key, digest[:12])
        with open(os.path.join(shardDir, fileName), "wb") as f:
            f.write(payload)
        used.add(fileName)
        if len(payload) > SHARD_WARN_BYTES:
            oversized.append((fileName, len(payload)))
        entries.append({
            "key": key,
            "modid": modid,
            "bucket": bucket,
            "buckets": buckets,
            "file": "%s/%s" % (SHARD_DIR, fileName),
            "sha256": digest,
            "size": len(payload),
            "rawSize": rawSize,
            "rows": len(chunk),
        })
    try:
        os.rmdir(tmpDir)
    except OSError:
        pass

    removed = 0
    if not keepOld:
        for path in glob.glob(os.path.join(shardDir, "*.db.gz")):
            if os.path.basename(path) not in used:
                os.remove(path)
                removed += 1

    entries.sort(key=lambda e: e["key"])
    # 分片集合的指纹：App 用它判断「要不要更新」，与整包模式的库 sha 等价
    fingerprint = hashlib.sha256(
        "\n".join("%s %s" % (e["key"], e["sha256"]) for e in entries).encode("utf-8")).hexdigest()
    info = {
        "version": version,
        "sha256": fingerprint,
        "rows": len(rows),
        "keys": counts.get("items", {}).get("keys", 0),
        "shardSize": shardSize,
        "shardCount": len(entries),
        "shardBytes": sum(e["size"] for e in entries),
        "shards": entries,
    }
    print("  物品分片 %d 片，gz 合计 %.1f MB（未压缩 %.1f MB），清理旧片 %d 个"
          % (len(entries), info["shardBytes"] / 1048576.0,
             sum(e["rawSize"] for e in entries) / 1048576.0, removed))
    if oversized:
        print("  [告警] %d 片超过 %.0f MB，部分平台可能拒收：%s"
              % (len(oversized), SHARD_WARN_BYTES / 1048576.0,
                 "，".join("%s %.1fMB" % (n, s / 1048576.0) for n, s in oversized[:5])))
    return info


# ---------------------------------------------------------------- 主流程


def countsOf(itemsPath, fluidsPath, essentiaPath):
    counts = {}
    db = sqlite3.connect(itemsPath)
    try:
        counts["items"] = {
            "rows": db.execute("select count(*) from item_panel").fetchone()[0],
            "keys": db.execute("select count(*) from (select distinct item_name, item_meta "
                               "from item_panel)").fetchone()[0],
        }
    finally:
        db.close()
    for name, path, sql in (("fluids", fluidsPath, "select count(*) from fluid_container"),
                            ("essentia", essentiaPath, "select count(*) from aspect")):
        try:
            c = sqlite3.connect(path)
            try:
                counts[name] = {"rows": c.execute(sql).fetchone()[0]}
            finally:
                c.close()
        except Exception:
            counts[name] = {}
    return counts


def writeManifest(path, manifest):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", default=DEFAULT_ITEMS, help="物品库（默认 AEMobileApp/assets/items.db）")
    ap.add_argument("--fluids", default=DEFAULT_FLUIDS, help="流体库")
    ap.add_argument("--essentia", default=DEFAULT_ESSENTIA, help="源质库")
    ap.add_argument("--out", required=True, help="更新仓库里的输出目录，如 .../ae")
    ap.add_argument("--mode", choices=("single", "sharded", "all"), default="all",
                    help="single 只出整包；sharded 只出散文件；all 两种都出（默认）")
    ap.add_argument("--shard-size", type=int, default=DEFAULT_SHARD_SIZE,
                    help="单片未压缩上限（字节），默认 8MB")
    ap.add_argument("--keep-old", action="store_true", help="保留不再被引用的旧分片")
    ap.add_argument("--version", default=None, help="版本号，默认当天日期 -1")
    ap.add_argument("--note", default="", help="更新说明，展示给 App")
    args = ap.parse_args()

    if not os.path.isfile(args.items):
        print("[中止] 找不到 %s" % args.items)
        sys.exit(1)

    version = args.version or time.strftime("%Y.%m.%d") + "-1"
    outDir = args.out
    os.makedirs(os.path.join(outDir, "icons"), exist_ok=True)

    counts = countsOf(args.items, args.fluids, args.essentia)
    common = {
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "note": args.note,
    }

    print("模式 %s，版本 %s" % (args.mode, version))

    aux = {}
    for name, path in (("fluids", args.fluids), ("essentia", args.essentia)):
        info = packOne(name, path, outDir, version, counts)
        if info:
            aux[name] = info

    singleItems = None
    shardItems = None
    if args.mode in ("single", "all"):
        singleItems = packOne("items", args.items, outDir, version, counts)
    if args.mode in ("sharded", "all"):
        shardItems = buildShards(args.items, outDir, version, counts,
                                 args.shard_size, args.keep_old)

    if shardItems is not None:
        manifest = dict(common)
        manifest["schema"] = 3
        manifest["mode"] = "sharded"
        manifest["items"] = shardItems
        manifest.update(aux)
        writeManifest(os.path.join(outDir, "version.json"), manifest)

    if singleItems is not None:
        single = dict(common)
        single["schema"] = 2
        single["mode"] = "single"
        single["items"] = singleItems
        single.update(aux)
        # 老版本 App 只认 icons 字段
        single["icons"] = singleItems
        target = "version-single.json" if shardItems is not None else "version.json"
        writeManifest(os.path.join(outDir, target), single)

    print("版本     %s" % version)
    for name in ("items", "fluids", "essentia"):
        info = singleItems if name == "items" else aux.get(name)
        if info:
            print("  %-8s %.1f MB → gz %.1f MB  sha256 %s  %s"
                  % (name, info["size"] / 1048576.0, info["gzSize"] / 1048576.0,
                     info["sha256"][:12], info.get("rows", "")))
    if shardItems is not None:
        print("  散文件    %d 片 / gz %.1f MB"
              % (shardItems["shardCount"], shardItems["shardBytes"] / 1048576.0))
    print("产物     %s" % outDir)


if __name__ == "__main__":
    main()
