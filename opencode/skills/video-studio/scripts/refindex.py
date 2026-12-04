#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""refindex.py — references 索引自检：标题 / 摘要 / 重号 / 坏链 / 孤儿 / 过期死数字。

为什么需要它
------------
SKILL.md 只保留常驻铁律，其余说明都下沉到 references/。这份"材料库 + 目录表"的结构
有三个只在文档层才会出现的腐烂方式，而它们都不会让任何脚本报错，只会让下一轮 Agent
读到错的中文：

  * **没标题 / 没摘要**：按需加载时 Agent 只能靠开头一句判断"这篇要不要读"。
    缺 H1 或开头一句话（<= 60 字）就失去这个判断依据，等于让人硬着头皮读全文。
  * **重号**：二级标题 1. 出现两次时，正文里的"见第 1 节"就变成歧义引用；
    附录里迁入旧正文属于有意保留旧编号，所以只统计**第一个"## 附"之前**的编号。
  * **坏链 / 孤儿**：链接指向不存在的文件只是死链；反过来，"存在但没有任何一篇
    SKILL.md / reference 指向它"的文件更隐蔽——它永远不会被读到，却一直占着仓库。
  * **过期死数字**：文件比 SKILL.md 旧、正文里还写着 "自检 129 条" 这类被
    selfcheck.CASES 实时条数取代的历史总数。数字写错不会让片子出问题，但会让
    "我查过了"这类说法贬值（CHANGELOG 里记着两次真实的编号表落后事故）。

本模块只读文件、不联网、不 import 任何第三方库；check() / inventory() 是给别的脚本
（含文档体检类脚本）复用的纯函数，CLI 只是薄壳。

用法
----
    python refindex.py --check                 # 有 error 时退出码 1
    python refindex.py --inventory             # 人读清单
    python refindex.py --inventory --json      # 机读清单（stdout 只有 JSON）
    python refindex.py --selftest              # 临时目录造好/坏两套 references 断言

退出码
------
    0  通过（--check 无 error；warn 不算失败）
    1  --check 有 error，或 --selftest 有 FAIL
    2  用法 / 路径错误（技能目录不存在）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# 三反引号围栏（直接写进源码会干扰 Markdown 工具链，这里用字符拼出来）。
FENCE_TICKS = chr(96) * 3

# 摘要上限：一句话摘要超过 60 字就不再是"一眼能判断要不要读"的索引行了。
SUMMARY_MAX_CHARS = 60

# 被 CASES 实时条数取代的旧总数。只认**总数句式**（"N 条断言 / N 条全绿 / 自检 N 条"）：
# 正文里的"75 条主张""第 108 条"这类无关计数不能误伤（第一版把这些也当成死数字，
# 一次就误报 4 处）。数字取 CHANGELOG 里真实发布过的历史总数。
DEAD_NUMBER_PATTERNS = (
    r"(?<![\d第/])(?:129|125|124|121|116|110|108|105|100|97|92|85|82|81|79|77|76|75|74|72|70|69)"
    r"\s*条(?=全绿|断言|回归护栏|针对真实缺陷|，\s*不联网)",
    r"自检\s*(?:129|125|124|121|116|110|108|105|100|97|92|85|82|81|79|77|76|75|74|72|70|69)\s*条",
)
DEAD_NUMBER_RE = tuple(re.compile(p) for p in DEAD_NUMBER_PATTERNS)

# 孤儿白名单：确实不需要被任何目录表点名的文件（目前没有；保留接口，评论里写清理由）。
ORPHAN_ALLOWLIST = frozenset()

# 首个 "## 附" 之后的章节属于旧正文迁入，有意保留旧编号，不参与重号统计。
APPENDIX_RE = re.compile(r"^##\s*附")
NUMBERED_H2_RE = re.compile(r"^##\s+(\d{1,3})\.(?=\s|$)")

_LINK_RE = re.compile(r"!?\[([^\]]*)\]\(([^)\s]+)\)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _setup_stdio():
    """非 tty（管道 / 日志 / CI）时把 stdout/stderr 切到 UTF-8。

    与 precheck.py 同口径：真控制台（isatty=True）保持系统编码，交互运行时中文照样正常；
    这里不 import stdio_setup 而是照抄那段循环，是为了让本模块被单独拷走也能跑
    （--selftest 也要求纯标准库、不依赖同目录的第二个文件）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None or stream.isatty():
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                      # noqa: BLE001
            # 老 Python / 被替换过的流 / 已关闭的流：不致命，保持原样。
            pass


def _row(level, path, line, code, message):
    return {"level": level, "path": path, "line": int(line), "code": code, "message": message}


def _resolve_skill(root):
    """把 root 归一化成技能目录（skills/video-studio）。

    接受三种写法：技能目录本身、仓库根（含 skills/video-studio）、references 目录。
    找不到时返回 root 原样，让上层报"缺 SKILL.md / references 目录"。
    """
    base = Path(root).expanduser() if root is not None else HERE.parent
    try:
        base = base.resolve()
    except OSError:
        return base
    if (base / "SKILL.md").is_file() or (base / "references").is_dir():
        return base
    cand = base / "skills" / "video-studio"
    if cand.is_dir():
        return cand
    if base.name == "references":
        return base.parent
    return base


def _repo_root(skill):
    """技能目录的仓库根（skills/video-studio -> 仓库根）。"""
    return skill.parent.parent


def _read_text(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _iter_lines_skipping_fences(lines):
    """逐行产出 (行号, 行文本)；围栏代码块里的内容行跳过。

    为什么必须跳过：references/audio.md 里有大量 python 注释以 # 开头，
    不区分围栏就会把它们当成 Markdown 标题。
    """
    fence = None
    for i, raw in enumerate(lines, 1):
        s = raw.strip()
        if fence is not None:
            if s.startswith(fence):
                fence = None
            continue
        if s.startswith(FENCE_TICKS) or s.startswith("~~~"):
            fence = s[:3]
            continue
        yield i, raw


def _strip_markdown(s):
    """去掉引用块 / 列表 / 强调 / 行内代码符号，只留下给"一句话摘要"计数的可见文字。"""
    s = re.sub(r"^[>\-*+\d.、)）\s]+", "", s)
    s = re.sub(r"[*_\x60]", "", s)
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    return re.sub(r"\s+", "", s)


def _parse_file(path):
    """解析一篇 Markdown：H1 标题、一句话摘要、编号 H2、相对链接、首个附录行。

    返回 dict：title/title_line/summary/summary_line/summary_is_heading/
    numbered（[(编号, 行号)]）/appendix_line/links（[(目标, 行号)]）。
    """
    text = _read_text(path)
    lines = text.splitlines()
    info = {
        "title": "", "title_line": 0,
        "summary": "", "summary_line": 0, "summary_is_heading": False,
        "numbered": [], "appendix_line": 0, "links": [],
    }
    title_seen = False
    for line_no, line in _iter_lines_skipping_fences(lines):
        s = line.strip()
        if not title_seen:
            m = re.match(r"^#\s+(\S.*)$", s)
            if m:
                info["title"] = m.group(1).strip()
                info["title_line"] = line_no
                title_seen = True
            continue
        if not info["appendix_line"] and APPENDIX_RE.match(s):
            info["appendix_line"] = line_no
        m2 = NUMBERED_H2_RE.match(s)
        if m2:
            info["numbered"].append((int(m2.group(1)), line_no))
        if not info["summary"]:
            if not s:
                continue
            if re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", s):
                continue
            if s.startswith("<!--"):
                continue
            info["summary"] = s
            info["summary_line"] = line_no
            info["summary_is_heading"] = bool(re.match(r"^#+\s", s))
    for _line_no, line in _iter_lines_skipping_fences(lines):
        for m in _LINK_RE.finditer(line):
            target = m.group(2).strip()
            if not target or target.startswith("#") or _SCHEME_RE.match(target):
                continue
            info["links"].append((target, _line_no))
    return info


def _split_target(target):
    """把 "references/x.md#L3" / "x.md?y=1" 拆成纯路径。"""
    return target.split("#", 1)[0].split("?", 1)[0].strip()


def _resolve_link(source, target, skill):
    """相对链接目标是否存在（返回解析后的 Path 或 None）。

    文档里的相对写法不止一种（同目录、相对技能目录、相对仓库根），三种都试；
    外部链接已在调用方过滤。
    """
    rel = _split_target(target)
    if not rel:
        return None
    cands = [
        Path(source).parent / rel,
        skill / rel,
        _repo_root(skill) / rel,
    ]
    for c in cands:
        try:
            if c.exists():
                return c.resolve()
        except OSError:
            continue
    return None


def _dedupe_rows(rows):
    """同一 (level, path, code, message) 只留一条（同一行两条链接指向同一个坏目标时不重复报）。"""
    seen = set()
    out = []
    for r in rows:
        key = (r["level"], r["path"], r["code"], r["message"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _check_summary(rel, info, errors, warns):
    """标题与一句话摘要：标题缺失是 error；有标题但正文一个字都没有 = 缺摘要 error。

    首段是小标题（迁移/附录式文档）只报 warn：严格说它"没有摘要"，但这类文档的
    编号小标题至少让人知道结构，补一句开场句是改进项而不是阻塞项。
    """
    if not info["title"]:
        errors.append(_row("error", rel, 0, "missing_title",
                           "没有一级标题（'# 标题'）：按需加载时无法判断这篇讲什么"))
        return
    if not info["summary"]:
        errors.append(_row("error", rel, info["title_line"], "missing_summary",
                           "标题之后没有任何正文：缺一句话摘要（<= %d 字）" % SUMMARY_MAX_CHARS))
        return
    if info["summary_is_heading"]:
        warns.append(_row("warn", rel, info["summary_line"], "summary_is_heading",
                          "首段不是摘要而是小标题（迁移/附录式文档）：建议补一句 <= %d 字的开场句"
                          % SUMMARY_MAX_CHARS))
        return
    visible = _strip_markdown(info["summary"])
    if len(visible) > SUMMARY_MAX_CHARS:
        errors.append(_row("error", rel, info["summary_line"], "summary_too_long",
                           "一句话摘要 %d 字，超过 %d 字上限（索引行要一眼能判断要不要读）"
                           % (len(visible), SUMMARY_MAX_CHARS)))


def _check_numbering(rel, info, rows):
    """重号：同一个文件里编号 H2 出现两次（首个 "## 附" 之前才算）。

    附录里迁入旧正文会保留旧编号（"## 附：SKILL.md 正文迁入（原 5.1-5.4）" 之后又出现
    "## 5. 声音"），那是有意的历史保留，数进去会制造一整类假红。
    """
    seen = {}
    for num, line_no in info["numbered"]:
        if info["appendix_line"] and line_no >= info["appendix_line"]:
            continue
        if num in seen:
            rows.append(_row("error", rel, line_no, "duplicate_section",
                             "编号重号：'## %d.' 与第 %d 行的同名编号重复（正文里的『见第 %d 节』会变成歧义）"
                             % (num, seen[num], num)))
        else:
            seen[num] = line_no


def check(root=None):
    """静态体检 references/ 与 SKILL.md 的索引关系。

    返回 {"ok": bool, "errors": [...], "warns": [...], "files": int}。
    error/warn 都是 {"level","path","line","code","message"}；ok 只看 error（warn 不算失败）。
    没有 references 目录或目录里一篇 .md 都没有，都是 error：没东西可查 != 通过。
    """
    skill = _resolve_skill(root)
    refs_dir = skill / "references"
    skill_md = skill / "SKILL.md"
    errors = []
    warns = []

    if not refs_dir.is_dir():
        errors.append(_row("error", "references/", 0, "missing_references_dir",
                           "技能目录下没有 references/：索引表无处可查（%s）" % skill))
        return {"ok": False, "errors": errors, "warns": warns, "files": 0}
    md_files = sorted(refs_dir.glob("*.md"))
    if not md_files:
        errors.append(_row("error", "references/", 0, "no_reference_files",
                           "references/ 目录是空的：没有可索引的参考资料（空目录不等于通过）"))
        return {"ok": False, "errors": errors, "warns": warns, "files": 0}
    if not skill_md.is_file():
        errors.append(_row("error", "SKILL.md", 0, "missing_skill_md",
                           "缺 SKILL.md：孤儿判定失去唯一真源（它承担目录表职责）"))

    parsed = {}
    for f in md_files:
        rel = "references/%s" % f.name
        info = _parse_file(f)
        parsed[f.name] = (f, info, rel)
        _check_summary(rel, info, errors, warns)
        _check_numbering(rel, info, errors)

    # 坏链 + 入链统计：扫描 SKILL.md 与所有 reference 的相对链接。
    inbound = dict((f.name, set()) for f in md_files)
    source_docs = ([skill_md] if skill_md.is_file() else []) + md_files
    for src in source_docs:
        src_rel = "SKILL.md" if src == skill_md else "references/%s" % src.name
        info = parsed[src.name][1] if src.name in parsed else _parse_file(src)
        for target, line_no in info["links"]:
            resolved = _resolve_link(src, target, skill)
            if resolved is None:
                errors.append(_row("error", src_rel, line_no, "bad_link",
                                   "链接目标不存在：%s（坏链）" % target))
                continue
            if resolved.parent == refs_dir.resolve() and resolved.suffix == ".md":
                name = resolved.name
                if name in inbound and name != src.name:
                    inbound[name].add(src_rel)

    # 孤儿：存在但没有任何 SKILL.md / 其它 reference 指向它（自引用不算入链）。
    for f in md_files:
        if f.name in ORPHAN_ALLOWLIST or f.stem in ORPHAN_ALLOWLIST:
            continue
        if inbound.get(f.name):
            continue
        warns.append(_row("warn", "references/%s" % f.name, 1, "orphan",
                          "孤儿文件：没有任何 SKILL.md / 其它 reference 指向它（读不到，却一直占着仓库）"))

    # 过期死数字：文件比 SKILL.md 旧，且还写着被 CASES 实时条数取代的历史总数。
    if skill_md.is_file():
        try:
            skill_mtime = skill_md.stat().st_mtime
        except OSError:
            skill_mtime = 0.0
        for f in md_files:
            try:
                if f.stat().st_mtime >= skill_mtime:
                    continue
            except OSError:
                continue
            text = _read_text(f)
            for i, line in enumerate(text.splitlines(), 1):
                for rx in DEAD_NUMBER_RE:
                    m = rx.search(line)
                    if m:
                        warns.append(_row("warn", "references/%s" % f.name, i, "dead_number",
                                          "过期死数字『%s』：文件比 SKILL.md 旧，总数口径已由 "
                                          "selfcheck.CASES 实时决定，别再写死" % m.group(0)))
                        break

    errors = _dedupe_rows(errors)
    warns = _dedupe_rows(warns)
    return {"ok": not errors, "errors": errors, "warns": warns, "files": len(md_files)}


def inventory(root=None):
    """逐篇列出 references 的索引信息（机读）。

    返回 {"files": [{"path","title","summary","links_out","links_in","sha256"}]}。
    path 相对技能目录（references/x.md）；links_out 保留文档里的原始写法（外部链接已过滤）；
    links_in 是"谁指向我"的相对路径（SKILL.md / references/y.md），自引用不计。
    """
    skill = _resolve_skill(root)
    refs_dir = skill / "references"
    skill_md = skill / "SKILL.md"
    md_files = sorted(refs_dir.glob("*.md")) if refs_dir.is_dir() else []
    parsed = {}
    for f in md_files:
        parsed[f.name] = _parse_file(f)

    inbound = dict((f.name, set()) for f in md_files)
    source_docs = ([skill_md] if skill_md.is_file() else []) + md_files
    for src in source_docs:
        src_rel = "SKILL.md" if src == skill_md else "references/%s" % src.name
        info = parsed.get(src.name) or _parse_file(src)
        for target, _line_no in info["links"]:
            resolved = _resolve_link(src, target, skill)
            if resolved is None:
                continue
            if resolved.parent == refs_dir.resolve() and resolved.suffix == ".md":
                if resolved.name in inbound and resolved.name != src.name:
                    inbound[resolved.name].add(src_rel)

    files = []
    for f in md_files:
        info = parsed[f.name]
        try:
            digest = hashlib.sha256(f.read_bytes()).hexdigest()
        except OSError:
            digest = ""
        files.append({
            "path": "references/%s" % f.name,
            "title": info["title"],
            "summary": _strip_markdown(info["summary"]) if info["summary"] else "",
            "links_out": [t for t, _ in info["links"]],
            "links_in": sorted(inbound.get(f.name, set())),
            "sha256": digest,
        })
    return {"files": files}


# ------------------------------------------------------------------ selftest
def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _fixture(tmp, refs, skill_md):
    """在临时目录造一套 skills/video-studio/；refs 是 {文件名: 正文}。"""
    skill = Path(tmp) / "skills" / "video-studio"
    for name, body in refs.items():
        _write(skill / "references" / name, body)
    _write(skill / "SKILL.md", skill_md)
    return skill


def _codes(rows):
    return [r["code"] for r in rows]


def _selftest():
    """临时目录伪造好/坏两套 references，逐条断言 check()/inventory() 的判定。"""
    results = []

    def ok(name, cond):
        results.append((name, bool(cond)))
        print(("PASS  " if cond else "FAIL  ") + name)

    good_md = "# 索引\n\n> 好目录\n\n## 1. 甲\n\n正文\n"

    # 1) 好目录全绿
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {
            "alpha.md": good_md,
            "beta.md": "# 乙\n\n一句话摘要。\n",
        }, "# 技能\n\n- [alpha](references/alpha.md)\n- [beta](references/beta.md)\n")
        rep = check(skill)
        ok("1 好目录全绿（0 error / 2 篇）", rep["ok"] and not rep["errors"] and rep["files"] == 2)

    # 2) 缺标题 -> error
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {"bad.md": "只有正文，没有一级标题。\n"},
                         "# 技能\n\n- [bad](references/bad.md)\n")
        rep = check(skill)
        ok("2 缺一级标题报 error", "missing_title" in _codes(rep["errors"]) and not rep["ok"])

    # 3) 缺摘要 -> error
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {"bad.md": "# 只有标题\n"},
                         "# 技能\n\n- [bad](references/bad.md)\n")
        rep = check(skill)
        ok("3 缺一句话摘要报 error", "missing_summary" in _codes(rep["errors"]))

    # 4) 坏链 -> error
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {"a.md": "# 甲\n\n> 摘要\n\n[不存在](references/nope.md)\n"},
                         "# 技能\n\n- [a](references/a.md)\n")
        rep = check(skill)
        ok("4 坏链报 error", "bad_link" in _codes(rep["errors"]))

    # 5) 重号 -> error
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {"a.md": "# 甲\n\n> 摘要\n\n## 1. 一\n\n## 1. 又一\n"},
                         "# 技能\n\n- [a](references/a.md)\n")
        rep = check(skill)
        ok("5 编号重号报 error", "duplicate_section" in _codes(rep["errors"]))

    # 6) 孤儿 -> warn（不算失败）
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {
            "a.md": "# 甲\n\n> 摘要\n",
            "lonely.md": "# 没人指我\n\n> 摘要\n",
        }, "# 技能\n\n- [a](references/a.md)\n")
        rep = check(skill)
        ok("6 孤儿报 warn 且仍算通过",
           "orphan" in _codes(rep["warns"]) and rep["ok"] and not rep["errors"])

    # 7) inventory 含 sha256 / 标题 / 摘要 / 入链
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {"a.md": good_md}, "# 技能\n\n- [a](references/a.md)\n")
        inv = inventory(skill)
        item = inv["files"][0]
        ok("7 inventory 含 64 位 sha256 与入链",
           bool(re.match(r"^[0-9a-f]{64}$", item["sha256"])) and item["title"] == "索引"
           and item["summary"] == "好目录" and item["links_in"] == ["SKILL.md"])

    # 8) 空目录 -> error
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {}, "# 技能\n")
        (skill / "references").mkdir(parents=True, exist_ok=True)
        rep = check(skill)
        ok("8 references/ 空目录报 error", "no_reference_files" in _codes(rep["errors"]))

    # 9) 缺 references 目录 -> error
    with tempfile.TemporaryDirectory() as td:
        skill = Path(td) / "skills" / "video-studio"
        _write(skill / "SKILL.md", "# 技能\n")
        rep = check(skill)
        ok("9 缺 references/ 目录报 error", "missing_references_dir" in _codes(rep["errors"]))

    # 10) 过期死数字 -> warn（文件比 SKILL.md 旧）
    with tempfile.TemporaryDirectory() as td:
        skill = _fixture(td, {"old.md": "# 旧文\n\n> 摘要\n\n自检 129 条全绿。\n"},
                         "# 技能\n\n- [old](references/old.md)\n")
        old = skill / "references" / "old.md"
        old_mtime = (skill / "SKILL.md").stat().st_mtime - 3600
        os.utime(str(old), (old_mtime, old_mtime))
        rep = check(skill)
        ok("10 过期死数字报 warn", "dead_number" in _codes(rep["warns"]))

    # 11) 摘要超 60 字 -> error
    with tempfile.TemporaryDirectory() as td:
        long_line = "这是一句故意写得非常长的一句话摘要" * 6
        skill = _fixture(td, {"a.md": "# 甲\n\n" + long_line + "\n"},
                         "# 技能\n\n- [a](references/a.md)\n")
        rep = check(skill)
        ok("11 摘要超过 60 字报 error", "summary_too_long" in _codes(rep["errors"]))

    # 12) 附录区重号豁免（迁移旧正文保留旧编号）
    with tempfile.TemporaryDirectory() as td:
        body = "# 甲\n\n> 摘要\n\n## 1. 一\n\n## 附：旧正文迁入\n\n## 1. 旧一\n"
        skill = _fixture(td, {"a.md": body}, "# 技能\n\n- [a](references/a.md)\n")
        rep = check(skill)
        ok("12 附录区重号不误报", "duplicate_section" not in _codes(rep["errors"]))

    failed = [name for name, passed in results if not passed]
    print("")
    print("refindex selftest：%d/%d PASS%s" % (len(results) - len(failed), len(results),
                                               "" if not failed else "，FAIL: " + "；".join(failed)))
    return 0 if not failed else 1


# ------------------------------------------------------------------ CLI
def _print_check(rep, as_json):
    if as_json:
        sys.stdout.write(json.dumps(rep, ensure_ascii=False, indent=2) + "\n")
        return
    for r in rep["errors"]:
        print("  [ERROR] %s:%d %s：%s" % (r["path"], r["line"], r["code"], r["message"]))
    for r in rep["warns"]:
        print("  [WARN]  %s:%d %s：%s" % (r["path"], r["line"], r["code"], r["message"]))
    print("  结论：%d error / %d warn / %d 篇 reference → %s"
          % (len(rep["errors"]), len(rep["warns"]), rep["files"],
             "通过" if rep["ok"] else "失败"))


def _print_inventory(inv, as_json):
    if as_json:
        sys.stdout.write(json.dumps(inv, ensure_ascii=False, indent=2) + "\n")
        return
    for item in inv["files"]:
        print("  %s  %s" % (item["path"], item["title"] or "（缺标题）"))
        print("      摘要：%s" % (item["summary"] or "（缺摘要）"))
        print("      出链 %d / 入链 %d / sha256 %s"
              % (len(item["links_out"]), len(item["links_in"]), item["sha256"][:12]))
    print("  共 %d 篇 reference" % len(inv["files"]))


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="references 索引自检：标题/摘要/重号/坏链/孤儿/过期死数字")
    ap.add_argument("--check", action="store_true", help="体检（有 error 时退出码 1）")
    ap.add_argument("--inventory", action="store_true", help="列出每篇 reference 的索引信息")
    ap.add_argument("--selftest", action="store_true", help="在临时目录跑正反例断言（不联网）")
    ap.add_argument("--root", default="", help="技能目录或仓库根（缺省用本文件所在技能）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="机读输出（stdout 只有 JSON）")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    skill = _resolve_skill(args.root or HERE.parent)
    if not (skill / "references").is_dir() and not (skill / "SKILL.md").is_file():
        msg = "找不到技能目录：%s（需要 SKILL.md 或 references/）" % skill
        if args.as_json:
            sys.stdout.write(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) + "\n")
        else:
            print("[refindex] " + msg)
        return 2

    if args.inventory:
        inv = inventory(skill)
        _print_inventory(inv, args.as_json)
        return 0

    rep = check(skill)
    _print_check(rep, args.as_json)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
