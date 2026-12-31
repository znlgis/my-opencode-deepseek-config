# -*- coding: utf-8 -*-
"""sourcelint.py — 源级确定性扫描（P1-7）：scenes.py / web 页面里的非确定性 API 与缺失资源。

为什么需要它
------------
本项目"同一输入必同输出"的底线靠两层守：运行时（金帧回归、同帧两次截图 byte 相同）
与源码级（写之前就避开 Date.now / Math.random / rAF 驱动动画 / 联网 / 计时器）。
运行时门禁要渲完才报，而且只能证明"这次碰巧一致"；源级扫描在渲染前几毫秒就能
指出"哪一行引入了不确定性"，并给出 file:line 与修复建议。

**默认 advisory（只提示、不阻断）**：静态分析有误报/漏报，真正的裁决仍是渲染后的
字节级确定性校验与门禁账本。本模块只产出 findings（severity=error|warn|info），
CLI 默认退出码 0；要把它当门禁用请显式 --fail-on error|warn|info（或 --strict=warn）。

扫描对象
--------
1. Python（默认 assets/scenes.py，或 --file/--scenes 指定的 .py）——用 ast 精确识别：
   * random.* / from random import randint 等未固定种子调用（nondet_random, warn）
   * time.time / monotonic / perf_counter / datetime.now / today / utcnow（clock, warn）
   * os.urandom / uuid.uuid4 / uuid.uuid1 / secrets.*（nondet_entropy, warn）
   * hash(...)（字符串哈希随 PYTHONHASHSEED 变：nondet_hash, warn）
   * id(...)（内存地址作缓存键：id_cache_key, info——只在进程内有意义）
2. Web 页面（--web <index.html>）：扫描入口 HTML + 同目录/子目录 .js/.css/.html：
   * Math.random / crypto.getRandomValues（nondet_random, warn）
   * Date.now / new Date() 无参 / performance.now（wall_clock, warn；new Date(ms) 是确定性的）
   * requestAnimationFrame / cancelAnimationFrame（rAF_animation, warn；等一帧渲染可用，
     但动画相位必须来自 T，不能靠 rAF 推进状态）
   * CSS @keyframes / animation(-name) / transition（css_animation, warn；CSS 时钟不受 seek 控制）
   * fetch / XMLHttpRequest / WebSocket / EventSource / sendBeacon / 外链 script|link|img|
     @import|url(http...)（network, error——web-engine 硬约束：页面不许连网络）
   * setTimeout / setInterval / setImmediate（timer, warn）
   * 缺失的本地资源（src/href/url()/JS 图片路径 -> 文件不存在：missing_asset, error）
   * 动态 import 拼接 / eval / new Function（dynamic_code, info）
3. --selftest 内置回归；也可 python sourcelint.py [--scenes path] [--web entry.html]
   [--file any.py|.js|.css|.html] [--json] [--fail-on error|warn|info]。

豁免（白名单）——注释标记，同行或上一行生效：
    # sourcelint: ignore                 （Python；忽略该行全部规则）
    // sourcelint: ignore[rule1,rule2]   （JS/CSS；只忽略指定规则）
    /* sourcelint: ignore */            （块注释也可）
    <!-- sourcelint: ignore -->         （HTML）
    # sourcelint: ignore-file            （文件前 10 行内；整文件跳过）
文件级豁免会记入结果 exempt_files，不算"通过"：报告里明说豁免了哪些文件/行。
也支持把标记写在被扫行上一行（便于多行语句/长行）。

输出（--json）：
    {"schema":1, "advisory":true, "ok":bool(no error findings),
     "findings":[{file,line,col,rule,severity,message,snippet,exempt?}],
     "exempted":[{file,line,rule,reason}], "exempt_files":[...],
     "counts":{"error":n,"warn":n,"info":n,"exempted":n},
     "scanned":[{file,kind,bytes}], "fail_on":"", "gate":"pass|fail"}
默认退出码：0（advisory）；--fail-on 触发时 1；参数/读文件错误 2。

许可说明：原创实现（净室重写）；"源级非确定性扫描 + 字体预检"的机制思路参考了
hyperframes（Apache-2.0）、code-video-showcase（MIT）与 huashu-motion（MIT）的
公开文档，未复制其代码。
"""
from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import sys
import tokenize

SCHEMA = 1
VERSION = "1.0.0"
SEVERITIES = ("error", "warn", "info")
_SEV_RANK = {"info": 1, "warn": 2, "error": 3}
HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(HERE)
DEFAULT_SCENES = os.path.join(SKILL_DIR, "assets", "scenes.py")
WEB_EXTS = (".js", ".css", ".html", ".htm", ".mjs")
ASSET_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".mp3", ".wav", ".ogg",
              ".mp4", ".webm", ".json", ".js", ".mjs", ".css", ".woff", ".woff2", ".ttf",
              ".otf", ".txt", ".html", ".htm")
_IGNORE_RE = re.compile(r"sourcelint\s*:\s*ignore(?:-file)?(?:\[([^\]]*)\])?", re.IGNORECASE)


def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


# ---------------------------------------------------------------- findings / 豁免
def finding(relfile, line, col, rule, severity, message, snippet="", **extra):
    row = {"file": str(relfile), "line": int(line or 0), "col": int(col or 0),
           "rule": str(rule), "severity": str(severity), "message": str(message),
           "snippet": str(snippet or "").strip()[:200], "advisory": True}
    for k, v in extra.items():
        if v is not None:
            row[k] = v
    return row


def parse_ignore_comment(text):
    """解析注释文本里的豁免标记 -> None 或 {"all": bool, "rules": set|None, "file": bool}。

    语法：sourcelint: ignore / sourcelint: ignore[rule1,rule2] / sourcelint: ignore-file
    """
    m = _IGNORE_RE.search(str(text or ""))
    if not m:
        return None
    whole = m.group(0).lower()
    if "ignore-file" in whole:
        return {"all": True, "rules": None, "file": True}
    raw = m.group(1)
    rules = {x.strip() for x in raw.split(",") if x.strip()} if raw else None
    return {"all": rules is None, "rules": rules, "file": False}


def _ignore_allows(meta, rule):
    if not meta:
        return False
    if meta.get("all"):
        return True
    rules = meta.get("rules")
    return bool(rules and rule in rules)


def _file_ignored(text, kind):
    """文件前 10 行内有 ignore-file 标记 -> 返回该行号（1 起），否则 0。"""
    for i, line in enumerate(str(text or "").splitlines()[:10], 1):
        if ("ignore-file" in line.lower()) and _IGNORE_RE.search(line):
            return i
    return 0


def _apply_exemptions(findings, line_ignores):
    """把命中豁免标记的 finding 标 exempt=True 并移到 exempted；返回 (kept, exempted)。

    line_ignores: {line: meta}（同行优先；上一行标记也收集进同一 dict，规则并集）。
    """
    kept, exempted = [], []
    for f in findings:
        meta = line_ignores.get(f["line"])
        if _ignore_allows(meta, f["rule"]):
            row = dict(f)
            row["exempt"] = True
            row["exemptReason"] = "sourcelint ignore 标记"
            exempted.append(row)
        else:
            kept.append(f)
    return kept, exempted


def _merge_ignore(dst, line, meta):
    if not meta:
        return
    if line not in dst:
        dst[line] = {"all": False, "rules": set(), "file": False}
    cur = dst[line]
    if meta.get("all"):
        cur["all"] = True
    elif meta.get("rules"):
        cur["rules"].update(meta["rules"])


# ---------------------------------------------------------------- Python 扫描（ast）
_RANDOM_FUNCS = {"random", "randint", "randrange", "choice", "choices", "shuffle", "sample",
                 "uniform", "gauss", "normalvariate", "betavariate", "expovariate",
                 "getrandbits", "triangular", "seed", "getstate", "setstate"}
_CLOCK_FUNCS = {"time", "time_ns", "monotonic", "monotonic_ns", "perf_counter",
                "perf_counter_ns", "process_time", "thread_time", "localtime", "gmtime",
                "ctime", "strftime", "asctime"}
_CLOCK0_FUNCS = {"now", "today", "utcnow"}
_URANDOM_FUNCS = {"urandom", "random", "randrange", "randint", "choice", "choices",
                  "shuffle", "sample", "token_bytes", "token_hex", "token_urlsafe",
                  "randbits", "getrandbits"}


def _attr_chain(node):
    """ast.Attribute/Name -> ['a','b','c'] 形式；解析不了返回 []。"""
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return list(reversed(parts))
    return []


def scan_python_text(text, relfile="scenes.py"):
    """扫描 Python 源码文本 -> findings（未过滤豁免）。纯函数，便于自测。"""
    out = []
    lines = str(text or "").splitlines()
    tree = None
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        out.append(finding(relfile, exc.lineno or 1, exc.offset or 1, "syntax_error", "error",
                           "Python 语法错误：%s" % exc.msg))
        return out
    # 收集别名：random as r / from random import choice as c ...
    mod_alias = {}
    func_alias = []            # [(alias_name, module, func, lineno)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mod_alias[a.asname or a.name.split(".")[0]] = a.name
        elif isinstance(node, ast.ImportFrom):
            mod = str(node.module or "")
            for a in node.names:
                if a.name == "*":
                    continue
                func_alias.append((a.asname or a.name, mod, a.name, node.lineno))
    # 是否调用过 random.seed(...)：只是降低误报为 info（全局种子仍受调用顺序影响）
    seeded = any(isinstance(n, ast.Call) and ".".join(_attr_chain(n.func)) in (
        "random.seed", "numpy.random.seed", "np.random.seed") for n in ast.walk(tree))

    def base_mod(chain):
        if not chain:
            return "", ""
        if len(chain) >= 2:
            head = chain[0]
            full = mod_alias.get(head, head)
            if full == "random":
                return "random", chain[1]
            if full in ("os", "uuid", "secrets", "time"):
                return full, chain[1]
            if full.startswith("datetime"):
                return "datetime", chain[-1]
            if full.startswith("numpy"):
                return "numpy", chain[-1]
            if full == "hashlib":
                return "hashlib", chain[-1]
        return "", ""

    def add(node, rule, severity, msg):
        ln = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0) + 1
        snippet = lines[ln - 1] if 0 < ln <= len(lines) else ""
        out.append(finding(relfile, ln, col, rule, severity, msg, snippet))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = _attr_chain(node.func)
        # 直接别名调用：from random import choice; choice(...)
        head = chain[0] if chain else ""
        hit_alias = None
        for (alias, mod, func, _ln) in func_alias:
            if len(chain) == 1 and head == alias:
                hit_alias = (mod, func)
                break
        modname, func = base_mod(chain)
        if hit_alias:
            modname, func = hit_alias[0], hit_alias[1]
        if modname == "random" and func in _RANDOM_FUNCS:
            if func == "seed":
                add(node, "nondet_random", "info",
                    "random.seed()：全局随机状态会污染同进程其它调用（建议改 K.hash2/vnoise 或独立 Random(固定种子)）")
            elif seeded:
                add(node, "nondet_random", "warn",
                    "random.%s()：虽调用了 random.seed，但全局 RNG 结果依赖调用顺序；"
                    "渲染请改用 filmkit hash2/vnoise 或独立 random.Random(固定种子)" % func)
            else:
                add(node, "nondet_random", "warn",
                    "random.%s() 未固定种子：每次运行画面会变；请改用 filmkit.hash2/vnoise(seed) 或 random.Random(固定种子)"
                    % func)
        elif modname == "time" and func in _CLOCK_FUNCS:
            add(node, "clock", "warn",
                "time.%s() 读挂钟：同一帧不同次渲染可能不同；动画相位只由 t（帧时间）决定" % func)
        elif modname == "datetime" and func in _CLOCK0_FUNCS:
            add(node, "clock", "warn", "datetime.%s() 读挂钟：请改为显式传入时间/固定时间" % func)
        elif modname == "os" and func == "urandom":
            add(node, "nondet_entropy", "warn", "os.urandom() 读系统熵：结果不可复现")
        elif modname == "uuid" and func in ("uuid1", "uuid4"):
            add(node, "nondet_entropy", "warn", "uuid.%s() 引入随机/时间分量：确定性 id 请用内容哈希" % func)
        elif modname == "secrets" and func in _URANDOM_FUNCS:
            add(node, "nondet_entropy", "warn", "secrets.%s() 读系统熵：结果不可复现" % func)
        elif modname == "numpy" and func in _RANDOM_FUNCS:
            add(node, "nondet_random", "warn",
                "numpy.random.%s()：若未显式用固定 seed 的 RandomState/Generator，结果不可复现" % func)
        elif modname == "hashlib":
            pass
        elif len(chain) == 1 and head == "hash":
            add(node, "nondet_hash", "warn",
                "hash() 对字符串受 PYTHONHASHSEED 影响（跨进程不稳定）：请改用 hashlib/sha1")
        elif len(chain) == 1 and head == "id":
            add(node, "id_cache_key", "info",
                "id(obj) 是内存地址：可作进程内缓存键，但不要写进产物/跨进程复用（笔记：scenes.py 现有用法属此类）")
        elif len(chain) == 1 and head == "eval" or ".".join(chain) == "builtins.eval":
            add(node, "dynamic_code", "info", "eval() 动态执行：确定性/可审计性差")
        elif len(chain) == 1 and head == "exec":
            add(node, "dynamic_code", "info", "exec() 动态执行：确定性/可审计性差")
    return out


def _python_ignores(text):
    """扫描 Python 注释里的 sourcelint 标记 -> {line: meta}（同行 + 上一行）。"""
    ignores = {}
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(str(text or "")).readline))
    except Exception:                                       # noqa: BLE001
        # tokenize 失败（坏缩进等）时退回逐行正则，至少不让豁免机制整个失效
        for i, line in enumerate(str(text or "").splitlines(), 1):
            meta = parse_ignore_comment(line)
            if meta and not meta.get("file"):
                _merge_ignore(ignores, i, meta)
                _merge_ignore(ignores, i + 1, meta)
        return ignores
    for tok in toks:
        if tok.type != tokenize.COMMENT:
            continue
        meta = parse_ignore_comment(tok.string)
        if not meta or meta.get("file"):
            continue
        ln = tok.start[0]
        _merge_ignore(ignores, ln, meta)
        _merge_ignore(ignores, ln + 1, meta)
    return ignores


def scan_python_file(path, relfile=None):
    """扫描一个 .py 文件 -> {"findings", "exempted", "exempt_file", "text"}。"""
    rel = relfile or os.path.basename(str(path))
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        return {"findings": [finding(rel, 0, 0, "read_error", "error", "读不了文件：%s" % exc)],
                "exempted": [], "exempt_file": "", "text": ""}
    fi = _file_ignored(text, "python")
    if fi:
        return {"findings": [], "exempted": [],
                "exempt_file": {"file": rel, "line": fi, "reason": "ignore-file 标记"}, "text": text}
    raw = scan_python_text(text, rel)
    kept, exempted = _apply_exemptions(raw, _python_ignores(text))
    return {"findings": kept, "exempted": exempted, "exempt_file": "", "text": text}


# ---------------------------------------------------------------- JS/CSS/HTML 扫描
# 注意：规则只做静态启发式；字符串字面量与注释要分开处理（否则注释里的"不许用 Math.random"
# 会被误报，而 URL 字符串里的 http 又必须被网络规则抓到）。
_JS_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def _strip_css_comments(text):
    return re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), str(text or ""), flags=re.S)


def _line_of(text, pos):
    return str(text).count("\n", 0, pos) + 1


def _col_of(text, pos):
    nl = str(text).rfind("\n", 0, pos)
    return pos - nl


def _collect_line_ignores(text, kind):
    """从 JS/CSS/HTML 注释里提取 ignore 标记 -> {line: meta}（同行 + 上一行）。"""
    ignores = {}
    s = str(text or "")
    pats = []
    if kind == "html":
        pats = [re.compile(r"<!--(.*?)-->", re.S)]
    elif kind == "css":
        pats = [re.compile(r"/\*(.*?)\*/", re.S)]
    else:
        pats = [re.compile(r"/\*(.*?)\*/", re.S), re.compile(r"(?m)//[^\n]*")]
    for pat in pats:
        for m in pat.finditer(s):
            meta = parse_ignore_comment(m.group(0))
            if not meta or meta.get("file"):
                continue
            ln = _line_of(s, m.start())
            _merge_ignore(ignores, ln, meta)
            _merge_ignore(ignores, ln + 1, meta)
    return ignores


def _js_code_only(text):
    """把 JS/HTML 注释替换成等长空格（保留行号/列号）；不动字符串（URL 还要查网络）。"""
    s = str(text or "")
    s = _HTML_COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), s)
    s = _JS_BLOCK_COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), s)
    # 行注释：// 前面不是 ':'（避开 http://、file://、data:）
    s = re.sub(r"(?<!:)//[^\n]*", lambda m: " " * len(m.group(0)), s)
    return s


_JS_RULES = (
    ("network", "error", re.compile(r"\bfetch\s*\("),
     "fetch() 联网请求：web-engine 页面不许连网络（数据请内联或用本地文件）"),
    ("network", "error", re.compile(r"\bXMLHttpRequest\b|\bWebSocket\b|\bEventSource\b|\bsendBeacon\s*\("),
     "XHR/WebSocket/EventSource/sendBeacon：页面不许联网"),
    ("network", "error", re.compile(r"(?:src|href)\s*=\s*[\"'](?:https?:)?//", re.I),
     "外链 src/href：页面必须 file:// 离线可跑（禁止 CDN/网络字体）"),
    ("network", "error", re.compile(r"@import\s+(?:url\()?[\"']?(?:https?:)?//", re.I),
     "CSS @import 外链：禁止远程样式/字体"),
    ("network", "error", re.compile(r"url\(\s*[\"']?(?:https?:)?//", re.I),
     "CSS url() 外链：禁止远程资源（图片/字体请放本地）"),
    ("nondet_random", "warn", re.compile(r"\bMath\.random\s*\("),
     "Math.random()：每次运行画面会变；请改用确定性哈希（如 FK.hash/FK.rng(seed)）"),
    ("nondet_random", "warn", re.compile(r"\bcrypto\.getRandomValues\s*\("),
     "crypto.getRandomValues()：随机源不可复现；请改用确定性哈希"),
    ("wall_clock", "warn", re.compile(r"\bDate\.now\s*\("),
     "Date.now()：挂钟时间会让同帧不同次渲染不同；动画相位只用 T（帧时间）"),
    ("wall_clock", "warn", re.compile(r"new\s+Date\s*\(\s*\)"),
     "new Date() 无参读挂钟：请改为显式时间/固定时间（new Date(ts) 是确定性的）"),
    ("wall_clock", "warn", re.compile(r"\bperformance\.now\s*\("),
     "performance.now()：挂钟/高精度计时不可复现；动画相位只用 T"),
    ("rAF_animation", "warn", re.compile(r"\b(?:requestAnimationFrame|cancelAnimationFrame)\s*\("),
     "requestAnimationFrame：页面时间轴应由 renderFrame(f) 驱动；rAF 只可用于等待一帧绘制，"
     "不能推进动画状态（否则渲染快慢改变画面）"),
    ("timer", "warn", re.compile(r"\b(?:setTimeout|setInterval|setImmediate)\s*\("),
     "setTimeout/setInterval：计时器依赖真实时间，逐帧 seek 下不可复现；请改用 T 的显式时间轴"),
    ("dynamic_code", "info", re.compile(r"\beval\s*\(|new\s+Function\s*\("),
     "eval/new Function：动态执行难审计，确定性风险高"),
)

_CSS_RULES = (
    ("css_animation", "warn", re.compile(r"@keyframes\b", re.I),
     "@keyframes：CSS 动画时钟不随逐帧 seek 走，渲染出的帧会依赖真实时间；请用 JS 按 T 绘制"),
    ("css_animation", "warn", re.compile(r"(?<![\w-])animation(?:-name|-duration|-delay|-iteration-count|-timing-function)?\s*:", re.I),
     "CSS animation：同 @keyframes；逐帧 seek 必须由 JS 按 T 确定画面"),
    ("css_animation", "warn", re.compile(r"(?<![\w-])transition(?:-[\w-]+)?\s*:", re.I),
     "CSS transition：过渡依赖真实时间，逐帧渲染可能截到中间态；请用 T 驱动"),
)


def scan_js_text(text, relfile="page.js", kind="js"):
    """扫描 JS/HTML/CSS 文本 -> 原始 findings（未过滤豁免）。"""
    s = str(text or "")
    out = []
    if kind == "css":
        cleaned = _strip_css_comments(s)
        for rule, sev, pat, msg in _CSS_RULES:
            for m in pat.finditer(cleaned):
                out.append(finding(relfile, _line_of(s, m.start()), _col_of(s, m.start()),
                                   rule, sev, msg, s.splitlines()[_line_of(s, m.start()) - 1]
                                   if _line_of(s, m.start()) <= len(s.splitlines()) else ""))
        out += _scan_asset_refs(s, relfile, kind="css")
        return out
    cleaned = _js_code_only(s)
    # 先收集"等待一帧"的 rAF 位置：同位置不再重复报 rAF_animation（降级为 info）
    wait_spans = []
    for m in re.finditer(r"requestAnimationFrame\s*\(", cleaned):
        tail = cleaned[m.start():m.start() + 140]
        if re.search(r"\{\s*(?:res|resolve|cb|done|next)\s*\([^)]*\)\s*;?\s*\}\s*\)", tail):
            wait_spans.append(m.start())
    for rule, sev, pat, msg in _JS_RULES:
        for m in pat.finditer(cleaned):
            if rule == "rAF_animation" and any(0 <= m.start() - w <= 3 for w in wait_spans):
                continue
            ln = _line_of(s, m.start())
            snip = s.splitlines()[ln - 1] if ln <= len(s.splitlines()) else ""
            out.append(finding(relfile, ln, _col_of(s, m.start()), rule, sev, msg, snip))
    for w in wait_spans:
        ln = _line_of(s, w)
        snip = s.splitlines()[ln - 1] if ln <= len(s.splitlines()) else ""
        out.append(finding(relfile, ln, _col_of(s, w), "rAF_wait", "info",
                           "requestAnimationFrame 仅用于等待一帧（回调只 resolve）：合法；"
                           "时间轴仍须由 renderFrame(f)/T 驱动", snip))
    if kind == "html":
        # <style> 块里的 CSS 动画规则
        for sm in re.finditer(r"<style[^>]*>(.*?)</style>", s, re.I | re.S):
            block = sm.group(1)
            base = _line_of(s, sm.start(1))
            for rule, sev, pat, msg in _CSS_RULES:
                for m in pat.finditer(block):
                    ln = base + block.count("\n", 0, m.start())
                    out.append(finding(relfile, ln, 1, rule, sev, msg,
                                       block.splitlines()[block.count("\n", 0, m.start())]))
        # <script src=...> 也查本地资源存在性
    out += _scan_asset_refs(s, relfile, kind=kind)
    return out


def _scan_asset_refs(text, relfile, kind="html"):
    """扫描本地资源引用（src/href/url()/JS 字符串路径）是否存在 -> missing_asset。"""
    out = []
    s = str(text or "")
    refs = []
    if kind == "html":
        cleaned = _HTML_COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), s)
        for m in re.finditer(r"""(?:src|href|poster)\s*=\s*["']([^"']+)["']""", cleaned, re.I):
            refs.append((m.group(1), m.start(1), "attr"))
        # 内联 style 的 url(...)
        for m in re.finditer(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", cleaned, re.I):
            refs.append((m.group(1).strip(), m.start(1), "css"))
    elif kind == "css":
        cleaned = _strip_css_comments(s)
        for m in re.finditer(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", cleaned, re.I):
            refs.append((m.group(1).strip(), m.start(1), "css"))
    else:
        cleaned = _js_code_only(s)
        # JS 字符串里的资源路径：必须是"像路径"的字面量（不含空格/中文标点），且是
        # 图片/音视频/字体等资源扩展名；js/css/json 只认带 ./ ../ 或目录前缀的写法。
        # 为什么收紧：模板 film.js 的文案 'Canvas2D · 不使用 GSAP / three.js' 里也有"/"和".js"，
        # 旧规则把它当资源引用报 error（实测误报）。
        for m in re.finditer(r"""["']([^"'\n]{1,200}?\.(?:png|jpe?g|webp|gif|svg|mp3|wav|ogg|mp4|webm|woff2?|ttf|otf|json|mjs|js|css))["']""",
                             cleaned, re.I):
            cand = m.group(1)
            if any(ch in cand for ch in (" ", "\t", "·", "，", "。", "（", "）", "：")):
                continue
            low = cand.lower()
            if low.endswith((".js", ".mjs", ".css", ".json")):
                if not (low.startswith(("./", "../", "/")) or "/" in low.rsplit("/", 1)[0]
                        and "." not in cand.split("/")[0]):
                    continue
            elif "/" not in cand and not low.startswith("."):
                continue
            refs.append((cand, m.start(1), "js"))
    seen = set()
    for raw, pos, via in refs:
        u = str(raw).strip()
        if not u or u.startswith(("#", "data:", "blob:", "javascript:", "mailto:", "tel:")):
            continue
        if re.match(r"^(?:https?:)?//", u, re.I):
            continue                                    # 外链由 network 规则报
        if any(ch in u for ch in ("{", "}", "$", "<", ">", "*")):
            continue                                    # 模板/占位符：跳过不误报
        path = u.split("?", 1)[0].split("#", 1)[0]
        if not path:
            continue
        key = path.lower()
        if key in seen:
            continue
        seen.add(key)
        ln = _line_of(s, pos)
        snip = s.splitlines()[ln - 1] if ln <= len(s.splitlines()) else ""
        out.append(finding(relfile, ln, _col_of(s, pos), "missing_asset", "error",
                           "本地资源引用待核对：%s（缺失时页面会静默裂图/无字体）" % u,
                           snip, ref=u, via=via, _path=path))
    return out


def _resolve_web_assets(findings, base_dir, entry_dir):
    """对 missing_asset 候选按 base_dir/entry_dir 查磁盘；存在的移除，不存在的保留。"""
    out = []
    for f in findings:
        if f.get("rule") != "missing_asset":
            out.append(f)
            continue
        rel = f.get("_path") or ""
        cands = []
        for base in (base_dir, entry_dir):
            if base:
                cands.append(os.path.normpath(os.path.join(base, rel)))
        if any(os.path.exists(c) for c in cands):
            continue
        row = {k: v for k, v in f.items() if k != "_path"}
        out.append(row)
    return out


def scan_web_text(text, relfile="index.html", kind="html", base_dir="", entry_dir=""):
    """扫描 web 文本（纯函数，便于自测）：返回 (kept, exempted, exempt_file)。"""
    fi = _file_ignored(text, kind)
    if fi:
        return [], [], {"file": relfile, "line": fi, "reason": "ignore-file 标记"}
    raw = scan_js_text(text, relfile, kind=kind)
    raw = _resolve_web_assets(raw, base_dir or ".", entry_dir or base_dir or ".")
    kept, exempted = _apply_exemptions(raw, _collect_line_ignores(text, kind))
    return kept, exempted, ""


def scan_web_entry(entry_html, max_files=80):
    """扫描 web 入口 HTML 及其目录同/子目录的 .js/.css/.html 文件（最多 max_files）。"""
    entry = os.path.abspath(str(entry_html))
    entry_dir = os.path.dirname(entry)
    if not os.path.isfile(entry):
        return {"findings": [finding(os.path.basename(entry), 0, 0, "read_error", "error",
                                     "web 入口不存在：%s" % entry)],
                "exempted": [], "exempt_files": [],
                "scanned": [], "ok": False}
    base_dir = entry_dir
    files = []
    for root, dirs, names in os.walk(entry_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("node_modules", ".git", "__pycache__",
                                                      "frames", "snaps", "chunks"))
        for n in sorted(names):
            if n.lower().endswith(WEB_EXTS):
                files.append(os.path.join(root, n))
        if len(files) >= max_files:
            break
    files = sorted(set(files), key=lambda p: (os.path.relpath(p, entry_dir).count(os.sep),
                                              os.path.relpath(p, entry_dir)))[:max_files]
    # 入口页排第一
    files.sort(key=lambda p: (os.path.normcase(os.path.abspath(p)) != os.path.normcase(entry),
                              os.path.relpath(p, entry_dir)))
    findings, exempted, exempt_files, scanned = [], [], [], []
    for p in files:
        rel = os.path.relpath(p, entry_dir).replace("\\", "/")
        kind = "html" if p.lower().endswith((".html", ".htm")) else (
            "css" if p.lower().endswith(".css") else "js")
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            findings.append(finding(rel, 0, 0, "read_error", "error", "读不了文件：%s" % exc))
            continue
        scanned.append({"file": rel, "kind": kind, "bytes": len(text.encode("utf-8"))})
        k, e, ef = scan_web_text(text, rel, kind=kind, base_dir=base_dir, entry_dir=entry_dir)
        findings += k
        exempted += e
        if ef:
            exempt_files.append(ef)
    return {"findings": findings, "exempted": exempted, "exempt_files": exempt_files,
            "scanned": scanned, "ok": True}


# ---------------------------------------------------------------- 聚合
def _sort_findings(fs):
    return sorted(fs, key=lambda f: (str(f.get("file")), int(f.get("line") or 0),
                                     int(f.get("col") or 0), str(f.get("rule")),
                                     str(f.get("severity"))))


def summarize(findings, exempted=None, exempt_files=None, scanned=None, fail_on=""):
    """findings -> 三态/摘要（advisory 默认；ok = 没有 error 级 finding）。"""
    findings = _sort_findings(findings or [])
    counts = {s: 0 for s in SEVERITIES}
    for f in findings:
        if f.get("severity") in counts:
            counts[f["severity"]] += 1
    exempted = exempted or []
    gate = "pass"
    if fail_on:
        thr = _SEV_RANK.get(str(fail_on).lower(), 0)
        if thr and any(_SEV_RANK.get(f.get("severity"), 0) >= thr for f in findings):
            gate = "fail"
    return {"schema": SCHEMA, "version": VERSION, "advisory": True,
            "ok": counts["error"] == 0, "gate": gate, "fail_on": str(fail_on or ""),
            "findings": findings, "exempted": exempted,
            "exempt_files": exempt_files or [], "exemptedCount": len(exempted),
            "counts": {"error": counts["error"], "warn": counts["warn"],
                       "info": counts["info"], "exempted": len(exempted)},
            "scanned": scanned or []}


def scan_paths(scenes="", web="", files=None, fail_on=""):
    """统一入口（供 precheck/gates/CLI 复用）：返回 summarize 结果。"""
    findings, exempted, exempt_files, scanned = [], [], [], []
    extra_files = list(files or [])
    if scenes:
        pyfiles = [scenes]
    else:
        pyfiles = []
    for p in list(pyfiles) + extra_files:
        if not p:
            continue
        ap = os.path.abspath(p)
        if not os.path.isfile(ap):
            findings.append(finding(os.path.basename(p), 0, 0, "read_error", "error",
                                    "文件不存在：%s" % p))
            continue
        lower = ap.lower()
        rel = os.path.basename(ap)
        if lower.endswith(".py"):
            r = scan_python_file(ap, rel)
            findings += r["findings"]
            exempted += r["exempted"]
            if r["exempt_file"]:
                exempt_files.append(r["exempt_file"])
            scanned.append({"file": rel, "kind": "python",
                            "bytes": len(r["text"].encode("utf-8"))})
        else:
            kind = "html" if lower.endswith((".html", ".htm")) else (
                "css" if lower.endswith(".css") else "js")
            try:
                text = open(ap, "r", encoding="utf-8", errors="replace").read()
            except OSError as exc:
                findings.append(finding(rel, 0, 0, "read_error", "error", "读不了文件：%s" % exc))
                continue
            base = os.path.dirname(ap)
            k, e, ef = scan_web_text(text, rel, kind=kind, base_dir=base, entry_dir=base)
            findings += k
            exempted += e
            if ef:
                exempt_files.append(ef)
            scanned.append({"file": rel, "kind": kind,
                            "bytes": len(text.encode("utf-8"))})
    if web:
        r = scan_web_entry(web)
        findings += r["findings"]
        exempted += r["exempted"]
        exempt_files += r["exempt_files"]
        scanned += r["scanned"]
    return summarize(findings, exempted, exempt_files, scanned, fail_on=fail_on)


# ---------------------------------------------------------------- 报告
def format_report(res, as_json=False):
    if as_json:
        return json.dumps(res, ensure_ascii=False, indent=1)
    L = []
    mode = "advisory（不阻断）" if not res.get("fail_on") else ("fail-on=%s" % res["fail_on"])
    L.append("== sourcelint（源级确定性扫描；%s）" % mode)
    c = res.get("counts") or {}
    L.append("  扫描 %d 个文件；error=%d  warn=%d  info=%d  exempted=%d"
             % (len(res.get("scanned") or []), c.get("error", 0), c.get("warn", 0),
                c.get("info", 0), c.get("exempted", 0)))
    if res.get("exempt_files"):
        L.append("  整文件豁免（不算通过，仅跳过）：%s"
                 % "；".join("%s:%s" % (e.get("file"), e.get("line")) for e in res["exempt_files"]))
    for f in res.get("findings") or []:
        L.append("  [%s] %s:%s:%s  %-14s  %s"
                 % (str(f.get("severity")).upper(), f.get("file"), f.get("line"),
                    f.get("col"), f.get("rule"), f.get("message")))
        if f.get("snippet"):
            L.append("        %s" % f["snippet"])
    for f in res.get("exempted") or []:
        L.append("  [IGNORED] %s:%s  %s（%s）"
                 % (f.get("file"), f.get("line"), f.get("rule"), f.get("exemptReason")))
    if not res.get("findings"):
        L.append("  未发现 error/warn/info 级问题。")
    L.append("  结论：%s（advisory：静态扫描有误报/漏报，最终以渲染后字节级确定性校验为准；"
             "要当门禁用请显式 --fail-on error|warn|info）"
             % ("FAIL" if res.get("gate") == "fail" else "PASS"))
    return "\n".join(L)


# ---------------------------------------------------------------- CLI
def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="源级确定性扫描：scenes.py / web 页面的非确定性 API、网络与外链、缺失本地资源"
                    "（默认 advisory，不阻断）")
    ap.add_argument("--scenes", nargs="?", const=DEFAULT_SCENES, default="",
                    help="扫描 python 场景脚本（缺省路径 assets/scenes.py；给了 --scenes 才扫）")
    ap.add_argument("--web", default="", metavar="INDEX_HTML",
                    help="扫描 web 入口 HTML 及其目录的 .js/.css/.html")
    ap.add_argument("--file", action="append", default=[], metavar="PATH",
                    help="额外扫描文件（.py/.js/.css/.html，可重复）")
    ap.add_argument("--json", action="store_true", help="机读 JSON 输出")
    ap.add_argument("--fail-on", default="", choices=("", "error", "warn", "info"),
                    help="达到该严重级别即判 gate=fail 并退出 1（缺省 advisory 退出 0）")
    ap.add_argument("--strict", action="store_true", help="等价于 --fail-on warn")
    ap.add_argument("--selftest", action="store_true", help="跑内置回归")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    fail_on = a.fail_on or ("warn" if a.strict else "")
    if not (a.scenes or a.web or a.file):
        a.scenes = DEFAULT_SCENES
    res = scan_paths(scenes=a.scenes, web=a.web, files=a.file, fail_on=fail_on)
    print(format_report(res, as_json=a.json))
    if res.get("gate") == "fail":
        return 1
    return 0                                    # advisory：有 error 也只提示，不阻断


# ---------------------------------------------------------------- 内置回归
def _selftest():
    import tempfile
    checks = []

    def ck(name, cond, detail=""):
        checks.append((name, bool(cond), detail))
        print("  [%s] %s  %s" % ("PASS" if cond else "FAIL", name, detail))

    py_bad = "import random, time\nfrom random import choice\n\ndef draw(t):\n    x = random.random()\n    y = choice([1, 2])\n    z = time.time()\n    return hash(str(t))\n"
    raw = scan_python_text(py_bad, "bad.py")
    rules = {f["rule"] for f in raw}
    ck("python 非确定性 API 命中", {"nondet_random", "clock", "nondet_hash"} <= rules,
       "rules=%r" % sorted(rules))
    py_ok = "import hashlib\n\ndef draw(t, seed=7):\n    h = hashlib.sha1(str(seed).encode()).hexdigest()\n    return int(h[:4], 16) + int(t)\n"
    ck("python 确定性写法零命中", scan_python_text(py_ok, "ok.py") == [], "clean")
    js_bad = ("const a = Math.random();\nconst b = Date.now();\n"
              "fetch('https://x.test/a.json');\nsetTimeout(() => {}, 10);\n"
              "requestAnimationFrame(() => {});\nconst img = 'assets/missing.png';\n")
    raw_js = scan_js_text(js_bad, "bad.js", kind="js")
    jr = {f["rule"] for f in raw_js}
    ck("JS 非确定性/网络/计时器/rAF 命中",
       {"nondet_random", "wall_clock", "network", "timer", "rAF_animation", "missing_asset"} <= jr,
       "rules=%r" % sorted(jr))
    css_bad = "@keyframes x { from {opacity:0} to {opacity:1} }\n.a { animation: x 1s; }\n"
    cr = {f["rule"] for f in scan_js_text(css_bad, "bad.css", kind="css")}
    ck("CSS 动画命中", "css_animation" in cr, "rules=%r" % sorted(cr))
    # 注释里的违规不算；带 ignore 标记的算豁免
    py_ex = "x = random.random()  # sourcelint: ignore\ny = time.time()\n# sourcelint: ignore[clock]\nz = time.time()\n"
    raw2 = scan_python_text(py_ex, "ex.py")
    kept, ex = _apply_exemptions(raw2, _python_ignores(py_ex))
    ck("同行/上一行 ignore 标记与按规则豁免",
       len(kept) == 0 and len(ex) == 3, "kept=%d exempted=%d" % (len(kept), len(ex)))
    # ignore-file
    d = tempfile.mkdtemp(prefix="vs_sourcelint_")
    try:
        p = os.path.join(d, "skip.py")
        open(p, "w", encoding="utf-8").write("# sourcelint: ignore-file\nimport random\nx = random.random()\n")
        rr = scan_python_file(p)
        ck("ignore-file 整文件豁免（记录在 exempt_file）",
           rr["findings"] == [] and bool(rr["exempt_file"]), "exempt=%r" % (rr["exempt_file"],))
        # 缺失本地资源：存在的引用不报，缺的报
        os.makedirs(os.path.join(d, "web"), exist_ok=True)
        open(os.path.join(d, "web", "ok.js"), "w", encoding="utf-8").write("// ok\nconst s = 'ok.png';\n")
        open(os.path.join(d, "web", "missing.js"), "w", encoding="utf-8").write("const s = 'missing.png';\n")
        open(os.path.join(d, "web", "ok.png"), "wb").write(b"png")
        open(os.path.join(d, "index.html"), "w", encoding="utf-8").write(
            "<!doctype html><html><head><script src=\"web/ok.js\"></script>"
            "<script src=\"web/gone.js\"></script></head><body><img src=\"web/missing.png\"></body></html>")
        wr = scan_web_entry(os.path.join(d, "index.html"))
        miss = [f.get("ref") for f in wr["findings"] if f["rule"] == "missing_asset"]
        ck("web 本地资源存在性核对（存在不报/缺失报）",
           "web/gone.js" in miss and "web/missing.png" in miss and "web/ok.js" not in miss,
           "missing=%r" % miss)
        # 网页 HTML 外链 + 注释豁免
        open(os.path.join(d, "ext.html"), "w", encoding="utf-8").write(
            "<!-- <script src=\"https://cdn.x/a.js\"></script> -->\n"
            "<script src=\"https://cdn.x/a.js\"></script>\n"
            "<div onclick=1> // sourcelint: ignore 不适用\n")
        e2 = scan_web_text(open(os.path.join(d, "ext.html"), encoding="utf-8").read(),
                           "ext.html", kind="html", base_dir=d, entry_dir=d)[0]
        nw = [f for f in e2 if f["rule"] == "network"]
        ck("HTML 外链命中且注释内不误报", len(nw) == 1, "network=%d" % len(nw))
        # 汇总三态：默认 advisory gate=pass；--fail-on error/warn 生效
        s0 = summarize([finding("x.js", 1, 1, "r", "error", "m")])
        s1 = summarize([finding("x.js", 1, 1, "r", "error", "m")], fail_on="error")
        s2 = summarize([finding("x.js", 1, 1, "r", "warn", "m")], fail_on="error")
        ck("advisory 默认 / --fail-on 阈值语义",
           s0["gate"] == "pass" and s0["ok"] is False and s1["gate"] == "fail"
           and s2["gate"] == "pass", "s0=%s s1=%s s2=%s" % (s0["gate"], s1["gate"], s2["gate"]))
        # 真实 scenes.py 扫描：不得有 error/warn（允许 info 如 id(script)）
        if os.path.isfile(DEFAULT_SCENES):
            real = scan_paths(scenes=DEFAULT_SCENES)
            ck("仓库 assets/scenes.py 无 error/warn 命中",
               real["counts"]["error"] == 0 and real["counts"]["warn"] == 0,
               "counts=%r findings=%r" % (real["counts"],
                                          [(f["rule"], f["line"]) for f in real["findings"]][:5]))
        else:
            ck("仓库 assets/scenes.py 扫描（文件缺失）", True, "SKIP: 找不到 %s" % DEFAULT_SCENES)
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    npass = sum(1 for _n, ok, _d in checks if ok)
    print("sourcelint selftest: PASS %d / %d" % (npass, len(checks)))
    return 0 if npass == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
