# -*- coding: utf-8 -*-
"""exec_locate.py — 可执行文件定位（PATH -> 额外目录 -> 登录 shell）+ 版本回显。

为什么需要
----------
preflight 以前只有 shutil.which + 固定候选目录。被定时任务、插件、IDE 拉起的进程继承的
PATH 往往和用户终端不一样，于是"命令明明装了却找不到"——现场表现是 preflight 失败，
实际原因却是调用环境。这类误诊最难查，因为报错离原因很远。

本模块只做一件事：给一个**命令名**，按固定顺序找第一份真的存在的可执行文件，并说清
"哪一步找到的、哪几步没找到、找不到怎么装"：
  0) 显式覆盖环境变量：FILMKIT_FFMPEG（ffmpeg）/ FILMKIT_FFPROBE（ffprobe）；设置且文件真实存在时最优先；
  1) shutil.which：当前进程 PATH（最常见，也最快）；
  2) extra_dirs：调用方显式指定的目录（name 与 name+".exe" 都试）；
     默认 extra 含 Windows WinGet Links（`%LOCALAPPDATA%\\Microsoft\\WinGet\\Links`），
     winget 刚装完、旧终端 PATH 尚未刷新时也能找到 ffmpeg/ffprobe；
  3) login_shell：登录 shell 才有的 PATH（pyenv / nvm / asdf 的 rc 里 export）；
     按约定 unix 用 zsh -lc 'command -v <name>'，Windows 用 cmd /c where <name>。
     shell 的 banner 会污染输出（nvm/conda 都爱打印一行），所以只认"最后一条像路径且
     真的存在"的行，不认第一行、也不整段用。

缓存键是 (name, extra_dirs, login_shell)：登录 shell 要起一个进程（几百毫秒），重复探测
没意义；装完软件调 reset_cache() 立刻重查。缓存连"找不到"也一起存——否则每次探测都白等。
输出是 None 就是 None（绝不返回空串或猜出来的路径）：找不到要能被上层如实报出来。

CLI::

    python exec_locate.py --find ffmpeg
    python exec_locate.py --find python --extra D:/tools/python --json
    python exec_locate.py --find ffmpeg --login-shell     # 再问一次登录 shell
    python exec_locate.py --selftest

退出码：--find 找到 0 / 没找到 1；--selftest 0=没有 FAIL，1=有 FAIL。
"""
from __future__ import annotations

import argparse
import json
import locale
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

__version__ = "1.0.0"

# 缓存：(名字, extra_dirs, login_shell) -> (路径|None, 来源, 试过的步骤)
_CACHE = {}

# Windows 绝对路径 / UNC；只用来从 shell 的 banner 里挑出"像路径"的行。
_WIN_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

# 各命令的版本探针参数：ffmpeg/ffprobe 认 -version，其它多数认 --version。
# 外层是备选顺序，内层是参数元组（统一成"元组的元组"：混搭字符串时 list(flag) 会把
# "version" 拆成单个字符，探针静默失效）。
_VERSION_FLAGS = {
    "ffmpeg": (("-version",),),
    "ffprobe": (("-version",),),
    "python": (("--version",),),
    "python3": (("--version",),),
    "node": (("--version",),),
    "npm": (("--version",),),
    "git": (("--version",),),
    "edge-tts": (("--version",),),
}
_DEFAULT_FLAGS = (("--version",), ("-V",), ("version",))

_SOURCE_TEXT = {"env": "env（显式环境变量覆盖）", "which": "which（当前 PATH）",
                "extra": "extra（额外目录）", "login-shell": "login-shell（登录 shell 的 PATH）"}

# 可执行文件的显式环境变量覆盖（与 filmkit 同一口径；只在变量指向的文件真实存在时生效）。
_ENV_OVERRIDE = {"ffmpeg": "FILMKIT_FFMPEG", "ffprobe": "FILMKIT_FFPROBE"}

# 没找到时的安装建议（只列本仓库真的会用到的那几个；其余给通用建议）。
_INSTALL_HINTS = {
    "ffmpeg": "winget install Gyan.FFmpeg（Windows）/ brew install ffmpeg（macOS）/ apt install ffmpeg（Debian 系）",
    "ffprobe": "随 ffmpeg 一起装（同一个 bin 目录），装完 ffprobe 就在 ffmpeg 旁边",
    "python": "winget install Python.Python.3.12 / brew install python / apt install python3",
    "python3": "winget install Python.Python.3.12 / brew install python / apt install python3",
    "node": "winget install OpenJS.NodeJS.LTS / brew install node / apt install nodejs",
    "npm": "随 node 一起装（npm 与 node 同目录）",
    "git": "winget install Git.Git / brew install git / apt install git",
    "edge-tts": "python -m pip install edge-tts（装完用 python -m edge_tts 也能跑）",
}


# ---------------------------------------------------------------- 基础设施
def _setup_stdio():
    """非 tty 时切 UTF-8（与仓库其它脚本同口径；真终端保持用户编码不动）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def reset_cache():
    """清空查找缓存（装完/卸载完软件后调它，否则会继续返回上一次的结论）。"""
    _CACHE.clear()


def _which(name):
    """shutil.which 的薄包装：单独成函数是为了自测能替换它来数调用次数。"""
    return shutil.which(name)


def _is_exe(path):
    """path 是不是真的可执行文件（目录、文本、断链都不算）。"""
    try:
        if not os.path.isfile(path):
            return False
        if os.name == "nt":
            return True                 # Windows 的可执行性看扩展名，isfile 已足够
        return os.access(path, os.X_OK)
    except OSError:
        return False


def _decode(data):
    """子进程输出字节 -> 文本：先 utf-8，再系统编码（中文 Windows 的 where 是 GBK），最后宽松替换。"""
    if not data:
        return ""
    encodings = ["utf-8"]
    try:
        preferred = locale.getpreferredencoding(False)
        if preferred:
            encodings.append(preferred)
    except Exception:                                       # noqa: BLE001
        pass
    encodings.append("gbk")
    for enc in encodings:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _last_path_like(text):
    """从 shell 输出里挑"最后一条像绝对路径"的行；banner/提示语一律不算。

    为什么取最后一条：rc 里的 banner 在前面，command -v / where 的结果在后面；若命令
    自己打印了多行，最后一个才是最终答案（shell 的 -l 会先 source 配置再执行）。
    """
    last = ""
    for line in str(text or "").splitlines():
        s = line.strip().strip('"').strip("'")
        if not s or len(s) > 4096:
            continue
        if os.name == "nt":
            if not _WIN_ABS_RE.match(s):
                continue
        elif not s.startswith("/"):
            continue
        last = s
    return last


def _bad_name_reason(name):
    """命令名校验：resolve 只接受"命令名"，带路径/分隔符的输入一律拒绝并说明。"""
    if not name:
        return "名字为空"
    if name in (".", ".."):
        return "名字是目录占位符 %r" % name
    if "\x00" in name:
        return "名字含 NUL 字节"
    if "/" in name or "\\" in name or (os.altsep and os.altsep in name):
        return "名字含路径分隔符（本函数只接受命令名；已知路径请直接传绝对路径）"
    return ""


# ---------------------------------------------------------------- 登录 shell
def _from_login_shell(name, timeout=8.0):
    """问登录 shell 要路径，返回 (说明, 路径或空串)。**只起一次进程**，且有超时。

    输出过滤是重点：登录 shell 会先 source rc，banner / 版本提示混在结果前面；这里只认
    最后一条"像绝对路径且文件真的存在"的行。拿不到就如实说卡在哪一步（找不到 shell、
    超时、给了非路径输出），而不是返回空串让上层猜。
    """
    if os.name == "nt":
        shell = shutil.which("cmd")
        if not shell:
            return "登录 shell 不可用（PATH 里没有 cmd）", ""
        label = "cmd /c where"
        cmd = [shell, "/c", "where", name]
    else:
        shell = shutil.which("zsh")
        if not shell:
            return "登录 shell 不可用（PATH 里没有 zsh；本模块按约定只试 zsh -lc）", ""
        label = "zsh -lc command -v"
        cmd = [shell, "-lc", "command -v %s" % shlex.quote(name)]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=float(timeout), check=False)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return "%s 起不来/超时（%s）" % (label, e), ""
    out = _decode(proc.stdout or b"")
    cand = _last_path_like(out)
    if cand and _is_exe(cand):
        return "%s 命中" % label, os.path.abspath(cand)
    if proc.returncode != 0:
        return "%s 退出码 %d（命令不在登录 shell 的 PATH 里）" % (label, proc.returncode), ""
    return "%s 没给出可用路径" % label, ""


# ---------------------------------------------------------------- 定位
def _default_extra_dirs(name):
    """常见但当前进程 PATH 里可能没有的安装目录（只对 ffmpeg/ffprobe 生效）。"""
    stem = os.path.splitext(os.path.basename(str(name or "").strip()))[0].lower()
    if stem not in ("ffmpeg", "ffprobe"):
        return []
    out = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or ""
        if local:
            links = os.path.join(local, "Microsoft", "WinGet", "Links")
            if os.path.isdir(links):
                out.append(links)
    return out


def locate(name, *, extra_dirs=(), login_shell=False, timeout=8.0):
    """返回 (路径|None, 来源|"", 试过的步骤列表)。来源是 which / extra / login-shell。

    试过的步骤会记录失败原因，describe() 直接用它写"试过什么"，不用再猜一遍——避免
    "两种实现各查一次、结论还可能不一致"。
    """
    raw = str(name or "").strip()
    dirs = []
    for d in (extra_dirs or ()):
        d = str(d or "").strip()
        if d:
            dirs.append(os.path.abspath(os.path.expanduser(d)))
    bad = _bad_name_reason(raw)
    if bad:
        key = (raw, tuple(dirs), bool(login_shell))
        if key in _CACHE:
            return _CACHE[key]
        result = (None, "", [("名字校验", bad)])
        _CACHE[key] = result
        return result
    tried = []
    # 0) 显式环境变量覆盖：与 filmkit 同口径；变量变了不读旧缓存。
    env_var = _ENV_OVERRIDE.get(raw.lower(), "")
    env_path = (os.environ.get(env_var) or "").strip() if env_var else ""
    if env_path:
        if _is_exe(env_path):
            result = (os.path.abspath(env_path), "env", [("env:%s" % env_var, env_path)])
            _CACHE[(raw, tuple(dirs), bool(login_shell), env_path)] = result
            return result
        tried.append(("env:%s" % env_var, "指向的文件不存在/不可执行：%s" % env_path))
    dirs += [d for d in _default_extra_dirs(raw) if d not in dirs]
    key = (raw, tuple(dirs), bool(login_shell), env_path)
    if key in _CACHE:
        return _CACHE[key]
    got = _which(raw)
    tried.append(("which", got or "没找到"))
    if got and _is_exe(got):
        result = (os.path.abspath(got), "which", tried)
        _CACHE[key] = result
        return result
    for directory in dirs:
        cands = [raw] if raw.lower().endswith(".exe") else [raw, raw + ".exe"]
        for cand in cands:
            cand_path = os.path.join(directory, cand)
            if _is_exe(cand_path):
                tried.append(("extra:%s" % directory, cand_path))
                result = (os.path.abspath(cand_path), "extra", tried)
                _CACHE[key] = result
                return result
        tried.append(("extra:%s" % directory, "没找到"))
    if login_shell:
        detail, path = _from_login_shell(raw, timeout=timeout)
        tried.append(("login-shell", detail))
        if path:
            result = (path, "login-shell", tried)
            _CACHE[key] = result
            return result
    result = (None, "", tried)
    _CACHE[key] = result
    return result


def resolve(name, *, extra_dirs=(), login_shell=False, timeout=8.0):
    """按 PATH -> extra_dirs -> 登录 shell 找第一份真实可执行文件；找不到返回 None。"""
    return locate(name, extra_dirs=extra_dirs, login_shell=login_shell, timeout=timeout)[0]


def version_of(target, timeout=8.0):
    """回显可执行文件版本的第一行；拿不到返回空串（"不知道"不能假装成"没有"）。

    target 可以是命令名（先 resolve）或已拿到的绝对路径（只探一次版本）。
    """
    raw = str(target or "").strip()
    if not raw:
        return ""
    path = raw if _is_exe(raw) else resolve(raw, timeout=timeout)
    if not path:
        return ""
    stem = os.path.basename(path).lower().split(".")[0]
    flags = _VERSION_FLAGS.get(stem, _DEFAULT_FLAGS)
    budget = max(0.5, min(float(timeout), 3.0))
    for args in flags:
        try:
            proc = subprocess.run([path] + list(args), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=budget, check=False)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if proc.returncode != 0:
            continue
        lines = [ln.strip() for ln in _decode(proc.stdout or b"").splitlines() if ln.strip()]
        if lines:
            return lines[0]
    return ""


def _tried_text(tried):
    """把"试过的步骤"压成一行人话（供 describe 与 --json 共用）。"""
    if not tried:
        return "（没有执行任何一步）"
    return "；".join("%s=%s" % (step, detail) for step, detail in tried)


def describe(name, *, extra_dirs=(), login_shell=False, timeout=8.0, probe_version=True):
    """人话：找到哪/来源/版本；没找到则列**试过的每一步**并给可执行的安装建议。"""
    raw = str(name or "").strip()
    if not raw:
        return ("没找到：（空名字）没有可查找的可执行文件名。\n"
                "  建议：传一个命令名，例如 ffmpeg / python / node；查某个目录里的文件用 --extra <目录>。")
    path, source, tried = locate(raw, extra_dirs=extra_dirs, login_shell=login_shell, timeout=timeout)
    if path:
        lines = ["找到：%s（来源 %s）" % (path, _SOURCE_TEXT.get(source, source)),
                 "  试过：%s" % _tried_text(tried)]
        if probe_version:
            ver = version_of(path, timeout=timeout)
            lines.append("  版本：%s" % (ver or "（版本探针没拿到输出：该程序可能只认私有参数，"
                                               "如 -v / version，不影响定位结论）"))
        return "\n".join(lines)
    dirs_desc = "、".join(os.path.abspath(os.path.expanduser(str(d)))
                          for d in (extra_dirs or ()) if str(d or "").strip()) or "无"
    stem = os.path.splitext(os.path.basename(raw))[0].lower()
    hint = _INSTALL_HINTS.get(stem, "先在终端里跑 %s --version 确认能跑，再把它所在目录加进 PATH" % raw)
    return ("没找到：%s\n"
            "  试过：which / extra:%s / login-shell（%s）\n"
            "  明细：%s\n"
            "  建议：%s\n"
            "  另：装在 PATH 之外用 --extra <安装目录>；PATH 只在登录 shell 里（asdf/nvm/pyenv 常见）"
            "加 --login-shell 再查一次。"
            % (raw, dirs_desc, "已尝试" if login_shell else "未请求", _tried_text(tried), hint))


# ---------------------------------------------------------------- 自测
def _selftest():
    """内置回归：能找 python / 找不到给建议 / extra_dirs / 缓存 / reset / 非法名字 / banner 过滤。"""
    stats = {"PASS": 0, "SKIP": 0, "FAIL": 0}

    def check(name, ok, detail=""):
        verdict = "PASS" if ok else "FAIL"
        stats[verdict] += 1
        print("[%s] %s：%s" % (verdict, name, detail if detail else ("OK" if ok else "断言不成立")))

    # 1) 能找 python：用当前解释器的名字，保证"本机必然装了"
    reset_cache()
    py_name = os.path.splitext(os.path.basename(sys.executable))[0] or "python"
    found = resolve(py_name)
    if not found:
        found = resolve("python") or resolve("python3") or ""
    check("能找 python", bool(found) and _is_exe(found), "resolve(%r)=%r" % (py_name, found))

    # 2) 找不到返回 None，describe 必须给建议
    reset_cache()
    missing = "dsh-locate-no-such-tool-xyz"
    got = resolve(missing)
    text = describe(missing)
    check("找不到返回 None", got is None, "resolve(%r)=%r" % (missing, got))
    check("describe 没找到时给建议",
          ("没找到" in text) and (missing in text) and ("建议" in text) and ("试过" in text), text.splitlines()[0])

    # 3) extra_dirs 命中（含 name+".exe" 的显式分支）
    with tempfile.TemporaryDirectory(prefix="exec-locate-t-") as tmp:
        reset_cache()
        name = "dshfaketool"
        exe = os.path.join(tmp, name + (".exe" if os.name == "nt" else ""))
        with open(exe, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        if os.name != "nt":
            os.chmod(exe, 0o755)
        path, source, tried = locate(name, extra_dirs=[tmp])
        same = bool(path) and os.path.normcase(path) == os.path.normcase(os.path.abspath(exe))
        check("extra_dirs 命中", same and source == "extra", "path=%r source=%r" % (path, source))
        # 只放 name+".exe" 时也必须找到（POSIX 上 shutil.which 不会自动补 .exe）
        name2 = "dshfaketool2"
        exe2 = os.path.join(tmp, name2 + ".exe")
        with open(exe2, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        if os.name != "nt":
            os.chmod(exe2, 0o755)
        reset_cache()
        got2 = resolve(name2, extra_dirs=[tmp])
        check("extra_dirs 里 name+.exe 也认",
              bool(got2) and os.path.normcase(got2) == os.path.normcase(os.path.abspath(exe2)),
              "resolve=%r" % (got2,))

    # 3b) 环境变量显式覆盖（FILMKIT_FFMPEG）：真实存在时最优先；失效时回落且不命中旧缓存
    with tempfile.TemporaryDirectory(prefix="exec-locate-env-") as tmp:
        saved_env = {k: os.environ.get(k) for k in ("FILMKIT_FFMPEG", "FILMKIT_FFPROBE")}
        try:
            fake = os.path.join(tmp, "ffmpeg" + (".exe" if os.name == "nt" else ""))
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            if os.name != "nt":
                os.chmod(fake, 0o755)
            os.environ["FILMKIT_FFMPEG"] = fake
            reset_cache()
            path, source, tried = locate("ffmpeg")
            check("FILMKIT_FFMPEG 覆盖优先", bool(path) and source == "env"
                  and os.path.normcase(path) == os.path.normcase(os.path.abspath(fake)),
                  "path=%r source=%r" % (path, source))
            os.environ["FILMKIT_FFMPEG"] = os.path.join(tmp, "no-such-ffmpeg.exe")
            reset_cache()
            p2, s2, t2 = locate("ffmpeg", extra_dirs=[tmp])
            check("失效的 FILMKIT_FFMPEG 不冒充命中且回落别的来源",
                  s2 != "env" and (p2 is None or s2 != "env"),
                  "path=%r source=%r tried=%r" % (p2, s2, t2[:2]))
            # 缓存键包含 env 值：改回有效路径后不必手动 reset 也能立刻读到新值
            os.environ["FILMKIT_FFMPEG"] = fake
            p3, s3, _ = locate("ffmpeg")
            check("env 值变化不读旧缓存", s3 == "env" and bool(p3), "path=%r source=%r" % (p3, s3))
            if os.name == "nt":
                links = _default_extra_dirs("ffmpeg")
                check("Windows 默认 extra 识别 WinGet Links（若存在）",
                      (not links) or all(os.path.isdir(d) for d in links), "%r" % (links,))
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            reset_cache()

    # 4) 缓存生效：第二次不重复 which（计数器 monkeypatch）
    reset_cache()
    calls = {"n": 0}
    real_which = _which

    def counting_which(target):
        calls["n"] += 1
        return real_which(target)

    globals()["_which"] = counting_which
    try:
        resolve(missing)
        second = resolve(missing)
        after_two = calls["n"]
    finally:
        globals()["_which"] = real_which
    check("缓存生效（第二次不再探 PATH）", second is None and after_two == 1, "which 调用 %d 次" % after_two)

    # 5) reset_cache 之后重新探测
    calls["n"] = 0
    globals()["_which"] = counting_which
    try:
        reset_cache()
        third = resolve(missing)
        after_reset = calls["n"]
    finally:
        globals()["_which"] = real_which
    check("reset_cache 后重新探测", third is None and after_reset == 1, "which 调用 %d 次" % after_reset)

    # 6) 非法名字（空串 / 带路径分隔符）不崩且返回 None
    bad_cases = ["", "   ", "a/b", "a\\b", ".", "..", "C:\\Windows\\notepad.exe"]
    bad_values = []
    crashed = ""
    for bad in bad_cases:
        try:
            bad_values.append(resolve(bad))
            describe(bad)                    # 也不能崩
        except Exception as e:               # noqa: BLE001
            crashed = "%r -> %s: %s" % (bad, type(e).__name__, e)
            break
    check("非法名字不崩且返回 None",
          not crashed and len(bad_values) == len(bad_cases) and all(v is None for v in bad_values),
          crashed or "全部 None（%d 个）" % len(bad_values))

    # 7) shell 输出过滤：banner 在前、真路径在后，只认最后一条像路径的
    banner = "Now using node v20\nwarning: something\n%s\ntrailing junk: done\n" % sys.executable
    picked = _last_path_like(banner)
    check("login-shell 输出取最后一条路径（过滤 banner）",
          os.path.normcase(picked) == os.path.normcase(sys.executable),
          "_last_path_like -> %r" % (picked,))
    check("login-shell 输出无路径时返回空",
          _last_path_like("banner only\ncommand v1.2 found\n") == "", "空输出")

    # 8) 版本回显（本机解释器，纯本地）
    ver = version_of(sys.executable)
    want_major = "%d." % sys.version_info[0]
    check("版本回显拿到 python 版本", bool(ver) and want_major in ver, "version_of=%r" % (ver,))

    print("-" * 72)
    print("exec_locate selftest：PASS %d / SKIP %d / FAIL %d（共 %d 条）"
          % (stats["PASS"], stats["SKIP"], stats["FAIL"], stats["PASS"] + stats["SKIP"] + stats["FAIL"]))
    return 0 if stats["FAIL"] == 0 else 1


# ---------------------------------------------------------------- CLI
def _build_parser():
    ap = argparse.ArgumentParser(
        description="可执行文件定位：PATH -> 额外目录 -> 登录 shell；找不到时说清试过什么、怎么装")
    ap.add_argument("--find", default="", metavar="NAME", help="要查找的命令名，例如 ffmpeg / python")
    ap.add_argument("--extra", action="append", default=[], metavar="DIR",
                    help="额外搜索目录（可重复；优先级在 PATH 之后、登录 shell 之前）")
    ap.add_argument("--login-shell", "--login", dest="login_shell", action="store_true",
                    help="再问一次登录 shell（unix: zsh -lc；Windows: cmd /c where）")
    ap.add_argument("--no-probe", action="store_true", help="只定位，不跑版本探针（不起额外子进程）")
    ap.add_argument("--json", action="store_true", help="stdout 只输出 JSON（机读）")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网、<3 秒）")
    return ap


def main(argv=None):
    _setup_stdio()
    ap = _build_parser()
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.find:
        ap.error("要么 --selftest，要么给 --find <命令名>")
    path, source, tried = locate(a.find, extra_dirs=a.extra, login_shell=a.login_shell)
    ver = "" if (a.no_probe or not path) else version_of(path)
    if a.json:
        payload = {
            "name": a.find,
            "found": bool(path),
            "path": path or "",
            "source": source,
            "version": ver,
            "tried": [{"step": step, "detail": detail} for step, detail in tried],
            "moduleVersion": __version__,
        }
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    else:
        print(describe(a.find, extra_dirs=a.extra, login_shell=a.login_shell,
                       probe_version=not a.no_probe))
    return 0 if path else 1


if __name__ == "__main__":
    sys.exit(main())
