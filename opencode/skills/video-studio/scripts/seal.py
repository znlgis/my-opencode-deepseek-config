# -*- coding: utf-8 -*-
"""seal.py — 交付前把评审材料冻成一个只读快照，事后能被复验。

为什么要有它
------------
这条产线的交付凭据不是"我说过了"，而是 out/film.mp4 + out/QC-REPORT.md +
work/review/ 里那批评审材料。问题在于它们**散在三处、随时会被下一次运行覆盖**：
重渲一次 film.mp4 变了、QC 报告重写、review 目录被新一版顶掉，于是"上一版交付时
评审看的是什么"再也拼不回来。seal 把当时那一套拷进 work/sealed/ 并写一份
带 sha256 的 MANIFEST.json：以后只要跑 seal.py --verify，就能证明"这份包没被动过"。

它不做的事
----------
不压缩、不转码、不校验视频内容（那是 gates/qatext 的活）。它只回答一个问题：
**这份快照里每个字节，还是封装那一刻的字节吗？**

用法（相对工程目录）
    python <SKILL_DIR>/scripts/seal.py --work work --out out --dest work/sealed
    python <SKILL_DIR>/scripts/seal.py --work work --out out --dest work/sealed --verify

退出码（与仓库其他门禁同口径）
    0 = 一致（--verify 打印 "SEAL OK n files"）
    1 = 校验出差异（逐条列出哪个文件、哪一项不符）
    2 = 包不完整/不存在（还没封、只剩一半、给了错的 --dest），要人先看清再动手

约束：只依赖标准库（fsguard.py 同目录，仅用于删除前守卫）；Python 3.9 可运行。
写盘先在同级临时目录把新快照建完，成功后再整目录原子替换：中途断掉既不留半份
MANIFEST（否则下次 --verify 会基于坏清单做出"文件被改"的误判），也不会丢掉上一版。
contentHash 覆盖文件清单 + 清单元数据（runId/createdAt/fileCount/bytesTotal/dest）：
只改 MANIFEST 不改文件同样会被抓。schema=1 的旧快照仍可 --verify（兼容口径：只验
文件），但会明确提示"元数据没纳入指纹"。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# 2 = contentHash 纳入清单元数据（见 _meta_payload）。schema=1 的旧快照没有
# contentHashAlgo 字段，--verify 走"只验文件"的兼容口径并明确提示，不崩也不静默。
SCHEMA = 2
HASH_ALGO = "files+meta-v2"
MANIFEST = "MANIFEST.json"

# 打包清单：dest 内的相对路径 <- 工程内的来源。
# 为什么手动列而不是按目录整树拷：work/ 里有几百 MB 的中间产物（audio.wav / music.wav /
# segments/），整树拷既慢又会把"这版为什么是这样"的关键证据淹掉。这里只收交付时
# 评审真正会看的那几样，多一样少一样都要显式改这张表。
SEAL_ITEMS = (
    ("film.mp4", ("out", "film.mp4")),
    ("QC-REPORT.md", ("out", "QC-REPORT.md")),
    ("review", ("work", "review")),            # 整目录
    ("film.json", ("", "film.json")),
    ("FACTS.md", ("", "FACTS.md")),             # 可选
    ("design.json", ("work", "design.json")),
    ("gates.json", ("work", "gates.json")),
)

# 缺了这些，这一包就不算"交付凭据"，封装与校验都直接退 2 并点名。
REQUIRED = ("film.mp4", "QC-REPORT.md", "review", "film.json", "design.json", "gates.json")


def _setup_stdio():
    """输出被重定向时切 UTF-8（唯一实现在 stdio_setup，见该模块头注释）。"""
    from stdio_setup import setup_stdio
    setup_stdio()


def _sha256_file(path):
    """流式算 sha256：film.mp4 有几百 MB，一次性 read() 会把内存吃掉。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_out_dir(out):
    """--out 既可能是目录（默认 out）也可能是成片文件路径（make.py 的口径）；两种都收。"""
    if not out:
        return "out"
    p = os.path.abspath(out)
    if os.path.isfile(p):
        return os.path.dirname(p)
    ext = os.path.splitext(p)[1].lower()
    if ext in (".mp4", ".mov", ".webm", ".mkv", ".m4v"):
        # 文件还没生成：它所在目录才是"产出目录"，不要把文件名当目录名。
        return os.path.dirname(p)
    return p


def _iter_sources(work, out_dir, script, facts):
    """把 SEAL_ITEMS 展开成 (dst_rel, src_path) 列表；目录项递归展开成逐文件。

    目录项（review/）必须逐文件记账而不是"整目录一个哈希"：这样 --verify 才能
    指出到底是哪张帧图被换了，而不是只报一句"目录不一致"。
    """
    root = os.getcwd()
    rows = []
    for dst_rel, (src_dir, src_name) in SEAL_ITEMS:
        base = {"": root, "out": out_dir, "work": work}.get(src_dir, root)
        if dst_rel == "film.json" and script:
            src = os.path.abspath(script)
        elif dst_rel == "FACTS.md" and facts:
            src = os.path.abspath(facts)
        else:
            src = os.path.join(base, src_name)
        if os.path.isdir(src):
            for cur, _dirs, names in os.walk(src):
                for name in sorted(names):
                    full = os.path.join(cur, name)
                    rel = os.path.relpath(full, src).replace(os.sep, "/")
                    rows.append((dst_rel + "/" + rel, full))
        elif os.path.isfile(src):
            rows.append((dst_rel, src))
    return rows


def _norm_dest(path):
    """dest 的规范化形式：分隔符统一成 /、去掉末尾分隔符，不解析成绝对路径。

    为什么不写 os.path.abspath/realpath：快照会被整体拷到别的机器（甚至别的操作系统）
    上复验，绝对路径在那里必然不同。这里只做"跨平台写法归一"；改 MANIFEST 里的 dest
    仍会改变这串字符，照样被 --verify 抓到，而搬动快照不会误报。
    """
    return str(path or "").replace("\\", "/").rstrip("/")


def _as_int(value):
    """把清单里的整数字段转 int；坏值按 0 参与哈希（不抛异常）。

    为什么防御到这里：--verify 面对的是可能被手工编辑过的 JSON，"fileCount": "abc"
    这种值不该让校验器崩在 traceback 上——算成一个不可能的取值、判成指纹不符才是
    可读的结论。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _meta_payload(manifest_like):
    """被 contentHash 覆盖的清单元数据，序列化成一个稳定字符串。

    为什么要把元数据也盖进来：contentHash 以前只算 dst|sha256|bytes，于是把
    MANIFEST.json 的 runId 从真值改成 FORGED-RUN，--verify 照样打印 SEAL OK——
    "这份包属于哪次运行、什么时候封的、封了几个文件、封到哪"全是可随意篡改的摆设。
    字段用 .get 取：旧清单可能没有这些键，缺失按空串/0 参与，不会 KeyError。
    """
    return json.dumps({
        "runId": str(manifest_like.get("runId") or ""),
        "createdAt": str(manifest_like.get("createdAt") or ""),
        "fileCount": _as_int(manifest_like.get("fileCount")),
        "bytesTotal": _as_int(manifest_like.get("bytesTotal")),
        "dest": _norm_dest(manifest_like.get("dest")),
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _content_hash(files, meta=None):
    """整包指纹：文件清单（dst|sha256|bytes）+ 清单元数据一起哈希。

    为什么不能只信 MANIFEST 里逐文件的 sha256：清单本身也可能被改（有人手工编辑、
    或拷到别处时被工具重排）。contentHash 是"清单 + 内容"的一把总钥匙，抄送/备份时
    比一长串文件哈希更好核对。
    meta=None 时退回 schema=1 的老口径（只盖文件）：那是**旧快照复验**的兼容路径，
    新封装一律传 _meta_payload()，否则清单元数据被改也看不出来。
    """
    h = hashlib.sha256()
    if meta is not None:
        h.update(("META|%s\n" % meta).encode("utf-8"))
    for row in sorted(files, key=lambda r: r["dst"]):
        h.update(("%s|%s|%d\n" % (row["dst"], row["sha256"], int(row["bytes"]))).encode("utf-8"))
    return h.hexdigest()[:16]


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def _run_meta(work):
    """(运行编号, 渲染内容指纹)：都取 gates.json（那是这一版的门禁账本）；没有就留空。"""
    g = _load_json(os.path.join(work, "gates.json"), default=None)
    if isinstance(g, dict):
        return str(g.get("runId") or ""), str(g.get("contentHash") or "")
    return "", ""


def _missing_required(work, out_dir, script, facts):
    """返回缺项名字列表：封装前先一次性点清楚，别拷到一半才发现少东西。"""
    found = set()
    for dst_rel, _src in _iter_sources(work, out_dir, script, facts):
        found.add(dst_rel.split("/", 1)[0])
    return [name for name in REQUIRED if name not in found]


# ---------------------------------------------------------------- dest 安全守卫
def _norm_abs(path):
    """绝对路径规范化（跟随符号链接、Windows 归一大小写）：同一/祖先判定用。"""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _is_same_or_ancestor(candidate, target):
    """candidate 是否等于 target，或是 target 的祖先目录。

    即"rm -rf candidate 会不会波及 target"。fsguard.same_file 只答"是不是同一个文件"，
    答不了这一问；--force 把整个目录换掉时，这一问才是真正要命的那一问。
    """
    c = _norm_abs(candidate).rstrip(os.sep) or os.sep
    t = _norm_abs(target)
    if c == t:
        return True
    return t.startswith(c + os.sep)


def _guard_dest(dest, protected):
    """换目录/清空前的守卫：dest 绝不能罩住被封的源材料。返回 ""=放行，否则拒绝理由。

    复用 fsguard.same_file（samefile / (dev,ino) / normcase 三档判等），再补祖先关系。
    判不了（same_file 返回 None）也拒绝：唯一错误方向是"多拦一次让用户换 --dest"，
    而放过去的代价是被封的源材料被 rmtree 掉（--force 实测能把 work 目录本身删干净）。
    """
    import fsguard as FG  # 同目录模块，只依赖标准库，不破坏 seal 的"纯标准库"约束

    for label, path in protected:
        hit = FG.same_file(dest, path)
        if hit is None:
            return "无法判定 --dest 与%s是否同一文件（stat 失败：权限或路径非法）" % label
        if hit:
            return "--dest 就是%s（%s）" % (label, path)
        if _is_same_or_ancestor(dest, path):
            return "--dest 罩住了%s（%s 在它下面）" % (label, path)
    return ""


def _swap_dir(tmp, dest):
    """把建好的 tmp 整目录原子替换到 dest；换不上去就把上一版原样还回来。

    为什么不在 dest 上原地重建：--force 以前直接 shutil.rmtree(dest)，拷到一半失败就
    只剩半份且上一版已经没了。改成"同级 tmp 建完再整目录换名"，任意时刻 dest 要么是
    完整旧版、要么是完整新版。Windows 上 os.replace 不能把目录覆盖到非空目录，所以旧版
    先改名让路（dest -> dest.old），再 tmp -> dest；同卷内换名是原子的。
    """
    backup = dest + ".old"
    if os.path.lexists(backup):
        # 上次中断留下的备份目录：清掉（调用方已用 _guard_dest 校验过它不罩住源材料）。
        # 符号链接/目录联接一律拒绝：rmtree 会顺着链接删到目标里面去，那正是要防的事。
        if os.path.islink(backup) or not os.path.isdir(backup):
            raise OSError("旧版备份路径 %s 不是普通目录（符号链接？），拒绝自动清理" % backup)
        shutil.rmtree(backup)
    swapped = False
    if os.path.lexists(dest):
        os.replace(dest, backup)     # 旧版让路（原子）：此时 dest 不存在，但旧版还在盘上
        swapped = True
    try:
        os.replace(tmp, dest)        # 新版就位（原子）
    except OSError:
        if swapped:
            try:
                os.replace(backup, dest)  # 换不上去就把上一版原样还回来
            except OSError as restore_err:
                raise OSError("新快照换不上、上一版也还原失败：旧版仍在 %s（%s）"
                              % (backup, restore_err)) from restore_err
        raise
    if swapped:
        # 新版已就位；旧版删不掉只是留下垃圾，不该把一次成功的封装判成失败。
        shutil.rmtree(backup, ignore_errors=True)


def cmd_seal(a):
    work = a.work
    out_dir = _resolve_out_dir(a.out)
    missing = _missing_required(work, out_dir, a.script, a.facts)
    if missing:
        print("[seal] 包不完整，缺 %d 项：%s" % (len(missing), "、".join(missing)))
        for name, need in (("film.mp4", "先出片"),
                           ("QC-REPORT.md", "先跑 make.py verify"),
                           ("review", "先跑 make.py verify --review"),
                           ("design.json", "先确认提案（propose.py --confirm）"),
                           ("gates.json", "先跑一次门禁（render.py --stage qa）")):
            if name in missing:
                print("  - %s：%s" % (name, need))
        return 2
    dest = os.path.abspath(a.dest)
    # ---- 1) 换目录之前先定位：dest 不许罩住被封材料、work/out/cwd（--force 会整目录替换）----
    src_rows = _iter_sources(work, out_dir, a.script, a.facts)
    protected = [("work 目录", os.path.abspath(work)),
                 ("产出目录 out", out_dir),
                 ("当前工作目录", os.getcwd())]
    protected += [("被封源文件 %s" % dst_rel, os.path.abspath(src))
                  for dst_rel, src in src_rows]
    reason = _guard_dest(dest, protected)
    if reason:
        print("[seal] 拒绝封装：%s" % reason)
        print("       换个 --dest（默认 work/sealed），别指向工作目录/产出目录本身。")
        return 2
    if os.path.lexists(dest) and not os.path.isdir(dest):
        print("[seal] --dest 已存在但不是目录：%s（快照必须是一个目录）" % dest)
        return 2
    if os.path.isdir(dest) and os.listdir(dest) and not a.force:
        # 已有内容且不是空目录：默认拒绝，避免把上一版快照的残留和新的一版混在一起
        # （混起来 --verify 会出现"清单里没有的文件"这类说不清的差异）。
        # 确实是重新封装就加 --force：新快照先在同级 tmp 建好，成功后再整目录原子替换，
        # 中途失败不会丢上一版。
        print("[seal] %s 已存在且非空；重新封装加 --force（会用新快照原子替换该目录）" % dest)
        return 2
    # ---- 2) 先在同级临时目录把新快照建完整，最后整目录换上去 ----
    tmp = dest + ".tmp"
    reason = _guard_dest(tmp, protected + [("目标快照目录 --dest", dest),
                                           ("旧版备份目录", dest + ".old")])
    if reason:
        print("[seal] 拒绝封装：临时目录不安全——%s" % reason)
        return 2
    if os.path.lexists(tmp):
        # 同名 tmp 只可能是上次中断留下的（正常流程末尾会被换走）；删除前已过上面的守卫。
        # 但符号链接/普通文件不接受：rmtree 顺着链接删会毁掉别处的东西。
        if os.path.islink(tmp) or not os.path.isdir(tmp):
            print("[seal] 临时路径 %s 已存在且不是普通目录（符号链接/文件），先手动清掉" % tmp)
            return 2
        shutil.rmtree(tmp)
    os.makedirs(tmp)

    rows, total = [], 0
    t0 = time.time()
    try:
        for dst_rel, src in src_rows:
            dst = os.path.join(tmp, dst_rel.replace("/", os.sep))
            parent = os.path.dirname(dst)
            if parent:
                os.makedirs(parent, exist_ok=True)
            shutil.copy2(src, dst)      # copy2 保 mtime：快照要能回答"这是哪一刻的文件"
            st = os.stat(src)
            rows.append({"src": os.path.relpath(os.path.abspath(src),
                                                os.path.abspath(os.getcwd())),
                         "dst": dst_rel, "bytes": int(st.st_size),
                         "sha256": _sha256_file(dst), "mtime": round(float(st.st_mtime), 3)})
            total += int(st.st_size)
        run_id, src_hash = _run_meta(work)
        manifest = {"schema": SCHEMA,
                    "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "contentHashAlgo": HASH_ALGO,
                    "runId": run_id,
                    # 封存时的**渲染内容指纹**（gates.json 的 contentHash）：只用于
                    # --verify 判断"这份快照还是不是当前这一版"，不参与包指纹计算
                    # （不塞进 _meta_payload：那会改掉所有既有 schema=2 快照的复算口径）。
                    "sourceContentHash": src_hash,
                    "fileCount": len(rows),
                    "bytesTotal": total,
                    "dest": dest,
                    "files": rows}
        # contentHash 最后补：它要把上面这几项元数据与文件清单一起盖进来（不能自引用）。
        manifest["contentHash"] = _content_hash(rows, _meta_payload(manifest))
        manifest_path = os.path.join(tmp, MANIFEST)
        # tmp + replace：写到一半被杀掉时，tmp 里要么没有 MANIFEST、要么是完整的一份，
        # 不会留下一个半截 JSON 让下次 --verify 判成"清单坏了"。
        part = manifest_path + ".part-%d" % os.getpid()
        with open(part, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.replace(part, manifest_path)
        _swap_dir(tmp, dest)
    except OSError:
        # 拷贝/落盘/换名中途失败：清掉半成品 tmp（dest 没被碰过，上一版仍在原处）。
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    print("[seal] 已封装 %d 个文件 / %.1f MB -> %s" % (len(rows), total / 1048576.0, dest))
    print("  contentHash=%s  runId=%s  用时 %.1fs"
          % (manifest["contentHash"], manifest["runId"] or "-", time.time() - t0))
    print("  清单：%s" % os.path.join(dest, MANIFEST))
    print("  复核：python <SKILL_DIR>/scripts/seal.py --work %s --out %s --dest %s --verify"
          % (work, a.out, a.dest))
    return 0


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _stale_reason(manifest, work, out_dir):
    """快照与当前交付是否对得上：对不上返回原因串，对得上返回 ""。

    与 contentHash 的区别（别混）：
      * MANIFEST.contentHash = **包指纹**（包内文件 + 清单元数据），回答"包有没有被动过"；
      * work/gates.json 的 contentHash = **本次渲染的内容指纹**，回答"这是哪一版素材渲的"。
    两者同名不同义，所以这里读 gates.json 的 runId / contentHash 做对照，
    而不是拿 MANIFEST 的 contentHash 去跟 QC 报告比——那会得出"永远不一致"的假告警。
    """
    gates = _read_json(os.path.join(work, "gates.json"))
    if not isinstance(gates, dict):
        return ""
    want_run = str(gates.get("runId") or "")
    got_run = str(manifest.get("runId") or "")
    # 两边都非空才比：空串是"这份快照/这份账本没有该字段"，不是"值不同"。
    # 真值是"一边有一边没有"这种半残状态也要报——那说明封存与账本不是同一次运行。
    if bool(want_run) != bool(got_run):
        return "runId 一边有一边没有（封存=%r，账本=%r）：不是同一次运行" % (got_run, want_run)
    if want_run and got_run and want_run != got_run:
        return "封存时 runId=%s，当前 work/gates.json 是 %s" % (got_run, want_run)
    want_hash = str(gates.get("contentHash") or "")
    got_hash = str(manifest.get("sourceContentHash") or "")
    if bool(want_hash) != bool(got_hash) and want_hash:
        return "封存时没有 contentHash，当前账本是 %s：快照早于本次出片" % want_hash
    if want_hash and got_hash and want_hash != got_hash:
        return "封存时内容指纹=%s，当前是 %s" % (got_hash, want_hash)
    return ""


def cmd_verify(a):
    dest = os.path.abspath(a.dest)
    path = os.path.join(dest, MANIFEST)
    if not os.path.isdir(dest):
        print("[verify] 目录不存在：%s（还没封装过？）" % dest)
        return 2
    if not os.path.isfile(path):
        print("[verify] %s 里没有 %s：不是一份封装快照（或封装没跑完）" % (dest, MANIFEST))
        return 2
    manifest = _load_json(path, default=None)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        print("[verify] %s 不是合法清单（JSON 坏了或结构不对）" % path)
        return 2
    diffs = []
    for row in manifest["files"]:
        dst_rel = str(row.get("dst") or "")
        full = os.path.join(dest, dst_rel.replace("/", os.sep))
        if not os.path.isfile(full):
            diffs.append("%s：文件不见了" % dst_rel)
            continue
        actual_bytes = os.path.getsize(full)
        if actual_bytes != int(row.get("bytes") or 0):
            diffs.append("%s：大小 %d != 清单 %s" % (dst_rel, actual_bytes, row.get("bytes")))
            continue
        actual = _sha256_file(full)
        if actual != str(row.get("sha256") or ""):
            diffs.append("%s：sha256 %s != 清单 %s"
                         % (dst_rel, actual[:16], str(row.get("sha256"))[:16]))
    # 清单之外多出来的文件不算"内容被改"（评审时可以往包里放笔记），但必须报出来，
    # 否则 --dest 误指到已有工作目录时，会得到一句莫名其妙的 "SEAL OK"。
    listed = {str(r.get("dst") or "") for r in manifest["files"]}
    extra = []
    for cur, _dirs, names in os.walk(dest):
        for name in sorted(names):
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, dest).replace(os.sep, "/")
            if rel != MANIFEST and rel not in listed:
                extra.append(rel)
    if diffs:
        print("[verify] 校验失败：%d 处与清单不符" % len(diffs))
        for line in diffs[:20]:
            print("  - " + line)
        if len(diffs) > 20:
            print("  ...另有 %d 处" % (len(diffs) - 20))
        return 1
    # 逐文件都过了，再复核一次整包指纹：它把"清单顺序/内容"以及清单元数据
    # （runId/createdAt/fileCount/bytesTotal/dest）都纳入计算，能发现"文件都对，但
    # MANIFEST 本身被编辑过"这一档（旧版只盖文件，改 runId 会静默通过）。
    # 旧快照只认 schema<2（那时根本没有 contentHashAlgo 字段）。反过来，schema>=2 却
    # 缺/改 contentHashAlgo 不是"旧快照"，而是清单被改坏或来自不认识的版本——
    # 若按 legacy 放行，改指纹的人只要删掉这一行就能绕过元数据校验。
    try:
        schema_no = int(manifest.get("schema"))
    except (TypeError, ValueError):
        schema_no = 0
    algo = str(manifest.get("contentHashAlgo") or "")
    legacy = schema_no < SCHEMA
    if not legacy and algo != HASH_ALGO:
        print("[verify] %s 的 schema=%s 但 contentHashAlgo=%r（期望 %r）：清单结构不认识或被改过；"
              "重跑封装或人工核对，本次不判通过" % (path, manifest.get("schema"), algo, HASH_ALGO))
        return 2
    if legacy:
        # 兼容口径：schema=1 的旧快照没有元数据指纹，只能按老算法复算文件部分。
        got = _content_hash(manifest["files"])
    else:
        got = _content_hash(manifest["files"], _meta_payload(manifest))
    if got != str(manifest.get("contentHash") or ""):
        print("[verify] 校验失败：逐文件都对，但 contentHash 与清单记录不一致"
              "（MANIFEST.json 被编辑过？）")
        return 1
    print("SEAL OK %d files" % len(manifest["files"]))
    print("  包指纹 packageHash=%s  runId=%s  封装于 %s"
          % (manifest.get("contentHash"), manifest.get("runId") or "-",
             manifest.get("createdAt") or "-"))
    # ---- 快照是否仍对应当前交付（与"包有没有被动过"是两件事）----
    # 事故（2026-12-08 会话）：重新出片后旧封存包仍打印 SEAL OK，因为 verify 只验包内
    # 一致性；交付时必须人工比对 runId 才发现包里是上一版成片。这里读 work/gates.json
    # 对照，过期只**告警**不改判定（旧包本身没坏），但绝不再让"OK"被当成"可交付"。
    stale = _stale_reason(manifest, a.work, a.out)
    if stale:
        print("  [WARN] 快照已过期：%s" % stale)
        print("         重新封装：seal.py --work %s --out %s --dest %s --force"
              % (a.work, a.out, a.dest))
    if legacy:
        # 旧快照不判失败（向后兼容），但必须把"没验什么"说清楚，否则又是一次假绿。
        print("  注意：这是 schema<2 的旧快照（无 contentHashAlgo）：contentHash 只覆盖文件，"
              "runId/createdAt/fileCount/bytesTotal/dest 未纳入指纹（改了也验不出来）。"
              "重新封装（--force）后即覆盖元数据；本次结果按兼容口径给出。")
    if extra:
        print("  注意：清单外还有 %d 个文件（不影响本次判定）：%s"
              % (len(extra), "、".join(extra[:8])))
    return 0


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="交付前冻结评审材料（film.mp4 / QC 报告 / review / design / gates），"
                    "写带 sha256 的 MANIFEST.json，事后可 --verify")
    ap.add_argument("--work", default="work", help="中间产物目录（默认 work）")
    ap.add_argument("--out", default="out",
                    help="产出目录（默认 out；也接受 out/film.mp4 这种文件路径）")
    ap.add_argument("--dest", default=os.path.join("work", "sealed"),
                    help="快照目录（默认 work/sealed；不得指向 work/out/cwd 本身或其祖先）")
    ap.add_argument("--script", default="film.json", help="剧本路径（默认 film.json）")
    ap.add_argument("--facts", default="FACTS.md", help="事实清单（默认 FACTS.md；不存在不拷）")
    ap.add_argument("--verify", action="store_true", help="只校验已有快照（逐文件比对 sha256/bytes）")
    ap.add_argument("--force", action="store_true",
                    help="dest 已存在时重新封装：新快照先在同级 tmp 建好，成功后原子替换整目录")
    a = ap.parse_args(argv)
    try:
        return cmd_verify(a) if a.verify else cmd_seal(a)
    except OSError as e:
        print("[seal] 文件操作失败：%s" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
