# -*- coding: utf-8 -*-
"""capmatrix.py — 能力矩阵：声明（declared）与实测（observed）分开记，没探测一律 skipped。

为什么需要它
------------
这条产线依赖一批“环境里应该有”的能力：ffmpeg 的编码器/滤镜、cv2、scipy、
playwright+Chromium、faster-whisper、edge-tts 的词级边界、中文字体、numpy 主版本……
它们有两个撒谎方向，而且都不报错：

  1. **把“文档上有”当成“本机能用”**：README 说 VMAF 门禁依赖 libvmaf，用户机器上的
     ffmpeg 没编 libvmaf，门禁就从来没跑过，报告里却是一行绿——这是把猜的当实测。
  2. **把“没执行”当成“通过”**：探测依赖没装、命令超时、字体路径不存在，只要探测
     没有真的跑出结论，就不是通过，而是 skipped（**skipped 不等于通过**）。

所以每条能力拆成三层，逐层记录来源：
  declared  技能是否声明需要/支持它（声明面：SKILL/README/代码契约）
  source    这个声明结论从哪来：
              official_verified 官方文档核对过；
              observed          本机实测过（参考机器的实测记录在 machine-facts.md）；
              inferred          推断，**没有实测**
  observed  --probe 真跑出来的结果：True / False；没探测就是 None，结论记 skipped。

verified_at 记来源的时间。source=inferred 且没有 verified_at 的 declared 条目会被
enforce_no_decoration 判为 UNVERIFIED_DECLARATION——推断不能冒充实测。

supported 是声明层的期望值：True 期望可用（必需）；False 已知不可用/有硬限制；None 表示
可选或环境相关，缺了走降级路径（降级时该门禁记 skipped，不记 pass）。

不存路径/凭据
-------------
observe() 只保留探测结果的事实摘要：path/exe/token/secret 等键直接丢弃（读都不读），
value/reason 里的本机绝对路径、URL、API key 字样会被脱敏。矩阵会被拷进评审包与日志，
里面不该出现某台机器的目录结构或凭证。

CLI::

    python capmatrix.py --report             # 只看声明与“没探测”(skipped) 的矩阵
    python capmatrix.py --report --json      # 机读
    python capmatrix.py --probe              # 真跑本机探测（单项超时 5s），再叠加成观测
    python capmatrix.py --probe --json
    python capmatrix.py --selftest

退出码：0 无 fail、无 UNVERIFIED_DECLARATION；1 有 fail 或未核验声明（--strict 下
skipped 也算失败）；2 用法错误。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys

# 单项探测的默认超时：最长的一条（playwright 起驱动）本机约 2.3s，5s 留一倍余量。
# 极慢的机器/CI 可设 FILMKIT_CAP_PROBE_TIMEOUT 放宽；仍是"超时=没跑成→skipped"，
# 不会把超时粉饰成 pass。
DEFAULT_PROBE_TIMEOUT_S = 5


def _probe_timeout():
    """探测超时（秒）：默认 5s，允许环境变量覆盖（只用于慢机器，不改变三档语义）。"""
    raw = os.environ.get("FILMKIT_CAP_PROBE_TIMEOUT") or ""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_PROBE_TIMEOUT_S
    if value <= 0:
        return DEFAULT_PROBE_TIMEOUT_S
    return value


# 常量名保留给外部引用（selfcheck/评审脚本可能按它算预算）；实际取值见 _probe_timeout。
PROBE_TIMEOUT_S = DEFAULT_PROBE_TIMEOUT_S

# python 探测跟本文件约定的特殊退出码：3 = 探测跑完且结论“能力缺失”（fail）；
# 4 = 探测依赖没装、探测本身没跑成（skipped，不是 fail）。
PROBE_MISSING = 3
PROBE_ENV_MISSING = 4

OBSERVED = "OBSERVED"
NOT_OBSERVED = "NOT_OBSERVED"
SOURCES = ("official_verified", "observed", "inferred")
REQUIRED_FIELDS = ("id", "name", "declared", "supported", "source", "verified_at", "caveat")

# 声明面 + 来源 + caveat。source 与 verified_at 的写法沿用 platforms.py 的先例：
# 参考机器（Windows 11 / OSGeo4W Python 3.12）的实测记 observed + 年月；换机只认 --probe。
CAPABILITIES = (
    {
        "id": "ffmpeg.core",
        "name": "ffmpeg 可执行（编码 / 解码 / 响度 / 质检的底座）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "参考机器实测 9.1 full_build；同机 PATH 上还有一套 2019 旧版 ffmpeg（缺 xfade），"
                  "混用会给出两个结论——换机或改 FILMKIT_FFMPEG 后必须重跑 --probe。",
    },
    {
        "id": "ffmpeg.libx264",
        "name": "ffmpeg libx264 编码器（成片主编码）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "编码质量基准是 -preset medium -crf 17；硬件编码器（h264_amf 等）不能替代它"
                  "（实测更快但体积大 2.5 倍）。自编译精简版可能没带 libx264。",
    },
    {
        "id": "ffmpeg.aac",
        "name": "ffmpeg 内置 aac 编码器（混音后成片音轨）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "是 native aac，不是 libfdk_aac（参考机器没有 fdk）；采样率/声道必须显式指定，"
                  "默认值随输入变，静默重采样会让响度门禁读数漂移。",
    },
    {
        "id": "ffmpeg.loudnorm",
        "name": "ffmpeg loudnorm 滤镜（EBU R128 两遍法响度归一）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "两遍法必须先测后放；短音频/长静音段的测量值会漂（本仓库按 ±1 LU 判）。"
                  "没有 loudnorm 的构建只能拿 ebur128 手工算增益，读数口径不同。",
    },
    {
        "id": "ffmpeg.libvmaf",
        "name": "ffmpeg libvmaf 滤镜（全片 VMAF / SSIM 门禁）",
        "declared": True,
        "supported": None,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "可选门禁：多数发行版 ffmpeg 默认**不带** libvmaf，缺了 G11 只能记 skipped，"
                  "**skip 不等于画质通过**；模型文件由运行环境提供，矩阵不记录其路径。",
    },
    {
        "id": "ffmpeg.drawtext",
        "name": "ffmpeg drawtext 滤镜（烧字/调试文字）",
        "declared": True,
        "supported": None,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "非主路径（成片文字由 PIL 逐帧绘制）。缺 freetype/fontconfig 时 drawtext 不可用，"
                  "fontfile 必须写显式字体文件而不是别名；text 里的冒号/引号要转义。",
    },
    {
        "id": "py.cv2",
        "name": "opencv-python（cv2）：编码锐度比 / 帧级深检辅助",
        "declared": True,
        "supported": None,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "可选依赖：缺了锐度门禁降级为 skipped（不等于通过）；Windows 上还依赖 VC++ 运行库，"
                  "装得上 pip 包不一定 import 得动。",
    },
    {
        "id": "py.scipy",
        "name": "scipy：音效合成的时间域滤波加速",
        "declared": True,
        "supported": None,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "可选依赖：缺了走 FFT 卷积兜底，数值路径不同——同一份参数未必逐样本一致，"
                  "可复现性结论要说明走的是哪条路。",
    },
    {
        "id": "playwright.chromium",
        "name": "playwright + Chromium（web 引擎逐帧渲染）",
        "declared": True,
        "supported": None,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "可选引擎：只装 pip 包不够，还要 playwright install chromium（本机另可用 Edge）；"
                  "跨会话截图有 ≤4 像素光栅差异，要字节级一致必须开 --deterministic。",
    },
    {
        "id": "py.faster_whisper",
        "name": "faster-whisper（ASR 回读门禁 G12）",
        "declared": True,
        "supported": None,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "可选依赖 + 模型权重需单独下载（不联网环境装不了）；缺了 G12 记 skipped，"
                  "ASR 回读没做就不能声称字幕与旁白一致。",
    },
    {
        "id": "edge_tts.boundary",
        "name": "edge-tts 词级边界（WordBoundary 事件）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "必须显式传 boundary=WordBoundary：默认 SentenceBoundary 拿不到词事件（实测 0 条）。"
                  "TTS 走在线服务，断网/改版会整条链路不可用；7.x 若改参数名，词级时间戳会静默退化。",
    },
    {
        "id": "font.cjk",
        "name": "中文字体（PIL 逐帧绘制的字形来源）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "字体文件不随包分发，按 machine-facts 的候选路径加载；PIL 加载 ttc 必须 index=0"
                  "（index=2 会抛 OSError）；msyhbd 缺 ✓ × ↵ 等字形，别用符号字符画对勾。",
    },
    {
        "id": "numpy.major",
        "name": "numpy 主版本（全部数值计算的运行时）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "参考机器是 2.x；1.x 与 2.x 的 API/类型别名有差异，建议范围必须按实测主版本写。"
                  "矩阵只记录探测到的主版本号，**不据此推断某个次要版本也兼容**。",
    },
    {
        "id": "pillow.imaging",
        "name": "Pillow（PIL 引擎逐帧绘制 / 联系表 / 深检图）",
        "declared": True,
        "supported": True,
        "source": "observed",
        "verified_at": "2026-12",
        "caveat": "PIL 引擎必需；ImageFont.truetype 只认显式字体文件、不依赖 fontconfig；"
                  "大版本升级会改文字度量（textbbox 等），字号核对的基准要跟着重测。",
    },
)

CAPABILITY_IDS = tuple(cap["id"] for cap in CAPABILITIES)

# 本文件所在目录（scripts/）：字体探测要把 filmkit 放进 import 路径，而 python -c 的
# sys.path[0] 是当前工作目录，在包根跑探测时 import filmkit 会失败（探测没跑成→skipped）。
HERE = os.path.dirname(os.path.abspath(__file__))


def _setup_stdio():
    """非 tty（管道/日志/CI）时把 stdout/stderr 切到 UTF-8。

    Windows 控制台默认 GBK，矩阵要打印 ✓/→/中文，不切就乱码甚至 UnicodeEncodeError。
    与仓库其它脚本同一实现：真控制台保持系统编码，只有被重定向才固定 UTF-8。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


# ---------------------------------------------------------------- 观测记录的脱敏
_URL_RE = re.compile(r"https?://\S+")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"']*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"']+")
_POSIX_PATH_RE = re.compile(r"(?<![\w.:/])/(?:[^\s/\"']+/)+[^\s/\"']*")
_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?key|token|secret|password|passwd|cookie)\b\s*[:=]\s*\S+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _sanitise_text(value, limit=160):
    """把一段探测输出压成一行事实摘要：路径/URL/凭据脱敏，超长截断。"""
    text = " ".join(str(value if value is not None else "").split())
    for pattern in (_URL_RE, _WIN_PATH_RE, _UNC_PATH_RE, _POSIX_PATH_RE):
        text = pattern.sub("<redacted>", text)
    text = _SECRET_RE.sub(lambda m: m.group(1) + "=<redacted>", text)
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return text


def _today():
    return datetime.date.today().isoformat()


def observe(probes):
    """把 --probe 真跑出来的结果叠到声明上，返回 observations（只含事实摘要）。

    probes 形如 {capability_id: {"ok": True/False/None, "value"/"reason": "...",
    "observed_at": "YYYY-MM-DD"}}：
      * ok=True  探测跑完且能力可用 → 记 pass；
      * ok=False 探测跑完且能力缺失 → 记 fail（这是观测到的失败，不是“没测”）；
      * ok=None  探测本身没跑成（超时/命令不存在）→ **不入账**，report 里仍是 skipped。
    未知 id 直接忽略（矩阵里没有这条，就不能假装观测过它）。
    只保留 value/reason/observed_at 三个事实字段；path/exe/token 等键不读取，也就不会落盘。
    """
    known = {cap["id"] for cap in CAPABILITIES}
    observations = {}
    for cap_id in sorted(probes or {}):
        if cap_id not in known:
            continue
        raw = probes[cap_id]
        if isinstance(raw, bool):
            raw = {"ok": raw}
        if not isinstance(raw, dict):
            continue
        ok = raw.get("ok")
        if ok is None:
            continue
        ok = bool(ok)
        when = _sanitise_text(raw.get("observed_at") or "", limit=10)
        if not _DATE_RE.match(when):
            when = _today()
        entry = {"observed": True, "ok": ok, "observed_at": when, "value": "", "reason": "",
                 "verification_scope": OBSERVED}
        if ok:
            entry["value"] = _sanitise_text(raw.get("value") or raw.get("detail") or "")
        else:
            entry["reason"] = _sanitise_text(raw.get("reason") or raw.get("detail") or "")
        observations[cap_id] = entry
    return observations


def report(observations=None):
    """把声明 + 观测合成表格行（list of dict，JSON 安全）。

    每行明确 declared / observed / verification_scope / conclusion：
    conclusion 只有 pass / fail / skipped 三档；没探测的记录**永远**是 skipped。
    """
    observations = observations or {}
    rows = []
    for cap in CAPABILITIES:
        obs = observations.get(cap["id"])
        if isinstance(obs, dict) and obs.get("observed"):
            scope = OBSERVED
            observed_flag = bool(obs.get("ok"))
            conclusion = "pass" if observed_flag else "fail"
            detail = _sanitise_text(obs.get("value") or obs.get("reason") or "")
            observed_at = str(obs.get("observed_at") or "")
        else:
            scope = NOT_OBSERVED
            observed_flag = None
            conclusion = "skipped"
            detail = "没探测（skipped 不等于通过）"
            observed_at = ""
        rows.append({
            "id": cap["id"],
            "name": cap["name"],
            "declared": bool(cap["declared"]),
            "supported": cap["supported"],
            "source": cap["source"],
            "verified_at": cap["verified_at"],
            "caveat": cap["caveat"],
            "verification_scope": scope,
            "observed": observed_flag,
            "observed_detail": detail,
            "observed_at": observed_at,
            "conclusion": conclusion,
        })
    return rows


def _expected_text(supported):
    if supported is True:
        return "True"
    if supported is False:
        return "False"
    return "None"


def _observed_text(observed):
    if observed is True:
        return "YES"
    if observed is False:
        return "NO"
    return "-"


def table_lines(rows):
    """人读表格：表头 + 分隔线 + 每条一行（行数 = len(rows) + 2）。"""
    lines = ["%-24s %-8s %-8s %-8s %-13s %-8s %s"
             % ("id", "declared", "expected", "observed", "scope", "结论", "证据")]
    lines.append("-" * 120)
    for row in rows or []:
        lines.append("%-24s %-8s %-8s %-8s %-13s %-8s %s"
                     % (str(row.get("id") or ""),
                        "True" if row.get("declared") else "False",
                        _expected_text(row.get("supported")),
                        _observed_text(row.get("observed")),
                        str(row.get("verification_scope") or ""),
                        str(row.get("conclusion") or ""),
                        _sanitise_text(row.get("observed_detail") or "", limit=70)))
    return lines


def enforce_no_decoration(rows):
    """禁止把“猜的”当“实测的”：declared=True + source=inferred + 无 verified_at → 违规。

    返回违规列表（空 = 干净），每项 {code, id, message}。检查的是**声明来源**，与本次
    是否探测无关：source=inferred 的条目即使 --probe 通过，也只能说明“这次跑通了”，
    不能反过来说当初的声明来自实测。
    """
    violations = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        if not row.get("declared"):
            continue
        if row.get("source") != "inferred":
            continue
        if str(row.get("verified_at") or "").strip():
            continue
        violations.append({
            "code": "UNVERIFIED_DECLARATION",
            "id": str(row.get("id") or "?"),
            "message": "%s：声明为支持，但 source=inferred 且没有 verified_at"
                       "（推断不能当实测：先 --probe 记观测，或补官方核对日期）"
                       % (row.get("id") or "?"),
        })
    return violations


# ---------------------------------------------------------------- 真跑探测
def _ffmpeg_exe():
    return os.environ.get("FILMKIT_FFMPEG") or "ffmpeg"


def _run_probe(argv, needle=None, python_probe=False):
    """执行一条探测命令并归类结果（语义见 observe 的文档）。"""
    try:
        timeout_s = _probe_timeout()
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout_s, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {"ok": False, "reason": "找不到可执行文件（该能力在本机不可用）"}
    except subprocess.TimeoutExpired:
        return {"ok": None,
                "reason": "探测超时（> %ss，没形成观测 → skipped）" % _probe_timeout()}
    except OSError as exc:
        return {"ok": None, "reason": "探测无法执行：%s（→ skipped）" % exc}
    out = (proc.stdout or "").strip()
    if proc.returncode == 0:
        if needle is not None:
            if needle not in out:
                return {"ok": False,
                        "reason": "命令成功但输出里没有 %r（本机构建不含该能力）" % needle}
            return {"ok": True, "value": "命令输出里找到 %r" % needle}
        return {"ok": True, "value": out.splitlines()[0] if out else "ok"}
    if python_probe and proc.returncode == PROBE_ENV_MISSING:
        return {"ok": None, "reason": "探测依赖没装，探测本身没跑成（→ skipped）"}
    detail = out.splitlines()[-1] if out else ("退出码 %d" % proc.returncode)
    verdict = "探测执行了且结论为不可用" if proc.returncode == PROBE_MISSING else "探测执行了但失败"
    return {"ok": False,
            "reason": "%s（退出码 %d）：%s" % (verdict, proc.returncode, detail)}


def _probe_ffmpeg_version():
    return _run_probe([_ffmpeg_exe(), "-hide_banner", "-version"])


def _probe_ffmpeg_encoders(needle):
    return _run_probe([_ffmpeg_exe(), "-hide_banner", "-encoders"], needle=needle)


def _probe_ffmpeg_filters(needle):
    return _run_probe([_ffmpeg_exe(), "-hide_banner", "-filters"], needle=needle)


def _python_probe(code, needle=None, extra_args=None):
    argv = [sys.executable, "-c", code]
    if extra_args:
        argv.extend([str(arg) for arg in extra_args])
    return _run_probe(argv, needle=needle, python_probe=True)


_PY_CV2 = "import cv2; print('cv2 ' + cv2.__version__)"
_PY_SCIPY = "import scipy; print('scipy ' + scipy.__version__)"
_PY_NUMPY = ("import numpy; print('numpy ' + numpy.__version__"
             " + ' major ' + numpy.__version__.split('.')[0])")
_PY_PILLOW = "import PIL; print('Pillow ' + PIL.__version__)"
_PY_FASTER_WHISPER = ("import faster_whisper; print('faster-whisper '"
                      " + str(getattr(faster_whisper, '__version__', '?')))")

# edge-tts：boundary 参数整条链路都在它上面；查签名比查版本号更接近真实风险。
_PY_EDGE_TTS = "\n".join((
    "import inspect, sys",
    "try:",
    "    import edge_tts",
    "except Exception:",
    "    sys.exit(3)",
    "try:",
    "    params = inspect.signature(edge_tts.Communicate.__init__).parameters",
    "except (TypeError, ValueError):",
    "    sys.exit(3)",
    "has = 'boundary' in params",
    "print('edge-tts ' + str(getattr(edge_tts, '__version__', '?')) + ' boundary=' + str(has))",
    "sys.exit(0 if has else 3)",
))

# playwright：只验浏览器二进制在不在，不真起页面（起页面是 webengine 自己的自检）。
_PY_PLAYWRIGHT = "\n".join((
    "import os, sys",
    "try:",
    "    from playwright.sync_api import sync_playwright",
    "except Exception:",
    "    sys.exit(3)",
    "try:",
    "    with sync_playwright() as pw:",
    "        exe = pw.chromium.executable_path",
    "except Exception:",
    "    sys.exit(4)",
    "if not exe or not os.path.isfile(exe):",
    "    print('Chromium 可执行不存在（需 playwright install chromium）')",
    "    sys.exit(3)",
    "print('playwright + Chromium 可用（路径不记录）')",
))

# 中文字体：按 filmkit 的候选路径逐个尝试 PIL 加载（单一真源在 filmkit.FONT_CANDIDATES）。
_PY_CJK_FONT = "\n".join((
    "import os, sys",
    "sys.path.insert(0, sys.argv[1])",
    "try:",
    "    import filmkit",
    "    from PIL import ImageFont",
    "except Exception:",
    "    sys.exit(4)",
    "cands = []",
    "for paths in filmkit.FONT_CANDIDATES.values():",
    "    for path in paths:",
    "        if path not in cands:",
    "            cands.append(path)",
    "for path in cands:",
    "    if not os.path.isfile(path):",
    "        continue",
    "    try:",
    "        ImageFont.truetype(path, 24, index=0)",
    "    except Exception:",
    "        continue",
    "    print('CJK 字体可加载（路径不记录）')",
    "    sys.exit(0)",
    "sys.exit(3)",
))

PROBES = {
    "ffmpeg.core": _probe_ffmpeg_version,
    "ffmpeg.libx264": lambda: _probe_ffmpeg_encoders("libx264"),
    "ffmpeg.aac": lambda: _probe_ffmpeg_encoders(" aac "),
    "ffmpeg.loudnorm": lambda: _probe_ffmpeg_filters("loudnorm"),
    "ffmpeg.libvmaf": lambda: _probe_ffmpeg_filters("libvmaf"),
    "ffmpeg.drawtext": lambda: _probe_ffmpeg_filters("drawtext"),
    "py.cv2": lambda: _python_probe(_PY_CV2),
    "py.scipy": lambda: _python_probe(_PY_SCIPY),
    "playwright.chromium": lambda: _python_probe(_PY_PLAYWRIGHT),
    "py.faster_whisper": lambda: _python_probe(_PY_FASTER_WHISPER),
    "edge_tts.boundary": lambda: _python_probe(_PY_EDGE_TTS),
    "font.cjk": lambda: _python_probe(_PY_CJK_FONT, extra_args=[HERE]),
    "numpy.major": lambda: _python_probe(_PY_NUMPY),
    "pillow.imaging": lambda: _python_probe(_PY_PILLOW),
}


def run_probes(ids=None):
    """真跑本机探测，返回 {id: {ok/value/reason}}；单条异常不影响其余条目。"""
    wanted = list(ids) if ids else list(CAPABILITY_IDS)
    results = {}
    for cap_id in wanted:
        probe = PROBES.get(cap_id)
        if probe is None:
            continue
        try:
            results[cap_id] = probe()
        except Exception as exc:                            # noqa: BLE001
            results[cap_id] = {"ok": None, "reason": "探测函数异常：%s（→ skipped）" % exc}
    return results


def _summary(rows, violations):
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    for row in rows or []:
        key = row.get("conclusion")
        if key in counts:
            counts[key] += 1
    return {"pass": counts["pass"], "fail": counts["fail"], "skipped": counts["skipped"],
            "unverified_declarations": len(violations or [])}


def _summary_text(rows, violations):
    stats = _summary(rows, violations)
    text = "PASS %d / FAIL %d / SKIPPED %d（skipped = 这次没探测，不等于通过）" % (
        stats["pass"], stats["fail"], stats["skipped"])
    if violations:
        text += "\n未核验声明 %d 条：推断当实测不算通过，先 --probe 或补官方核对日期" % len(violations)
    return text


def _exit_code(rows, violations, strict):
    if any(row.get("conclusion") == "fail" for row in rows or []):
        return 1
    if violations:
        return 1
    if strict and any(row.get("conclusion") == "skipped" for row in rows or []):
        return 1
    return 0


def _selftest():
    """内置回归：声明/观测/三档结论的语义边界。"""
    passed = [0]
    failed = []

    def check(name, fn):
        try:
            fn()
        except AssertionError as exc:
            failed.append(name)
            print("FAIL %s  -> %s" % (name, exc))
        except Exception as exc:                            # noqa: BLE001
            failed.append(name)
            print("FAIL %s  -> 异常 %s: %s" % (name, type(exc).__name__, exc))
        else:
            passed[0] += 1
            print("PASS %s" % name)

    def t_fields_complete():
        ids = [cap["id"] for cap in CAPABILITIES]
        assert len(CAPABILITIES) >= 12, "真实条目至少 12 条，当前 %d" % len(CAPABILITIES)
        assert len(ids) == len(set(ids)), "id 必须唯一"
        for cap in CAPABILITIES:
            missing = [key for key in REQUIRED_FIELDS if key not in cap]
            assert not missing, (cap.get("id"), missing)
            assert isinstance(cap["declared"], bool), cap["id"]
            assert cap["supported"] in (True, False, None), cap["id"]
            assert cap["source"] in SOURCES, (cap["id"], cap["source"])
            assert str(cap["caveat"]).strip(), "每条能力必须写清 caveat：%s" % cap["id"]
        assert enforce_no_decoration(CAPABILITIES) == [], "默认矩阵不许有未核验声明"

    def t_inferred_declared_caught():
        bad = [{"id": "x", "declared": True, "source": "inferred", "verified_at": ""}]
        violations = enforce_no_decoration(bad)
        assert len(violations) == 1, violations
        assert violations[0]["code"] == "UNVERIFIED_DECLARATION", violations
        clean = [
            {"id": "a", "declared": True, "source": "inferred", "verified_at": "2026-12"},
            {"id": "b", "declared": False, "source": "inferred", "verified_at": ""},
            {"id": "c", "declared": True, "source": "official_verified", "verified_at": ""},
            {"id": "d", "declared": True, "source": "observed", "verified_at": "2026-12"},
        ]
        assert enforce_no_decoration(clean) == [], "这些都不该被抓"

    def t_observe_overlay():
        probes = {"ffmpeg.libx264": {"ok": True, "value": "libx264 H.264"},
                  "py.cv2": {"ok": True}}
        observations = observe(probes)
        assert set(observations) == {"ffmpeg.libx264", "py.cv2"}, observations
        entry = observations["ffmpeg.libx264"]
        assert entry["observed"] is True and entry["ok"] is True, entry
        rows = {row["id"]: row for row in report(observations)}
        assert rows["ffmpeg.libx264"]["conclusion"] == "pass", rows["ffmpeg.libx264"]
        assert rows["ffmpeg.libx264"]["verification_scope"] == OBSERVED, rows["ffmpeg.libx264"]
        assert rows["py.cv2"]["observed"] is True, rows["py.cv2"]

    def t_unprobed_skipped():
        rows = report({})
        assert len(rows) == len(CAPABILITIES), len(rows)
        for row in rows:
            assert row["conclusion"] == "skipped", row
            assert row["verification_scope"] == NOT_OBSERVED, row
            assert row["observed"] is None, row

    def t_observed_pass():
        rows = {row["id"]: row for row in
                report(observe({"ffmpeg.aac": {"ok": True, "value": "aac AAC"}}))}
        assert rows["ffmpeg.aac"]["conclusion"] == "pass", rows["ffmpeg.aac"]

    def t_observed_fail():
        rows = {row["id"]: row for row in
                report(observe({"ffmpeg.libvmaf": {"ok": False, "reason": "filters 里没有 libvmaf"}}))}
        row = rows["ffmpeg.libvmaf"]
        assert row["conclusion"] == "fail", row
        assert row["observed"] is False, row
        assert "libvmaf" in row["observed_detail"], row

    def t_unrun_probe_dropped():
        assert observe({"ffmpeg.core": {"ok": None, "reason": "探测超时"}}) == {}, \
            "没跑成的探测不入账，report 里保持 skipped"
        assert observe({"no.such.cap": {"ok": True}}) == {}, "未知 id 不能混进矩阵"

    def t_no_paths_or_credentials():
        observations = observe({"ffmpeg.core": {
            "ok": True,
            "value": r"C:\tools\ffmpeg\bin\ffmpeg.exe token=sk-abc123 https://example.com/x",
            "path": r"C:\tools\ffmpeg\bin\ffmpeg.exe",
            "exe": "ffmpeg.exe",
        }})
        entry = observations["ffmpeg.core"]
        text = entry["value"]
        assert "C:" not in text and "sk-abc123" not in text and "example.com" not in text, text
        assert "path" not in entry and "exe" not in entry, entry

    def t_json_roundtrip():
        rows = report(observe({"py.scipy": {"ok": True, "value": "scipy 1.18"}}))
        assert json.loads(json.dumps(rows, ensure_ascii=False)) == rows, "行 JSON 往返必须一致"
        payload = {"capabilities": rows, "violations": enforce_no_decoration(rows)}
        assert json.loads(json.dumps(payload, ensure_ascii=False))["capabilities"] == rows

    def t_table_rows():
        rows = report(observe({"numpy.major": {"ok": True, "value": "numpy 2.5"}}))
        lines = table_lines(rows)
        assert len(lines) == len(CAPABILITIES) + 2, len(lines)
        assert all(row["conclusion"] in ("pass", "fail", "skipped") for row in rows)

    def t_probe_coverage():
        assert set(PROBES) == set(CAPABILITY_IDS), "每条能力都要有探测方式，否则永远是 skipped"
        assert DEFAULT_PROBE_TIMEOUT_S <= 5, DEFAULT_PROBE_TIMEOUT_S

    def t_scope_values():
        scopes = {row["verification_scope"] for row in report({})}
        assert scopes == {NOT_OBSERVED}, scopes
        scopes = {row["verification_scope"] for row in report(observe({"py.cv2": {"ok": True}}))}
        assert scopes == {NOT_OBSERVED, OBSERVED}, scopes

    for name, fn in [
        ("矩阵字段齐全且默认声明无装饰", t_fields_complete),
        ("inferred 声明被抓 UNVERIFIED_DECLARATION", t_inferred_declared_caught),
        ("observed 叠加：pass + OBSERVED", t_observe_overlay),
        ("没探测记 skipped 而不是通过", t_unprobed_skipped),
        ("探测通过记 pass", t_observed_pass),
        ("探测失败记 fail（不是 skipped）", t_observed_fail),
        ("探测没跑成不入账（仍 skipped）", t_unrun_probe_dropped),
        ("观测记录不存路径/凭据", t_no_paths_or_credentials),
        ("报告 JSON 往返一致", t_json_roundtrip),
        ("表格行数 = 条目数 + 表头 + 分隔线", t_table_rows),
        ("每条能力都有探测方式", t_probe_coverage),
        ("verification_scope 只有两档", t_scope_values),
    ]:
        check(name, fn)
    print("-" * 60)
    print("PASS %d / FAIL %d（共 %d 条）" % (passed[0], len(failed), passed[0] + len(failed)))
    return 0 if not failed else 1


def _build_parser():
    ap = argparse.ArgumentParser(
        description="能力矩阵（声明 vs 观测）：declared / source / observed 分离，没探测一律 skipped")
    ap.add_argument("--report", action="store_true",
                    help="打印能力矩阵报告（没探测的条目记 skipped，不等于通过）")
    ap.add_argument("--probe", action="store_true",
                    help="真跑本机探测（ffmpeg / python import / 字体加载，单项超时 %ds），再叠加观测"
                         % PROBE_TIMEOUT_S)
    ap.add_argument("--json", action="store_true", help="机读输出（与 --report/--probe 同用）")
    ap.add_argument("--strict", action="store_true", help="把 skipped 也算失败（确认真的全测过）")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网）")
    return ap


def main(argv=None):
    _setup_stdio()
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.report and not args.probe:
        ap.print_help()
        return 0
    probes = run_probes() if args.probe else {}
    observations = observe(probes)
    rows = report(observations)
    violations = enforce_no_decoration(rows)
    if args.json:
        payload = {
            "capabilities": rows,
            "observations": observations,
            "violations": violations,
            "summary": _summary(rows, violations),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        if args.probe:
            print("本机探测（单项超时 %ds）：" % PROBE_TIMEOUT_S)
            for cap_id in sorted(probes):
                result = probes[cap_id] or {}
                if result.get("ok") is True:
                    state = "pass"
                elif result.get("ok") is False:
                    state = "fail"
                else:
                    state = "skipped（没跑成）"
                detail = _sanitise_text(result.get("value") or result.get("reason") or "")
                print("  %-24s %-16s %s" % (cap_id, state, detail))
            print("")
        print("能力矩阵（declared=声明；observed=本机实测；没探测一律 skipped，不等于通过）")
        for line in table_lines(rows):
            print(line)
        print("")
        print(_summary_text(rows, violations))
        for violation in violations:
            print("  [%s] %s" % (violation["code"], violation["message"]))
    return _exit_code(rows, violations, args.strict)


if __name__ == "__main__":
    sys.exit(main())
