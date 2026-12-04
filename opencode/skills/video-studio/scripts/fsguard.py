# -*- coding: utf-8 -*-
"""fsguard.py — 输出/删除守卫（输出不许覆盖源文件；删除必须三条件都满足）。

为什么需要
----------
本仓库大量"同目录、同名前缀"的产物（work/silent.mp4 与 out/film.mp4、work/mix.wav 与
out/film.mp4）。一旦输出路径等于某个输入，ffmpeg 会先截断再读，成片变 0 字节而返回码
仍是 0；另一边 render.py 曾直接 os.remove() 清分块目录——只要 work 变量算错，删掉的
就是用户自己的素材。这两类事故都**不可恢复**，所以判据必须放在写/删之前，而不是等
出事之后再检查。

三条约定
--------
1. **输出 ≠ 源**：samefile / (st_dev, st_ino) / normcase(abspath) 三档判等。判不了时
   返回 None（不许用 False 假装"不同"），guard_output 对 None 也拒绝——宁可误拦一次，
   不可静默覆盖一份源文件。
2. **删除要三条件**：在允许的 roots 之内、不是 root 本身、没有"正在跑"的标记文件。
   缺一条就拒绝，并把拒的理由写清楚（照着理由能修，而不是一句"拒绝删除"）。
3. **删走回收目录**：trash() 移进 <trash>/<时间戳>-<名字>，不做不可恢复的 rm；跨盘时
   先复制再删源。

CLI::

    python fsguard.py --same a.mp4 b.mp4
    python fsguard.py --guard-out out/film.mp4 work/silent.mp4 work/mix.wav
    python fsguard.py --guard-remove work/segments/seg_001.mp4 --root work
    python fsguard.py --trash work/_part_001.mp4 --trash-dir work/.trash
    python fsguard.py --selftest

退出码：--same/--guard-out/--guard-remove/--trash 都是 0=放行/成功，1=拒绝/判不了，
2=用法错误；--selftest 0=没有 FAIL（SKIP 会单独计数），1=有 FAIL。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time


# ---------------------------------------------------------------- 基础工具
def _setup_stdio():
    """非 tty 时切 UTF-8（与仓库其它脚本同口径；真终端保持用户编码不动）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _abs(path):
    """展开 ~、转绝对路径；空输入返回空串（调用方据此报错，别把 "" 当成当前目录）。"""
    s = str(path or "").strip()
    if not s:
        return ""
    return os.path.abspath(os.path.expanduser(s))


def _normcase(path):
    """规范化的绝对路径：Windows 上归一大小写与分隔符，用于前缀/同名比较。"""
    return os.path.normcase(os.path.abspath(path))


def _is_dangling_link(path):
    """path 本身是符号链接、且链接目标不存在（realpath 对它是静默的，必须自己发现）。"""
    return os.path.islink(path) and not os.path.exists(path)


# ---------------------------------------------------------------- 路径解析
def resolve_existing(path):
    """把 path 解析成"真实绝对路径"：父目录逐级 realpath，且父目录必须真实存在。

    为什么不用 os.path.realpath 一把梭：realpath 对**悬空符号链接**是静默的——它照样
    返回链接指向的那个不存在的路径，调用方拿着一个"看起来合法"的路径去写，最后在别处
    炸，现场离原因很远。这里是写盘/删文件前的最后一道定位，宁可当场抛 ValueError。

    逐级解析指：从最顶层往下，每一段存在就按 realpath 跟随（目录链接、大小写别名都被
    归一），不存在就保留字面名（输出路径尚不存在是常态）。返回值保证：父目录真实存在。

    抛 ValueError 的三种情形：路径为空、路径上有悬空符号链接、父目录不存在（父目录是
    文件也算不存在——那种情况下子路径必然写不进去）。
    """
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("resolve_existing：路径为空")
    ap = _abs(raw)
    if _is_dangling_link(ap):
        raise ValueError("悬空符号链接：%s -> %s（目标不存在）" % (ap, os.readlink(ap)))
    drive, tail = os.path.splitdrive(ap)
    if os.altsep:
        tail = tail.replace(os.altsep, os.sep)
    parts = [p for p in tail.split(os.sep) if p]
    cur = drive + os.sep if drive else os.sep
    for seg in parts:
        nxt = os.path.join(cur, seg)
        if _is_dangling_link(nxt):
            raise ValueError("悬空符号链接：%s -> %s（目标不存在）" % (nxt, os.readlink(nxt)))
        if os.path.exists(nxt):
            cur = os.path.realpath(nxt)
        else:
            cur = nxt
    parent = os.path.dirname(cur)
    if parent and not os.path.isdir(parent):
        raise ValueError("父目录不存在：%s（完整路径 %s；先建目录或检查拼写）" % (parent, cur))
    return cur


def _best_effort_real(path):
    """能解析就解析；父目录都还没有时退回字面绝对路径（guard 用，不因输出目录缺失而炸）。"""
    try:
        return resolve_existing(path)
    except ValueError:
        return _abs(path)


# ---------------------------------------------------------------- 同一文件判定
def same_file(a, b):
    """两个路径是否指向同一文件。返回 True / False；**判不了返回 None**（不许假装 False）。

    判据按可靠性排序：
      1) os.path.samefile：两边都存在时由操作系统直接回答（符号链接、硬链接、短名全归它）；
      2) (st_dev, st_ino)：同设备同 inode 即同一文件，硬链接别名在这里现形；
      3) normcase(abspath) 字符串相等：Windows 上 FAT/网络盘的 st_ino 可能恒为 0，此时只有
         规范化路径能比；它是**弱判据**（不跟链接，只归一大小写与分隔符）。

    为什么允许 None：两条强判据都拿不到结论时（stat 被权限拒绝、路径非法），返回 False
    会让 guard_output 放行一次真正的覆盖。判不了就交回调用方，由它决定是拒还是人工看。
    """
    pa, pb = _abs(a), _abs(b)
    if not pa or not pb:
        return None
    ea, eb = os.path.exists(pa), os.path.exists(pb)
    if not ea and not eb:
        # 两边都不存在：同一路径的两种写法算"同一个待产出文件"；不同路径确实不是同一
        # 文件（文件都还没有，谈不上别名）。判据只有弱的那条，但结论本身是确定的。
        return _normcase(pa) == _normcase(pb)
    if ea != eb:
        return False                    # 一个在一个不在：不可能是同一个文件
    try:
        return bool(os.path.samefile(pa, pb))
    except OSError:
        pass
    try:
        sa, sb = os.stat(pa), os.stat(pb)
    except OSError:
        return None                     # 存在但 stat 不了（权限/IO）：两档判据都不可用
    if sa.st_ino and sb.st_ino:
        return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)
    return _normcase(pa) == _normcase(pb)


def _parent_base(path):
    """(父目录真实路径的 normcase, 文件名)：同一路径的两种写法（软链目录/大小写）靠它归一。"""
    ap = _abs(path)
    return _normcase(os.path.realpath(os.path.dirname(ap))), os.path.basename(ap)


# ---------------------------------------------------------------- 输出守卫
def guard_output(out, *sources):
    """输出路径不得等于任何源文件；违规抛 RuntimeError 并写清两边路径。返回 out。

    两条判据对应两类事故：
      1) 文件系统层面同一文件：同一路径、硬链接、大小写别名、符号链接（same_file 判）；
      2) 父目录解析后相同 + 文件名相同：产物还没生成时（same_file 只能答"不同"），两种
         不同写法仍可能落到同一个待写文件上（例如 out/../out/film.mp4 与 out/film.mp4）。

    判不了（same_file 返回 None）也拒绝：这里唯一的错误方向是"多拦一次"，而放过去的
    代价是源文件被截断——两边的代价不对称。
    """
    o_raw = out
    o = str(out or "").strip()
    if not o:
        raise ValueError("guard_output：输出路径为空（拒绝在不知道写哪的情况下继续）")
    o_real = _best_effort_real(o)
    o_key = None
    for src in sources:
        s = str(src or "").strip()
        if not s:
            continue
        hit = same_file(o_real, s)
        if hit is True:
            raise RuntimeError(
                "输出会覆盖源文件：out=%s / 源=%s 是同一个文件（含硬链接、大小写或符号链接别名）。"
                "请把产物写到 out/ 子目录，或换一个文件名。" % (o, s))
        if hit is None:
            raise RuntimeError(
                "无法判定输出与源是否同一文件（stat 失败，可能是权限或路径非法）：out=%s / 源=%s。"
                "为防止覆盖已拒绝；请修权限/路径后重试，或人工确认两者不同。" % (o, s))
        if o_key is None:
            o_key = _parent_base(o_real)
        if o_key == _parent_base(s):
            raise RuntimeError(
                "输出会覆盖源文件：out=%s 与源=%s 的父目录解析后相同、文件名相同（同一路径的"
                "两种写法）。请换一个输出路径。" % (o, s))
    return o_raw


# ---------------------------------------------------------------- 删除守卫
def _strictly_under(path, root):
    """path 是否**严格**位于 root 之下（realpath 前缀比较；大小写与分隔符已归一）。"""
    p = _normcase(os.path.realpath(_abs(path)))
    r = _normcase(os.path.realpath(_abs(root)))
    if p == r:
        return False                    # 等于 root 本身不算"之下"（由调用方单独报拒）
    sep = os.sep
    r = r.rstrip(sep) or sep
    if not r.endswith(sep):
        r += sep
    return p.startswith(r)


def guard_remove(path, *, roots, active_marker=None):
    """能不能删 path：三条件**同时**满足才 ok=True。返回 dict(ok, reason, path)。

    三条件（少一条都可能删掉不该删的东西）：
      1) path 在 roots 之内（realpath 前缀；Windows 大小写、分隔符差异都归一）；
      2) path 不是 roots 本身（roots 是允许范围，不是清理对象）；
      3) active_marker 不存在（存在 = 渲染/编码正在跑，删中间件等于毁掉这一炉）。
    这个函数**只看不删**：执行交给 trash() 或调用方，便于先 dry-run 打印清单。
    """
    p = str(path or "").strip()
    if not p:
        return {"ok": False, "reason": "路径为空", "path": ""}
    ap = _abs(p)
    if not os.path.lexists(ap):
        return {"ok": False, "reason": "路径不存在：%s" % ap, "path": ap}
    root_list = [str(r) for r in (roots or []) if str(r or "").strip()]
    if not root_list:
        return {"ok": False, "reason": "没有给 roots：不知道哪片目录允许删，一律拒绝", "path": ap}
    real_p = os.path.realpath(ap)
    norm_p = _normcase(real_p)
    for root in root_list:
        root_real = os.path.realpath(_abs(root))
        if norm_p == _normcase(root_real):
            return {"ok": False,
                    "reason": "拒绝删除根目录本身：%s（roots 是允许范围，不是清理对象）" % real_p,
                    "path": ap}
    if not any(_strictly_under(ap, root) for root in root_list):
        return {"ok": False,
                "reason": "不在允许删除的目录内：%s（允许：%s）"
                          % (real_p, " / ".join(os.path.realpath(_abs(r)) for r in root_list)),
                "path": ap}
    if active_marker:
        marker = str(active_marker)
        if os.path.lexists(marker):
            return {"ok": False,
                    "reason": "渲染中：存在标记 %s，等渲染结束再清理（确认是残留就先手动删掉该标记）"
                              % marker,
                    "path": ap}
    return {"ok": True, "reason": "", "path": ap}


# ---------------------------------------------------------------- 回收目录
def trash(path, *, roots, trash_dir, active_marker=None):
    """把 path 移进回收目录 <trash_dir>/<时间戳>-<basename>，返回新路径。

    为什么默认不直接删：只要判断有一次算错，rm 就不可恢复；移进回收目录后还能捞回来。
    移动前先跑 guard_remove 的三条件；os.replace 跨不了盘（Windows 上 C: -> D: 必失败），
    失败时退回"复制成功再删源"——顺序不能反，反了就是"源删了、目标没过去"。
    """
    chk = guard_remove(path, roots=roots, active_marker=active_marker)
    if not chk["ok"]:
        raise RuntimeError("拒绝移入回收目录：%s" % chk["reason"])
    src = _abs(path)
    tdir = _abs(trash_dir)
    if not tdir:
        raise RuntimeError("trash_dir 为空：回收目录必须显式给出")
    if _normcase(tdir) == _normcase(src) or _strictly_under(tdir, src):
        raise RuntimeError("回收目录不能是待回收对象本身或它的子目录：trash_dir=%s / path=%s"
                           % (tdir, src))
    try:
        os.makedirs(tdir, exist_ok=True)
    except OSError as e:
        raise RuntimeError("回收目录建不出来：%s（%s）" % (tdir, e)) from e
    base = os.path.basename(src.rstrip("\\/")) or "item"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(tdir, "%s-%s" % (stamp, base))
    n = 1
    while os.path.lexists(dest):
        dest = os.path.join(tdir, "%s-%d-%s" % (stamp, n, base))
        n += 1
    try:
        os.replace(src, dest)
    except OSError as move_err:
        try:
            if os.path.islink(src) or os.path.isfile(src):
                shutil.copy2(src, dest, follow_symlinks=False)
                os.remove(src)
            else:
                shutil.copytree(src, dest)
                shutil.rmtree(src)
        except OSError as copy_err:
            raise RuntimeError("跨盘搬运失败：%s -> %s（改名失败：%s；复制失败：%s）"
                               % (src, dest, move_err, copy_err)) from copy_err
    return dest


# ---------------------------------------------------------------- 自测
def _selftest():
    """内置回归：8 类真实事故各一条；链接类用例在本机不支持时记 SKIP 并说明，绝不算 PASS。"""
    import tempfile

    stats = {"PASS": 0, "SKIP": 0, "FAIL": 0}

    def t_same_rejected():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            src = os.path.join(d, "silent.mp4")
            with open(src, "wb") as fh:
                fh.write(b"src")
            try:
                guard_output(src, src)
            except RuntimeError as e:
                return "PASS", "同一路径被拒：%s" % str(e)[:60]
            raise AssertionError("out == 源时 guard_output 没有拒绝")

    def t_different_allowed():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            src = os.path.join(d, "silent.mp4")
            out = os.path.join(d, "film.mp4")
            with open(src, "wb") as fh:
                fh.write(b"src")
            got = guard_output(out, src)
            assert got == out, "不同文件应放行并原样返回 out"
            new_out = os.path.join(d, "new.mp4")     # 输出尚不存在也要放行（正常出片形态）
            guard_output(new_out, src)
            return "PASS", "不同文件放行（含 out 尚不存在）"

    def t_hardlink_rejected():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            src = os.path.join(d, "silent.mp4")
            alias = os.path.join(d, "alias.mp4")
            with open(src, "wb") as fh:
                fh.write(b"src")
            try:
                os.link(src, alias)
            except (OSError, NotImplementedError) as e:
                return "SKIP", "本机文件系统不支持硬链接（%s），这条**没执行**" % e
            try:
                guard_output(alias, src)
            except RuntimeError:
                return "PASS", "硬链接别名被判同一文件并拒绝"
            raise AssertionError("硬链接别名没有被拒绝（samefile/inode 判据失效）")

    def t_resolve_realpath():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            seg = os.path.join(d, "work", "segments")
            os.makedirs(seg)
            target = os.path.join(seg, "a.mp4")
            with open(target, "wb") as fh:
                fh.write(b"x")
            messy = os.path.join(d, "work", "segments", ".", "..", "segments", "a.mp4")
            got = resolve_existing(messy)
            want = os.path.realpath(target)
            assert os.path.normcase(got) == os.path.normcase(want), "解析结果 %r != %r" % (got, want)
            future = resolve_existing(os.path.join(seg, "not-yet.mp4"))
            assert os.path.isdir(os.path.dirname(future)), "尚不存在的输出路径应解析出真实父目录"
            return "PASS", "多重 . / .. 归一为 %s" % got

    def t_dangling_link():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            link = os.path.join(d, "dangling.mp4")
            try:
                os.symlink(os.path.join(d, "no-such-target.mp4"), link)
            except (OSError, NotImplementedError) as e:
                return "SKIP", "本机不允许建符号链接（%s），这条**没执行**" % e
            try:
                resolve_existing(link)
            except ValueError as e:
                return "PASS", "悬空链接抛 ValueError：%s" % str(e)[:60]
            raise AssertionError("悬空符号链接没有抛 ValueError（会被当成合法路径）")

    def t_remove_scope():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            root = os.path.join(d, "work")
            seg = os.path.join(root, "segments")
            os.makedirs(seg)
            inside = os.path.join(seg, "seg_001.mp4")
            with open(inside, "wb") as fh:
                fh.write(b"x")
            chk = guard_remove(inside, roots=[root])
            assert chk["ok"] is True, "根目录内的文件应允许删除，实际：%r" % chk
            outside = os.path.join(d, "user-material.mp4")
            with open(outside, "wb") as fh:
                fh.write(b"x")
            chk = guard_remove(outside, roots=[root])
            assert chk["ok"] is False and "不在允许" in chk["reason"], chk
            return "PASS", "根内允许、根外拒绝（%s）" % chk["reason"][:50]

    def t_remove_root_itself():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            root = os.path.join(d, "work")
            os.makedirs(root)
            chk = guard_remove(root, roots=[root])
            assert chk["ok"] is False and "根目录本身" in chk["reason"], chk
            return "PASS", "删 roots 自身被拒：%s" % chk["reason"][:60]

    def t_active_marker():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            root = os.path.join(d, "work")
            os.makedirs(root)
            tmp_file = os.path.join(root, "_part_001.mp4")
            with open(tmp_file, "wb") as fh:
                fh.write(b"x")
            marker = os.path.join(root, ".rendering")
            with open(marker, "wb") as fh:
                fh.write(b"1")
            chk = guard_remove(tmp_file, roots=[root], active_marker=marker)
            assert chk["ok"] is False and "渲染中" in chk["reason"], chk
            return "PASS", "运行中标记拒绝删除：%s" % chk["reason"][:60]

    def t_trash_ok():
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            root = os.path.join(d, "work")
            os.makedirs(root)
            src = os.path.join(root, "_part_001.mp4")
            with open(src, "wb") as fh:
                fh.write(b"payload")
            trash_dir = os.path.join(root, ".trash")
            dest = trash(src, roots=[root], trash_dir=trash_dir)
            assert not os.path.exists(src), "源文件应消失：%s" % src
            assert os.path.isfile(dest), "回收后的文件应存在：%s" % dest
            with open(dest, "rb") as fh:
                assert fh.read() == b"payload", "内容应保持一致"
            assert os.path.basename(dest).endswith("_part_001.mp4"), "回收文件名应保留原名"
            return "PASS", "已移入 %s" % dest

    def t_same_none():
        assert same_file("", "x.mp4") is None, "空路径无法判定，必须返回 None"
        with tempfile.TemporaryDirectory(prefix="fsguard-t-") as d:
            a = os.path.join(d, "a.mp4")
            b = os.path.join(d, "b.mp4")
            assert same_file(a, b) is False, "两个都不存在的不同路径不是同一文件"
            with open(a, "wb") as fh:
                fh.write(b"x")
            assert same_file(a, b) is False, "一个在一个不在：不是同一文件"
            assert same_file(a, a) is True, "同一路径必须判 True"
        return "PASS", "判不了才 None；一个在一个不在判 False（不撒谎）"

    cases = [
        ("输出覆盖源被拒", t_same_rejected),
        ("不同文件放行", t_different_allowed),
        ("硬链接别名被拒", t_hardlink_rejected),
        ("resolve_existing 解析真实路径", t_resolve_realpath),
        ("悬空符号链接抛 ValueError", t_dangling_link),
        ("删除越界被拒", t_remove_scope),
        ("删 roots 自身被拒", t_remove_root_itself),
        ("active_marker 拒绝删除", t_active_marker),
        ("trash 成功且源消失", t_trash_ok),
        ("same_file 判不了返回 None", t_same_none),
    ]
    for name, fn in cases:
        try:
            verdict, detail = fn()
        except AssertionError as e:
            verdict, detail = "FAIL", str(e)
        except Exception as e:                              # noqa: BLE001
            verdict, detail = "FAIL", "%s: %s" % (type(e).__name__, e)
        stats[verdict] += 1
        print("[%s] %s：%s" % (verdict, name, detail))
    print("-" * 72)
    print("fsguard selftest：PASS %d / SKIP %d / FAIL %d（共 %d 条；SKIP = 这条没执行，不算通过）"
          % (stats["PASS"], stats["SKIP"], stats["FAIL"], len(cases)))
    return 0 if stats["FAIL"] == 0 else 1


# ---------------------------------------------------------------- CLI
def _build_parser():
    ap = argparse.ArgumentParser(
        description="输出/删除守卫：输出不许覆盖源；删除要三条件（roots 内、非 root 本身、无运行标记）都满足")
    ap.add_argument("--same", nargs=2, metavar=("A", "B"), help="判两个路径是否同一文件")
    ap.add_argument("--guard-out", nargs="+", default=[], metavar="PATH",
                    help="第一个是输出，其余是源；冲突即拒绝")
    ap.add_argument("--guard-remove", default="", metavar="PATH", help="检查这个路径能不能删（只看不删）")
    ap.add_argument("--root", action="append", default=[], metavar="DIR",
                    help="允许删除的根目录（可重复；--guard-remove / --trash 必填）")
    ap.add_argument("--active-marker", default="", metavar="FILE",
                    help="运行中标记文件；存在即拒绝删除（例如 work/.rendering）")
    ap.add_argument("--trash", default="", metavar="PATH", help="把该路径移入回收目录")
    ap.add_argument("--trash-dir", default="", metavar="DIR", help="回收目录（--trash 必填）")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网、<3 秒）")
    return ap


def main(argv=None):
    _setup_stdio()
    ap = _build_parser()
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    actions = [bool(a.same), bool(a.guard_out), bool(a.guard_remove), bool(a.trash)]
    if sum(actions) == 0:
        ap.print_help()
        return 2
    if sum(actions) > 1:
        ap.error("一次只能做一个动作（--same / --guard-out / --guard-remove / --trash 选一个）")
    if a.same:
        got = same_file(a.same[0], a.same[1])
        if got is True:
            print("同一文件：%s == %s" % (a.same[0], a.same[1]))
            return 0
        if got is False:
            print("不同文件：%s != %s" % (a.same[0], a.same[1]))
            return 1
        print("判不了（stat 失败或路径非法）：%s vs %s" % (a.same[0], a.same[1]))
        return 1
    if a.guard_out:
        if len(a.guard_out) < 2:
            ap.error("--guard-out 至少两个参数：<输出> <源> [源...]")
        try:
            guard_output(a.guard_out[0], *a.guard_out[1:])
        except (RuntimeError, ValueError) as e:
            print("拒绝：%s" % e)
            return 1
        print("允许：输出与 %d 个源都不是同一个文件" % (len(a.guard_out) - 1))
        return 0
    if a.guard_remove:
        if not a.root:
            ap.error("--guard-remove 需要 --root <允许删除的根目录>")
        chk = guard_remove(a.guard_remove, roots=a.root, active_marker=a.active_marker or None)
        print("允许删除：%s" % chk["path"] if chk["ok"] else "拒绝：%s" % chk["reason"])
        return 0 if chk["ok"] else 1
    if not a.trash_dir:
        ap.error("--trash 需要 --trash-dir <回收目录>")
    if not a.root:
        ap.error("--trash 需要 --root <允许删除的根目录>")
    try:
        dest = trash(a.trash, roots=a.root, trash_dir=a.trash_dir,
                     active_marker=a.active_marker or None)
    except (RuntimeError, ValueError) as e:
        print("拒绝：%s" % e)
        return 1
    print("已移入：%s" % dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
