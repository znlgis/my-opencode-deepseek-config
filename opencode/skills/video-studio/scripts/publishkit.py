# -*- coding: utf-8 -*-
"""publishkit.py — 本地发布物料生成：多平台文案矩阵 + 竖屏/横屏封面 + 规格表 + 校验清单（不联网、不上传）。

用法：
  python publishkit.py cover  --film film.json --work work --out out/publish [--title "覆盖标题"]
  python publishkit.py kit    --film film.json --work work --out out/publish
  python publishkit.py matrix --film film.json --work work --out out/publish [--platforms douyin,bilibili]
  python publishkit.py all    --film film.json --work work --out out/publish
  python publishkit.py verify --film film.json --work work --out out/publish

只复用 film.json 的标题/行文本、work/timeline.json 的时间与 work/design.json 的配色；
成片文件不会被改动。平台规格（尺寸/时长/安全区/来源档位）只从 platforms.py 取，不另造官方数值；
平台侧「标题多长、话题几个」属于编辑建议（editorial.heuristic=true），不是平台官方限制。

封面字体优先使用工程内随附的 Noto Serif/Sans SC（OFL-1.1），依次查找：
  1) 环境变量 VSTUDIO_COVER_FONT / VSTUDIO_COVER_FONT_SANS；
  2) design.visual.cover.font（字符串路径或 {"serif":..., "sans":...}）；
  3) work 目录及上级目录的 assets/fonts/NotoSerifSC-VF.ttf、NotoSansSC-VF.ttf；
  4) 回退 filmkit 默认字体链（历史行为）。
标题按词/标点边界折行（中英混排不拆词），不再用按字硬切。

2026-12 P1-8 扩展（MoneyPrinterTurbo / code-video-showcase 思想，净室重写）：
  * 竖屏 9:16 封面（1080x1920）与各平台画布封面；
  * 平台键控文案矩阵 douyin/xiaohongshu/shipinhao/kuaishou/bilibili（标题/简介/章节/话题标签）；
  * 封面帧（从成片抽一帧，缺 ffmpeg/成片时如实记 skipped，不伪造）+ 单页规格表 publish-spec.md；
  * publish-manifest.json 校验清单：每个新产物带 sha256/大小，且绑定 film/timeline 哈希；
    `verify` 时 film/timeline 或任一产物变化即判 stale，缺失/缺 film/timeline 一律失败关闭（不写伪物料）。
  * 旧 B 站默认行为（1920x1080 / 1146x717、bilibili-publish.json/.md、verify_kit）保持不变。
"""
from __future__ import annotations
import argparse
import datetime
import hashlib
import json
import math
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

VERIFY_SCHEMA = 1
MATRIX_SCHEMA = 1
MANIFEST_SCHEMA = 1

# 发布矩阵的平台键（对外稳定）。shipinhao 走 platforms.py 的别名 -> wechat-channels，规格只有一份真源。
MATRIX_PLATFORMS = ("douyin", "xiaohongshu", "shipinhao", "kuaishou", "bilibili")

# 编辑建议档位：全是本项目启发式（heuristic），**不是平台官方限制**，输出里逐条标注。
# 官方/二手规格（尺寸、最大时长、安全区、source/verified_at）只来自 platforms.py。
EDITORIAL = {
    "douyin": {"title_max": 30, "topics_max": 5, "chapters_in_desc": False, "hook_first": True},
    "xiaohongshu": {"title_max": 20, "topics_max": 6, "chapters_in_desc": False, "hook_first": True},
    "shipinhao": {"title_max": 24, "topics_max": 4, "chapters_in_desc": False, "hook_first": False},
    "kuaishou": {"title_max": 24, "topics_max": 4, "chapters_in_desc": False, "hook_first": False},
    "bilibili": {"title_max": 80, "topics_max": 6, "chapters_in_desc": True, "hook_first": False},
}
EDITORIAL_NOTE = "标题长度/话题数量/简介结构为本项目启发式编辑建议（heuristic），不是平台官方限制；官方/二手规格见 spec 与 platforms.py"


class PublishError(ValueError):
    """发布物料输入不合法（缺/坏 film、timeline、章节映射等）——结构化失败，不写伪物料。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)

    def as_dict(self):
        return {"ok": False, "error": self.code, "message": self.message}


def _load(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
    except OSError:
        return ""
    return h.hexdigest()


def _atomic_write_text(path, text):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = "%s.part-%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return path


def _now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


LINES_NOTE = {
    "draw": "画面由代码逐帧绘制（零素材线），旁白为本地/合成语音，配乐与音效为程序合成或授权素材；具体以片尾与工程素材清单为准。",
    "footage": "画面来自素材剪辑线（footage.json 登记的授权素材与 EDL），旁白为本地/合成语音，配乐与音效为程序合成或授权素材；具体以片尾与工程素材清单为准。",
    "hybrid": "画面来自混合线：素材剪辑打底 + 小面积代码图文叠层（footage.json/overlay.json），旁白为本地/合成语音，配乐与音效为程序合成或授权素材；具体以片尾与工程素材清单为准。",
    "unknown": "画面来源以片尾与工程素材清单为准（未能确认产线：work/intake.json 缺 mode.resolved）；旁白/配乐为程序合成或授权素材。",
    "series": "本片为系列合集（各集独立成片、统一风格锚点）；画面来源与素材授权以各集片尾与工程素材清单为准。",
}


def _production_line(work):
    """产线 -> draw / footage / hybrid / unknown。优先 work/intake.json 的 mode.resolved；
    读不到就 unknown——绝不默认声称“画面由代码逐帧绘制”。"""
    d = _load(os.path.join(str(work or "work"), "intake.json"), default=None)
    if isinstance(d, dict):
        m = d.get("mode") if isinstance(d.get("mode"), dict) else {}
        resolved = str(m.get("resolved") or "").strip().lower()
        if resolved in ("draw", "footage", "hybrid"):
            return resolved
    return "unknown"


def _strict_film(film_path, title_override=""):
    """读 film.json（或 --film 指定的同契约 JSON）并严格校验 -> (doc, path)。

    缺/坏/无 title/lines 一律抛 PublishError：以前 _load(..., {}) 回落空 dict 会产出
    标题“未命名视频”、简介“画面由代码逐帧绘制”的伪物料（素材线没有 film.json 时尤其误导）。
    """
    if not film_path:
        raise PublishError("film_missing", "没有 film.json：发布物料必须基于真实剧本，不能生成“未命名视频”")
    p = str(film_path)
    if not os.path.isfile(p):
        raise PublishError("film_missing", "找不到 film.json：%s（发布物料必须基于真实剧本；素材线请显式传 --film footage.json）" % p)
    try:
        with open(p, encoding="utf-8") as fh:
            film = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PublishError("film_invalid_json", "film.json 读不了或不是合法 JSON：%s" % str(exc)[:160]) from None
    if not isinstance(film, dict):
        raise PublishError("film_invalid", "film.json 顶层必须是对象")
    if not str(film.get("title") or "").strip() and not str(title_override or "").strip():
        raise PublishError("film_title_missing", "film.json 缺 title（封面会生成“未命名视频”伪物料）")
    lines = film.get("lines")
    if not isinstance(lines, list) or not lines or not any(isinstance(x, dict) for x in lines):
        raise PublishError("film_lines_missing", "film.json 没有可用的 lines[]（发布要点/章节无从提炼）")
    return film, p


def _strict_timeline(work):
    """读 work/timeline.json 并严格校验 -> timeline dict。缺/坏/total 非正数一律抛错。"""
    p = os.path.join(str(work or "work"), "timeline.json")
    if not os.path.isfile(p):
        raise PublishError("timeline_missing", "找不到 %s：没有实测时长/场景起点，不能产出 00:00 的假章节" % p)
    try:
        with open(p, encoding="utf-8") as fh:
            tl = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PublishError("timeline_invalid_json", "timeline.json 读不了或不是合法 JSON：%s" % str(exc)[:160]) from None
    if not isinstance(tl, dict):
        raise PublishError("timeline_invalid", "timeline.json 顶层必须是对象")
    try:
        total = float(tl.get("total"))
    except (TypeError, ValueError):
        total = 0.0
    if not math.isfinite(total) or total <= 0:
        raise PublishError("timeline_total_invalid", "timeline.json 的 total=%r 不是正数：时长不可信" % (tl.get("total"),))
    rows_key = "scenes" if isinstance(tl.get("scenes"), list) else "lines"
    rows = tl.get(rows_key)
    if rows is None or not isinstance(rows, list):
        raise PublishError("timeline_invalid", "timeline.json 缺 scenes/lines 数组：章节起点无从核对")
    return tl


def _start_by_id(timeline):
    """timeline 场景/句子 id -> start（写实线 scenes[] 与素材线 lines[] 两种形态）。"""
    rows = timeline.get("scenes") if isinstance(timeline.get("scenes"), list) else timeline.get("lines")
    out = {}
    for sc in rows or []:
        if not isinstance(sc, dict) or sc.get("id") is None:
            continue
        st = sc.get("start")
        if isinstance(st, bool) or not isinstance(st, (int, float)) or not math.isfinite(float(st)) or float(st) < 0:
            continue
        out[str(sc.get("id"))] = float(st)
    return out


def _verification(film_path, work, film, timeline, line, chapters, platform="bilibili"):
    tl_path = os.path.join(str(work or "work"), "timeline.json")
    return {"schema": VERIFY_SCHEMA, "filmSha256": _sha256_file(film_path),
            "timelineSha256": _sha256_file(tl_path), "line": line,
            "title": str(film.get("title") or ""),
            "duration_seconds": round(float(timeline.get("total")), 2),
            "chapter_count": len(chapters), "platform": platform}


def verify_kit(film_path, work, out_dir):
    """核对已有 bilibili-publish.json 是否对应当前 film/timeline -> dict(state, stale, reason)。

    state: verified（与当前材料一致）/ stale（verification 与当前材料不一致或清单不合法）/
    unverified（旧版/外部产物或非 JSON，无法核对）。文件缺失由调用方先查。"""
    p = os.path.join(str(out_dir), "bilibili-publish.json")
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        return {"state": "unverified", "stale": [], "reason": "bilibili-publish.json 不是可解析 JSON：%s" % str(exc)[:120]}
    if not isinstance(doc, dict) or doc.get("ok") is not True or doc.get("kind") != "kit":
        return {"state": "stale", "stale": ["bilibili-publish.json(ok/kind 不合法)"],
                "reason": "发布文案清单自报非 ok 或结构不对"}
    v = doc.get("verification")
    if not isinstance(v, dict):
        return {"state": "unverified", "stale": [],
                "reason": "旧版/外部发布物料没有 verification 块（无法核对与当前 film/timeline 一致）"}
    if not film_path or not os.path.isfile(str(film_path)):
        return {"state": "stale", "stale": ["film.json(缺失，无法核对发布物料)"],
                "reason": "找不到当前 film.json，发布文案不可验证（%s）" % film_path}
    tl_path = os.path.join(str(work or "work"), "timeline.json")
    stale = []
    if v.get("filmSha256") != _sha256_file(film_path):
        stale.append("bilibili-publish.json(film 已变化)")
    if not os.path.isfile(tl_path) or v.get("timelineSha256") != _sha256_file(tl_path):
        stale.append("bilibili-publish.json(timeline 已变化/缺失)")
    try:
        cur_total = round(float((_load(tl_path, {}) or {}).get("total")), 2)
    except (TypeError, ValueError):
        cur_total = None
    if cur_total != v.get("duration_seconds"):
        stale.append("bilibili-publish.json(duration 与 timeline 不一致)")
    if stale:
        return {"state": "stale", "stale": stale,
                "reason": "发布物料生成后 film/timeline 已变化，需重跑 make publish-kit + cover：%s" % "；".join(stale)}
    return {"state": "verified", "stale": [], "reason": ""}


def _hex(c, default):
    if isinstance(c, str) and c.startswith("#"):
        return c
    if isinstance(c, (list, tuple)) and len(c) >= 3:
        return "#%02x%02x%02x" % tuple(int(max(0, min(255, v))) for v in c[:3])
    return default


def _palette(design):
    vis = design.get("visual") if isinstance(design, dict) else {}
    pal = (vis or {}).get("palette") if isinstance(vis, dict) else {}
    if not isinstance(pal, dict):
        pal = {}
    bg = _hex(pal.get("bg"), "#0d1117")
    ink = _hex(pal.get("ink"), "#f2f5f7")
    accent = _hex(pal.get("accent"), "#4ea1ff")
    accent2 = _hex(pal.get("accent2"), "#ffb454")
    muted = _hex(pal.get("muted"), "#9aa7b4")
    return bg, ink, accent, accent2, muted


def _rgb(s):
    s = s.lstrip("#")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


# ---------------------------------------------------------------- 字体与折行
def _cover_font_paths(work, design=None, override=None):
    """返回 {"serif": path|None, "sans": path|None}。缺字体不报错，回退 filmkit 默认链。"""
    out = {"serif": None, "sans": None}
    env = {"serif": os.environ.get("VSTUDIO_COVER_FONT") or "",
           "sans": os.environ.get("VSTUDIO_COVER_FONT_SANS") or os.environ.get("VSTUDIO_COVER_FONT") or ""}
    vis = (design or {}).get("visual") if isinstance(design, dict) else {}
    cfg = ((vis or {}).get("cover") or {}).get("font") if isinstance(vis, dict) else None
    if isinstance(cfg, str):
        cfg = {"serif": cfg, "sans": cfg}
    if not isinstance(cfg, dict):
        cfg = {}
    if override:
        cfg = dict(cfg, serif=override)
    wd = os.path.abspath(work or "work")
    cand = []
    for base in (wd, os.path.dirname(wd), os.path.dirname(os.path.dirname(wd))):
        cand.append(os.path.join(base, "assets", "fonts"))
    names = {"serif": ("NotoSerifSC-VF.ttf", "NotoSerifSC-Regular.ttf", "NotoSerifCJKsc-Regular.otf"),
             "sans": ("NotoSansSC-VF.ttf", "NotoSansSC-Regular.ttf", "NotoSansCJKsc-Regular.otf")}
    for fam in ("serif", "sans"):
        for c in (env.get(fam), cfg.get(fam)):
            if c and os.path.isfile(c):
                out[fam] = c
                break
        if out[fam]:
            continue
        for d in cand:
            for n in names[fam]:
                q = os.path.join(d, n)
                if os.path.isfile(q):
                    out[fam] = q
                    break
            if out[fam]:
                break
    return out


def _font(fonts, K, size, weight="bold", family="serif"):
    """优先加载随附的 Noto VF；无可用字体时回退 filmkit.font。"""
    path = (fonts or {}).get(family) or (fonts or {}).get("sans")
    if not path:
        return K.font(int(size), weight, family)
    key = (str(path), int(size), str(weight))
    cache = getattr(K, "_font_cache", None)
    if isinstance(cache, dict) and key in cache:
        return cache[key]
    from PIL import ImageFont
    try:
        f = ImageFont.truetype(path, int(size), index=0)
        try:
            axes = {"bold": 700, "reg": 400, "light": 300}
            f.set_variation_by_axes([axes.get(str(weight), 400)])
        except Exception:                              # noqa: BLE001
            pass
        if isinstance(cache, dict):
            cache[key] = f
        return f
    except Exception:                                  # noqa: BLE001
        return K.font(int(size), weight, family)


def _tokens(text):
    """把标题切成不可拆的最小单位：英文/数字连写为一个 token，中文按标点/单字。"""
    out = []
    for m in re.finditer(r"\s+|[A-Za-z0-9][A-Za-z0-9._\-+]*|[\u4e00-\u9fff]|[^\sA-Za-z0-9\u4e00-\u9fff]", text):
        out.append(m.group(0))
    return out


def _text_width(draw, s, font):
    try:
        return float(draw.textlength(s, font=font))
    except Exception:                                  # noqa: BLE001
        return float(font.getlength(s))


def _wrap_title(text, draw, font, max_w, max_lines=3):
    """按词/标点边界折行；长 token（超宽英文/中文串）再按字符折。优先词边界，绝不把“更新/了什么”拆开。"""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return []
    # 优先在自然边界（空格、·、：、，等）处分段；不足两段时再按 token 累积。
    def greedy(tokens):
        lines, cur = [], ""
        for tok in tokens:
            trial = cur + tok
            if not cur or _text_width(draw, trial.strip(), font) <= max_w:
                cur = trial
                continue
            # 空白 token 不放到新行行首
            if tok.isspace():
                lines.append(cur.rstrip())
                cur = ""
            else:
                lines.append(cur.rstrip())
                cur = tok.lstrip() if tok.isspace() else tok
        if cur.strip():
            lines.append(cur.rstrip())
        return lines
    toks = []
    for t in _tokens(text):
        if toks and t.isspace():
            toks.append(t)
        elif t.isspace():
            toks.append(" ")
        else:
            toks.append(t)
    # 中文没有空格，给连续中文一个断点机会：每 4–6 字成一组，避免整句塞一行或单字成行。
    grouped = []
    run = ""
    for t in toks:
        if re.match(r"^[\u4e00-\u9fff]$", t):
            run += t
            if len(run) >= 5:
                grouped.append(run); run = ""
        else:
            if run:
                grouped.append(run); run = ""
            grouped.append(t)
    if run:
        grouped.append(run)
    lines = greedy(grouped)
    # 仍超宽（如超长英文 token）：按字符硬折
    fixed = []
    for ln in lines:
        if _text_width(draw, ln, font) <= max_w:
            fixed.append(ln); continue
        cur = ""
        for ch in ln:
            if cur and _text_width(draw, cur + ch, font) > max_w:
                fixed.append(cur); cur = ch
            else:
                cur += ch
        if cur:
            fixed.append(cur)
    # 超过 max_lines 时返回全部行：由 _fit_lines 换更小字号重排；正常短标题不会超。
    return fixed


def _fit_lines(text, K, sizes, max_w, weight="bold", fonts=None, family="serif", max_lines=3):
    """选最大可用字号；按词边界折行（不再按字硬切）。max_lines 默认 3（历史行为），竖屏可放宽。"""
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGB", (8, 8), (0, 0, 0)))
    for size in sizes:
        f = _font(fonts, K, size, weight, family)
        lines = _wrap_title(text, d, f, max_w, max_lines=max_lines)
        if lines and len(lines) <= max_lines:
            return lines, size
    size = sizes[-1]
    f = _font(fonts, K, size, weight, family)
    lines = _wrap_title(text, d, f, max_w, max_lines=max_lines)
    # 最小字号仍超行数：把末行起的剩余内容并到末行（宁可窄一点也不能丢字）。
    return (lines[:max_lines - 1] + ["".join(lines[max_lines - 1:])] if len(lines) > max_lines else lines), size


def _fit_vertical_title(text, K, sizes, max_w, max_h, fonts=None, family="serif", max_lines=4):
    """竖屏标题排版：同时满足「≤ max_lines 行」与「总行高 ≤ max_h」，避免压到底部时长角标/要点。"""
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGB", (8, 8), (0, 0, 0)))
    best = None
    for size in sizes:
        f = _font(fonts, K, size, "bold", family)
        lines = _wrap_title(text, d, f, max_w, max_lines=max_lines)
        lh = int(size * 1.22)
        if lines and len(lines) <= max_lines and len(lines) * lh <= max_h:
            return lines, size
        if best is None:
            best = (lines, size)
    lines, size = best if best else ([], sizes[-1])
    if len(lines) > max_lines:
        lines = lines[:max_lines - 1] + ["".join(lines[max_lines - 1:])]
    return lines, size


def _fit_multi(text, K, size, max_w, max_lines=2, weight="reg", fonts=None, family="sans"):
    """小字（副标/要点）折行：固定字号，按词边界折行，超行数截断并加省略号。"""
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGB", (8, 8), (0, 0, 0)))
    f = _font(fonts, K, size, weight, family)
    lines = _wrap_title(text, d, f, max_w, max_lines=max_lines)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][:-1] + "…" if lines[-1] else lines[-1]
    return lines


def _total_of(timeline):
    total = 0.0
    if isinstance(timeline, dict):
        try:
            total = float(timeline.get("total") or timeline.get("duration") or 0.0)
        except (TypeError, ValueError):
            total = 0.0
    if total <= 0 and isinstance(timeline, dict):
        for sc in timeline.get("scenes") or []:
            try:
                total = max(total, float(sc.get("end") or 0.0))
            except (TypeError, ValueError):
                pass
    return total


def render_cover(film, design, timeline, size, title_override="", out_path="", fonts=None, work=None,
                 kicker="", safe_area=None):
    """渲染一张封面。横屏保持历史布局（1920x1080 / 1146x717 等）；竖屏（h > w）走独立竖屏布局。

    kicker 缺省 "BILIBILI · 视频简介"（历史行为）；竖屏调用方应显式传平台眉标。
    safe_area 可选 {top_pct,bottom_pct,left_pct,right_pct}（来自 platforms.py 的平台安全区经验值），
    竖屏时用来约束标题/角标不落进状态栏与底部文案区。"""
    from PIL import Image, ImageDraw
    import filmkit as K
    w, h = size
    bg, ink, accent, accent2, muted = _palette(design)
    bg_rgb = _rgb(bg)
    img = Image.new("RGB", (w, h), bg_rgb)
    d = ImageDraw.Draw(img, "RGBA")
    title = str(title_override or film.get("title") or "未命名视频")
    lines = film.get("lines") or []
    sub = ""
    for ln in lines:
        if isinstance(ln, dict):
            sub = str(ln.get("kicker") or ln.get("sub") or "").strip()
            if sub:
                break
    if fonts is None:
        fonts = _cover_font_paths(work or "work", design)
    vertical = h > w
    if not vertical:
        # ---------------- 横屏：历史布局逐坐标保留（B 站封面/系列横屏封面不受影响）
        for i in range(14):
            rr = int(max(w, h) * (0.18 + i * 0.055))
            a = max(0, 26 - i * 2)
            d.ellipse([w - rr, h // 2 - rr // 2, w + rr // 3, h // 2 + rr // 2],
                      fill=_rgb(accent) + (a,))
        d.rectangle([0, h - max(8, h // 80), w, h], fill=_rgb(accent))
        pad_x = int(w * 0.07)
        max_w = w - pad_x * 2
        title_size = [max(30, int(w * 0.075)), max(30, int(w * 0.06)), max(30, int(w * 0.048))]
        tlines, tsz = _fit_lines(title, K, title_size, max_w, "bold", fonts=fonts, family="serif")
        kfont = _font(fonts, K, max(18, int(w * 0.021)), "bold", "sans")
        d.text((pad_x, int(h * 0.12)), kicker or "BILIBILI · 视频简介", font=kfont, fill=_rgb(accent))
        y = int(h * 0.2)
        tf = _font(fonts, K, tsz, "bold", "serif")
        lh = int(tsz * 1.22)
        for ln in tlines[:3]:
            d.text((pad_x, y), ln, font=tf, fill=_rgb(ink))
            y += lh
        if sub:
            sf = _font(fonts, K, max(16, int(w * 0.022)), "reg", "sans")
            d.text((pad_x, min(h - int(h * 0.16), y + int(h * 0.025))), sub[:60], font=sf, fill=_rgb(muted))
        total = _total_of(timeline)
        if total > 0:
            mm, ss = divmod(int(round(total)), 60)
            label = "%d:%02d" % (mm, ss)
            f = _font(fonts, K, max(18, int(w * 0.024)), "bold", "sans")
            tw = _text_width(d, label, f)
            d.rounded_rectangle([w - pad_x - tw - 28, h - int(h * 0.15), w - pad_x, h - int(h * 0.075)],
                                radius=12, fill=(0, 0, 0, 150))
            d.text((w - pad_x - tw - 14, h - int(h * 0.138)), label, font=f, fill=_rgb(ink))
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        img.save(out_path)
        return out_path
    # ---------------- 竖屏（9:16 及平台竖版画布：1080x1920 / 1080x1440 / 1080x1260）
    sa = safe_area if isinstance(safe_area, dict) else {}
    try:
        top_pct = max(0.0, float(sa.get("top_pct") or 0.0))
        bottom_pct = max(0.0, float(sa.get("bottom_pct") or 0.0))
        left_pct = max(0.0, float(sa.get("left_pct") or 0.0))
        _right_pct = max(0.0, float(sa.get("right_pct") or 0.0))
    except (TypeError, ValueError):
        top_pct = bottom_pct = left_pct = 0.0
    # 竖屏装饰：顶部色条 + 右上径向光 + 底部色带（不压安全区核心文字）
    for i in range(12):
        rr = int(max(w, h) * (0.14 + i * 0.06))
        a = max(0, 22 - i * 2)
        d.ellipse([w - rr, int(h * 0.2) - rr // 2, w + rr // 3, int(h * 0.2) + rr // 2],
                  fill=_rgb(accent) + (a,))
    d.rectangle([0, 0, int(w * 0.24), max(6, h // 140)], fill=_rgb(accent))
    d.rectangle([0, h - max(8, h // 90), w, h], fill=_rgb(accent))
    pad_x = max(int(w * 0.075), int(w * left_pct / 100.0))
    max_w = w - 2 * pad_x
    # 底部时长角标放进平台底部安全区之上，避免被平台文案/评论区盖住
    pill_h = max(56, int(w * 0.075))
    bottom_safe = max(int(h * 0.07), int(h * bottom_pct / 100.0))
    pill_bottom = h - bottom_safe
    pill_top = pill_bottom - pill_h
    top_y = max(int(h * 0.09), int(h * top_pct / 100.0))
    kfont = _font(fonts, K, max(20, int(w * 0.028)), "bold", "sans")
    d.text((pad_x, top_y), kicker or "竖屏封面 · 9:16", font=kfont, fill=_rgb(accent))
    # 可用正文高度：眉标下方到时长角标上方；先按「标题 + 副标 + 至多 2 条要点」估算
    y_title = top_y + max(40, int(w * 0.065))
    sub_font_size = max(18, int(w * 0.03))
    chip_font_size = max(18, int(w * 0.027))
    sub_lines = _fit_multi(sub, K, sub_font_size, max_w, max_lines=2, weight="reg", fonts=fonts) if sub else []
    hl = [h for h in _highlights(lines) if len(h) <= 16][:2]
    avail_bottom = pill_top - int(h * 0.035)
    reserve = 0
    if sub_lines:
        reserve += len(sub_lines) * int(sub_font_size * 1.35) + int(w * 0.035)
    if hl:
        reserve += len(hl) * int(chip_font_size * 2.25)
    max_title_h = max(int(w * 0.28), avail_bottom - y_title - reserve)
    if h >= 1500:
        title_sizes = [max(40, int(w * 0.118)), max(40, int(w * 0.10)), max(38, int(w * 0.085)),
                       max(36, int(w * 0.072)), max(34, int(w * 0.06)), max(30, int(w * 0.05))]
        max_lines = 4
    else:
        # 1080x1440 / 1080x1260 较矮：标题最多 3 行，字号略收，避免压到要点/角标
        title_sizes = [max(40, int(w * 0.098)), max(40, int(w * 0.084)), max(38, int(w * 0.072)),
                       max(34, int(w * 0.06)), max(30, int(w * 0.05))]
        max_lines = 3
    tlines, tsz = _fit_vertical_title(title, K, title_sizes, max_w, max_title_h, fonts=fonts,
                                      family="serif", max_lines=max_lines)
    y = y_title
    tf = _font(fonts, K, tsz, "bold", "serif")
    lh = int(tsz * 1.22)
    for ln in tlines:
        d.text((pad_x, y), ln, font=tf, fill=_rgb(ink))
        y += lh
    if sub_lines:
        y += int(w * 0.02)
        sf = _font(fonts, K, sub_font_size, "reg", "sans")
        for ln in sub_lines:
            if y + int(sub_font_size * 1.3) > pill_top:
                break
            d.text((pad_x, y), ln, font=sf, fill=_rgb(muted))
            y += int(sub_font_size * 1.35)
    if hl:
        y += int(w * 0.035)
        cf = _font(fonts, K, chip_font_size, "bold", "sans")
        chip_h = int(chip_font_size * 2.0)
        for item in hl:
            if y + chip_h > pill_top - int(h * 0.02):
                break
            txt = item[:16]
            tw = _text_width(d, txt, cf)
            box_w = min(max_w, int(tw) + int(chip_font_size * 2.2))
            d.rounded_rectangle([pad_x, y, pad_x + box_w, y + chip_h], radius=max(8, chip_h // 3),
                                fill=_rgb(accent) + (34,), outline=_rgb(accent) + (140,))
            dot_r = max(4, chip_font_size // 5)
            d.ellipse([pad_x + int(chip_font_size * 0.55), y + chip_h // 2 - dot_r,
                       pad_x + int(chip_font_size * 0.55) + dot_r * 2, y + chip_h // 2 + dot_r],
                      fill=_rgb(accent2))
            d.text((pad_x + int(chip_font_size * 1.25), y + (chip_h - int(chip_font_size * 1.15)) // 2),
                   txt, font=cf, fill=_rgb(ink))
            y += int(chip_font_size * 2.25)
    total = _total_of(timeline)
    if total > 0:
        mm, ss = divmod(int(round(total)), 60)
        label = "%d:%02d" % (mm, ss)
        f = _font(fonts, K, max(20, int(w * 0.03)), "bold", "sans")
        tw = _text_width(d, label, f)
        bx1 = w - pad_x
        bx0 = bx1 - tw - int(w * 0.07)
        d.rounded_rectangle([bx0, pill_top, bx1, pill_bottom], radius=max(10, pill_h // 4), fill=(0, 0, 0, 165))
        d.text((bx0 + int(w * 0.028), pill_top + (pill_h - int(w * 0.04)) // 2), label, font=f, fill=_rgb(ink))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path)
    return out_path


def _save_cover_pair(png, jpg):
    from PIL import Image
    Image.open(png).convert("RGB").save(jpg, quality=92)
    return [png, jpg]


LEGACY_BILIBILI_SIZES = ((1920, 1080), (1146, 717))
VERTICAL_COVER_SIZE = (1080, 1920)


def make_cover(film_path, work, out_dir, title_override="", cover_font=None):
    """生成 B 站横屏封面（1920x1080 / 1146x717）+ 通用竖屏封面（1080x1920）PNG/JPG。

    缺 film / timeline 一律 PublishError（fail closed）：没有实测时长/标题就不画封面。
    旧 4 个 B 站文件名、返回字段（kind/files/sizes）保持兼容，竖屏追加在末尾。"""
    film, _fp = _strict_film(film_path, title_override)
    timeline = _strict_timeline(work)
    design = _load(os.path.join(work, "design.json"), {}) or {}
    if not isinstance(design, dict):
        design = {}
    fonts = _cover_font_paths(work, design, cover_font)
    outputs = []
    sizes = []
    for name, size in (("cover-bilibili-1920x1080", (1920, 1080)), ("cover-bilibili-1146x717", (1146, 717))):
        png = os.path.join(out_dir, name + ".png")
        jpg = os.path.join(out_dir, name + ".jpg")
        render_cover(film, design, timeline, size, title_override, png, fonts=fonts, work=work)
        outputs += _save_cover_pair(png, jpg)
        sizes.append(list(size))
    # 竖屏 9:16 通用封面（P1-8）：与 B 站横屏并存，不替换旧文件
    png = os.path.join(out_dir, "cover-vertical-1080x1920.png")
    jpg = os.path.join(out_dir, "cover-vertical-1080x1920.jpg")
    render_cover(film, design, timeline, VERTICAL_COVER_SIZE, title_override, png, fonts=fonts, work=work,
                 kicker="竖屏封面 · 9:16")
    outputs += _save_cover_pair(png, jpg)
    sizes.append(list(VERTICAL_COVER_SIZE))
    return {"ok": True, "kind": "cover", "files": outputs, "sizes": sizes,
            "fonts": fonts, "line": _production_line(work)}


def _fmt_time(t):
    try:
        t = max(0.0, float(t))
    except (TypeError, ValueError):
        return "00:00"
    mm, ss = divmod(int(round(t)), 60)
    return "%02d:%02d" % (mm, ss)


def _highlights(lines):
    """从每段 line 的 sub（短副标）或 big（大字）提炼要点，去重保序。"""
    got, seen = [], set()
    for ln in lines:
        if not isinstance(ln, dict):
            continue
        txt = str(ln.get("sub") or ln.get("big") or ln.get("kicker") or "").strip()
        if txt and txt not in seen and len(txt) <= 28:
            seen.add(txt)
            got.append(txt)
    return got[:8]


def _extract_chapters(lines, timeline):
    """章节时间码：按 line 所属 chapter，取该章第一句（必须真实存在于 timeline 的 start 映射）。
    缺章节首句起点抛 PublishError(chapter_start_missing)，绝不把章节伪装成 00:00。"""
    chapters = []
    start_by_id = _start_by_id(timeline)
    missing_ch = []
    seen = set()
    for ln in lines:
        if not isinstance(ln, dict):
            continue
        ch = str(ln.get("chapter") or "").strip()
        if ch and ch not in seen:
            seen.add(ch)
            lid = str(ln.get("id") or "").strip()
            if lid and lid in start_by_id:
                chapters.append((ch, start_by_id[lid]))
            else:
                missing_ch.append("%s(line id=%r)" % (ch, lid))
    if missing_ch:
        raise PublishError("chapter_start_missing",
                           "timeline.json 里找不到这些章节首句的起点：%s；不能把章节时间码伪装成 00:00（重跑 layout/edl 或核对 line id）"
                           % "、".join(missing_ch[:5]))
    return chapters


def _explicit_publish(film):
    pub = film.get("publish") if isinstance(film.get("publish"), dict) else {}
    return pub


def make_kit(film_path, work, out_dir):
    """生成 B 站发布文案 kit；缺/坏 film 或 timeline 抛 PublishError，不写 ok:true 的伪物料。"""
    film, film_path = _strict_film(film_path)
    timeline = _strict_timeline(work)
    title = str(film.get("title") or "").strip()
    if not title:
        raise PublishError("film_title_missing", "film.json 的 title 为空：不能生成无标题发布物料")
    lines = film.get("lines") or []
    total = float(timeline.get("total"))
    line_kind = _production_line(work)
    chapters = _extract_chapters(lines, timeline)
    # 简介：优先 film.publish.description / highlights（作者显式给的），否则自动从 lines 提炼要点。
    pub = _explicit_publish(film)
    explicit_desc = str(pub.get("description") or "").strip()
    hl = pub.get("highlights") if isinstance(pub.get("highlights"), list) else _highlights(lines)
    hl = [str(x).strip() for x in hl if str(x).strip()]
    desc = [title, ""]
    if hl:
        desc.append("本片要点：")
        desc += ["· " + h for h in hl]
        desc.append("")
    if chapters:
        desc.append("【章节】")
        for ch, t in chapters:
            desc.append("%s %s" % (_fmt_time(t), ch))
        desc.append("")
    desc += ["【制作说明】", LINES_NOTE[line_kind], ""]
    if explicit_desc:
        desc = [title, "", explicit_desc, ""] + desc[2:]
    out = {
        "ok": True, "kind": "kit", "title": title, "title_candidates": [title],
        "duration_seconds": round(total, 2), "chapters": [{"title": c, "start": round(t, 2),
                                                             "start_hms": _fmt_time(t)} for c, t in chapters],
        "highlights": hl,
        "description": "\n".join(desc).strip() + "\n",
        "platform": "bilibili", "note": "仅生成本地发布文案与封面，不自动上传、不调用平台 API。",
        "line": line_kind,
        "verification": _verification(film_path, work, film, timeline, line_kind, chapters),
    }
    os.makedirs(out_dir, exist_ok=True)
    kit_path = os.path.join(out_dir, "bilibili-publish.json")
    md_path = os.path.join(out_dir, "bilibili-publish.md")
    _atomic_write_text(kit_path, json.dumps(out, ensure_ascii=False, indent=2))
    _atomic_write_text(md_path, "# B 站发布文案\n\n## 标题\n\n%s\n\n## 简介\n\n%s\n" % (title, out["description"]))
    out["files"] = [kit_path, md_path]
    return out


# ================================================================ 多平台发布矩阵（P1-8）
def _platform_mod():
    import platforms as PLT  # noqa: PLC0415
    return PLT


def _platform_key(want):
    """平台键 -> 矩阵键（canonical 或别名）；未知抛 PublishError(platform_unknown)。"""
    PLT = _platform_mod()
    try:
        c = PLT.canonical_id(want)
    except ValueError as exc:
        raise PublishError("platform_unknown", str(exc)) from None
    if c is None:
        raise PublishError("platform_unknown", "平台键不能为空")
    for key in MATRIX_PLATFORMS:
        if PLT.canonical_id(key) == c:
            return key
    raise PublishError("platform_unknown", "平台 %r 不在发布矩阵支持的平台内（%s）" % (want, "/".join(MATRIX_PLATFORMS)))


def _platform_keys(platforms=None):
    if platforms is None or (isinstance(platforms, str) and not platforms.strip()):
        return list(MATRIX_PLATFORMS)
    if isinstance(platforms, str):
        raw = [x.strip() for x in platforms.split(",") if x.strip()]
    elif isinstance(platforms, (list, tuple)):
        raw = [str(x).strip() for x in platforms if str(x).strip()]
    else:
        raise PublishError("platform_unknown", "platforms 必须是逗号分隔字符串或列表")
    if not raw:
        return list(MATRIX_PLATFORMS)
    out, seen = [], set()
    for item in raw:
        key = _platform_key(item)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _delivery_canvas(film, timeline):
    """交付画布/时长真源：优先 timeline.video.out_w/out_h（渲染实测配置），其次 film.video；都没有则不猜。"""
    W = H = None
    tv = timeline.get("video") if isinstance(timeline.get("video"), dict) else {}
    if tv.get("out_w") and tv.get("out_h"):
        try:
            W, H = int(tv["out_w"]), int(tv["out_h"])
        except (TypeError, ValueError):
            W = H = None
    if (W is None or H is None) and isinstance(film.get("video"), dict):
        fv = film["video"]
        try:
            W, H = int(fv.get("width")), int(fv.get("height"))
        except (TypeError, ValueError):
            W = H = None
    return W, H


def _platform_topics(film, title, chapters, key, limit):
    """话题标签：优先 film.publish.topics（作者显式给），否则从标题/章节/短副标按确定性规则派生。
    返回 (topics, source)；source=explicit|derived。派生的只是编辑建议（heuristic），不是平台官方话题。"""
    pub = _explicit_publish(film)
    explicit = pub.get("topics")
    if isinstance(explicit, list) and [str(x).strip() for x in explicit if str(x).strip()]:
        terms = [str(x).strip().lstrip("#").strip() for x in explicit if str(x).strip().lstrip("#").strip()]
        source = "explicit"
    else:
        cand = []
        # 标题按标点/空白切段
        for part in re.split(r"[，。！？、：:;；·|—\-\s/]+", str(title or "")):
            p = part.strip()
            if 2 <= len(p) <= 12:
                cand.append(p)
        for ch, _t in chapters:
            for part in re.split(r"[，。！？、：:;；·|—\-\s/]+", str(ch or "")):
                p = part.strip()
                if 2 <= len(p) <= 12 and not p.isdigit():
                    cand.append(p)
        for ln in film.get("lines") or []:
            if not isinstance(ln, dict):
                continue
            for k in ("kicker", "big", "sub"):
                p = str(ln.get(k) or "").strip()
                if 2 <= len(p) <= 12:
                    cand.append(p)
        terms = []
        for c in cand:
            c2 = c.strip()
            if c2 and c2 not in terms:
                terms.append(c2)
        source = "derived"
    seen, out = set(), []
    for term in terms:
        tag = "#" + re.sub(r"\s+", "", term)
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
        if len(out) >= int(limit):
            break
    return out, source


def _short_title(title, max_len):
    """超长标题的短版建议：按词/标点边界截到 max_len 内并加省略号（只作候选，不改主标题）。"""
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    if len(t) <= int(max_len):
        return t
    cut = t[:max_len]
    # 优先在最后一个自然边界处收口，避免把英文/版本号拦腰截断
    m = list(re.finditer(r"[，。！？、：:;；·|—\-\s/]", cut))
    if m and m[-1].start() >= max(4, int(max_len) // 2):
        cut = cut[:m[-1].start()]
    return cut.rstrip() + "…"


def _platform_description(key, title, film, line_kind, hl, chapters, topics, editorial):
    """按平台编辑档位拼简介（bilibili 由 make_kit 生成，不在这里重写）。"""
    pub = _explicit_publish(film)
    explicit_desc = str(pub.get("description") or "").strip()
    lines = [title, ""]
    if editorial.get("hook_first"):
        hook = str(pub.get("hook") or "").strip()
        if not hook:
            first = next((ln for ln in film.get("lines") or [] if isinstance(ln, dict)), {})
            hook = str(first.get("sub") or first.get("text") or "").strip()
        if hook:
            lines += [hook[:48], ""]
    if explicit_desc:
        lines += [explicit_desc, ""]
    if hl:
        if not editorial.get("hook_first"):
            lines.append("本片要点：")
        lines += ["· " + h for h in hl]
        lines.append("")
    if editorial.get("chapters_in_desc") and chapters:
        lines.append("【章节】")
        for ch, t in chapters:
            lines.append("%s %s" % (_fmt_time(t), ch))
        lines.append("")
    if topics:
        lines += [" ".join(topics), ""]
    lines += ["【制作说明】", LINES_NOTE[line_kind]]
    return "\n".join(lines).strip() + "\n"


def _platform_kit_md(kit):
    spec = kit.get("spec") or {}
    ed = kit.get("editorial") or {}
    rows = ["# %s 发布文案（%s）" % (kit["platform_name"], kit["platform"]), "",
            "- 平台规格：%s · %s · 来源 `%s`（%s）" % (spec.get("name"), spec.get("aspect"), spec.get("source"), spec.get("verified_at")),
            "- 编辑档位：标题建议 ≤%s 字 / 话题 ≤%s 个（%s）" % (ed.get("title_max_heuristic"), ed.get("topics_max_heuristic"), ed.get("note")),
            "- 交付核对：%s" % ("通过" if (kit.get("delivery") or {}).get("ok") else ("未判定：" + str((kit.get("delivery") or {}).get("reason") or "存在 fail"))),
            "", "## 标题候选", ""]
    for t in kit.get("title_candidates") or []:
        rows.append("- " + t)
    rows += ["", "## 简介", "", kit.get("description") or ""]
    if kit.get("topics"):
        rows += ["## 话题标签", "", " ".join(kit["topics"]), ""]
    return "\n".join(rows)


def _platform_spec_block(key):
    """从 platforms.py 取平台规格副本（保留 source/verified_at 三档，不重写数值）。"""
    PLT = _platform_mod()
    canonical = PLT.canonical_id(key)
    spec = PLT.spec_for(canonical)
    if not isinstance(spec, dict):
        raise PublishError("platform_unknown", "platforms.py 没有平台 %r 的规格" % key)
    return {
        "id": canonical, "matrix_key": key, "name": spec.get("name"),
        "size": list(spec.get("size") or []), "aspect": spec.get("aspect"),
        "max_duration_s": spec.get("max_duration_s"), "safe_area": dict(spec.get("safe_area") or {}),
        "source": spec.get("source"), "verified_at": spec.get("verified_at"), "note": spec.get("note"),
    }


def _cover_plan(key, spec):
    """矩阵封面计划：B 站沿用两个历史文件名；其它平台按 platforms.py 的画布尺寸出封面。"""
    w, h = int(spec["size"][0]), int(spec["size"][1])
    if key == "bilibili":
        return [("cover-bilibili-1920x1080", (1920, 1080), "BILIBILI · 视频简介"),
                ("cover-bilibili-1146x717", (1146, 717), "BILIBILI · 视频简介")]
    return [("cover-%s-%dx%d" % (key, w, h), (w, h), "%s · %s" % (spec.get("name") or key, spec.get("aspect") or ""))]


def extract_cover_frame(film_path, work, out_dir, video="", at=None):
    """从成片抽一帧作封面帧（code-video-showcase「封面帧」思想，净实现在本地做完）。

    成片路径：显式 video > <film 同目录>/out/film.mp4 > <work 同级>/out/film.mp4；
    找不到成片 / 没有 ffmpeg / 抽帧失败 -> 返回 status=skipped + reason（如实记录，不伪造），不抛错。
    抽帧时刻：at 缺省 = total*0.15 夹在 [0.5, 1.2] 秒（避开首帧黑场/淡入）。"""
    tl = _load(os.path.join(str(work or "work"), "timeline.json"), {}) or {}
    total = _total_of(tl)
    cands = []
    if video:
        cands.append(str(video))
    fp = str(film_path or "")
    if fp:
        cands.append(os.path.join(os.path.dirname(os.path.abspath(fp)), "out", "film.mp4"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(str(work or "work"))), "out", "film.mp4"))
    src = next((c for c in cands if c and os.path.isfile(c) and os.path.getsize(c) > 0), "")
    if at is None:
        t = min(1.2, max(0.5, total * 0.15)) if total > 0 else 0.5
        if total > 0:
            t = min(t, max(0.0, total - 0.1))
    else:
        try:
            t = float(at)
        except (TypeError, ValueError):
            t = 0.5
        if not math.isfinite(t) or t < 0:
            t = 0.5
    if not src:
        return {"status": "skipped", "reason": "找不到成片（out/film.mp4 或 --video）：封面帧未抽", "frameTime": round(t, 3),
                "source": "", "candidates": cands}
    os.makedirs(out_dir, exist_ok=True)
    png = os.path.join(out_dir, "cover-frame.png")
    try:
        import filmkit as K  # noqa: PLC0415
        exe = K.FFMPEG
        cmd = [exe, "-hide_banner", "-v", "error", "-y", "-ss", "%.3f" % t, "-i", src,
               "-frames:v", "1", png]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, SystemExit, subprocess.SubprocessError) as exc:
        return {"status": "skipped", "reason": "ffmpeg 不可用/抽帧失败：%s" % str(exc)[:160], "frameTime": round(t, 3),
                "source": os.path.relpath(src, os.path.dirname(os.path.abspath(out_dir))).replace("\\", "/"),
                "candidates": cands}
    if p.returncode != 0 or not os.path.isfile(png) or os.path.getsize(png) <= 0:
        return {"status": "skipped", "reason": "ffmpeg 抽帧失败（rc=%s）：%s" % (p.returncode, (p.stderr or "").strip()[:120]),
                "frameTime": round(t, 3),
                "source": os.path.relpath(src, os.path.dirname(os.path.abspath(out_dir))).replace("\\", "/"),
                "candidates": cands}
    jpg = os.path.join(out_dir, "cover-frame.jpg")
    try:
        _save_cover_pair(png, jpg)
    except Exception:                                         # noqa: BLE001
        jpg = ""
    rel_base = os.path.dirname(os.path.abspath(out_dir))
    extra = [jpg] if jpg else []
    return {"status": "verified", "reason": "", "frameTime": round(t, 3),
            "source": os.path.relpath(src, rel_base).replace("\\", "/"), "candidates": cands,
            "files": [{"path": os.path.relpath(x, out_dir).replace("\\", "/"), "sha256": _sha256_file(x),
                       "bytes": os.path.getsize(x)} for x in [png] + extra]}


def _file_entry(out_dir, path, role, extra=None):
    rel = os.path.relpath(path, out_dir).replace("\\", "/")
    ent = {"path": rel, "sha256": _sha256_file(path), "bytes": os.path.getsize(path) if os.path.isfile(path) else 0,
           "role": role}
    if extra:
        ent.update(extra)
    return ent


def make_matrix(film_path, work, out_dir, title_override="", cover_font=None, platforms=None, video=""):
    """生成多平台发布物料矩阵：各平台文案 kit + 各平台封面 + 封面帧 + 单页规格表 + 校验清单。

    仍只本地生成，不上传、不联网。缺/坏 film 或 timeline 先抛 PublishError（不写任何伪产物）。
    返回 {ok, kind="matrix", platforms, files, specSheet, manifest, verification, ...}。"""
    film, film_path = _strict_film(film_path, title_override)
    timeline = _strict_timeline(work)
    keys = _platform_keys(platforms)
    title = str(title_override or film.get("title") or "").strip()
    if not title:
        raise PublishError("film_title_missing", "film.json 的 title 为空：不能生成无标题发布物料")
    lines = film.get("lines") or []
    total = float(timeline.get("total"))
    line_kind = _production_line(work)
    chapters = _extract_chapters(lines, timeline)
    design = _load(os.path.join(work, "design.json"), {}) or {}
    if not isinstance(design, dict):
        design = {}
    fonts = _cover_font_paths(work, design, cover_font)
    os.makedirs(out_dir, exist_ok=True)
    # B 站 kit 沿用旧 make_kit（保证 bilibili-publish.json/.md 兼容），矩阵里复用其结果
    legacy = make_kit(film_path, work, out_dir)
    pub = _explicit_publish(film)
    hl = pub.get("highlights") if isinstance(pub.get("highlights"), list) else _highlights(lines)
    hl = [str(x).strip() for x in hl if str(x).strip()]
    W, H = _delivery_canvas(film, timeline)
    PLT = _platform_mod()
    platforms_out = {}
    files = []
    manifest_entries = []
    cover_frame = None
    for key in keys:
        spec = _platform_spec_block(key)
        canonical = spec["id"]
        ed = dict(EDITORIAL.get(key) or {})
        topics, topics_source = _platform_topics(film, title, chapters, key, ed.get("topics_max", 5))
        # 封面：B 站沿用旧文件名（与 make_cover 一致），其余平台按 platforms.py 画布尺寸出封面
        covers = []
        for name, size, kick in _cover_plan(key, spec):
            png = os.path.join(out_dir, name + ".png")
            jpg = os.path.join(out_dir, name + ".jpg")
            sa = spec.get("safe_area") if size[1] > size[0] else None
            render_cover(film, design, timeline, size, title_override, png, fonts=fonts, work=work,
                         kicker=kick, safe_area=sa)
            covers += _save_cover_pair(png, jpg)
        # 交付规格核对：拿 film/timeline 的真实交付画布 + 时长比 platforms.check_delivery
        delivery = {"ok": None, "checked": False, "unverified": [], "fails": [], "warns": [],
                    "measured": {"width": W, "height": H, "duration_s": round(total, 2)}}
        if W is not None and H is not None:
            try:
                res = PLT.check_delivery(canonical, width=W, height=H, duration_s=total)
                delivery.update({"ok": bool(res.get("ok")), "checked": True,
                                 "fails": res.get("fails") or [], "warns": res.get("warns") or []})
                wc = [w.get("code") for w in delivery["warns"]]
                if "duration_limit_unverified" in wc:
                    delivery["unverified"].append("duration_limit_unverified")
                # 未核对项不能写成「通过」：保留 ok 但显式标注未验证项
                if delivery["unverified"]:
                    delivery["verdict"] = "pass_with_unverified"
                else:
                    delivery["verdict"] = "pass" if delivery["ok"] else "fail"
            except ValueError as exc:
                delivery.update({"ok": None, "checked": False, "checked_error": str(exc)})
        else:
            delivery["reason"] = "film.video / timeline.video 未声明交付尺寸：交付规格未判（不猜画布）"
        max_t = ed.get("title_max", 80)
        title_cands = [title]
        if key != "bilibili":
            short = _short_title(title, max_t)
            if short and short != title:
                title_cands.append(short)
        verification = _verification(film_path, work, film, timeline, line_kind, chapters, platform=key)
        if key == "bilibili":
            kit = dict(legacy)
            kit["platform"] = "bilibili"
            kit["platform_id"] = canonical
            kit["platform_name"] = spec["name"]
            kit["topics"] = topics
            kit["topics_source"] = topics_source
            kit["covers"] = [os.path.relpath(c, out_dir).replace("\\", "/") for c in covers]
            kit["spec"] = spec
            kit["delivery"] = delivery
            kit["editorial"] = {"profile": key, "heuristic": True, "title_max_heuristic": max_t,
                              "topics_max_heuristic": ed.get("topics_max", 5), "topics_source": topics_source,
                              "note": EDITORIAL_NOTE}
            kit["verification"] = verification
            kit["note"] = "仅生成本地发布文案与封面，不自动上传、不调用平台 API。"
            kit_path = os.path.join(out_dir, "bilibili-publish.json")
            md_path = os.path.join(out_dir, "bilibili-publish.md")
            # 保持旧 mk 精确内容不变：bilibili-publish.md 已在 make_kit 写出；JSON 在旧字段后追加矩阵字段
            _atomic_write_text(kit_path, json.dumps(kit, ensure_ascii=False, indent=2))
        else:
            desc = _platform_description(key, title, film, line_kind, hl, chapters, topics, ed)
            kit = {
                "ok": True, "kind": "kit", "platform": key, "platform_id": canonical,
                "platform_name": spec["name"], "title": title, "title_candidates": title_cands,
                "duration_seconds": round(total, 2),
                "chapters": [{"title": c, "start": round(t, 2), "start_hms": _fmt_time(t)} for c, t in chapters],
                "highlights": hl, "description": desc, "topics": topics, "topics_source": topics_source,
                "covers": [os.path.relpath(c, out_dir).replace("\\", "/") for c in covers],
                "spec": spec, "delivery": delivery,
                "editorial": {"profile": key, "heuristic": True, "title_max_heuristic": max_t,
                              "topics_max_heuristic": ed.get("topics_max", 5), "topics_source": topics_source,
                              "note": EDITORIAL_NOTE},
                "line": line_kind,
                "note": "仅生成本地发布文案与封面，不自动上传、不调用平台 API。",
                "verification": verification,
            }
            kit_path = os.path.join(out_dir, key + "-publish.json")
            md_path = os.path.join(out_dir, key + "-publish.md")
            _atomic_write_text(kit_path, json.dumps(kit, ensure_ascii=False, indent=2))
            _atomic_write_text(md_path, _platform_kit_md(kit))
            files += [kit_path, md_path]
        kit["files"] = [kit_path, md_path]
        platforms_out[key] = kit
        manifest_entries += [_file_entry(out_dir, kit_path, "kit", {"platform": key}),
                             _file_entry(out_dir, md_path, "kit-md", {"platform": key})]
        for c in covers:
            manifest_entries.append(_file_entry(out_dir, c, "cover", {"platform": key}))
    # 封面帧：从成片抽一帧（缺成片/ffmpeg 时如实 skipped，不伪造）
    cover_frame = extract_cover_frame(film_path, work, out_dir, video=video)
    if cover_frame.get("status") == "verified":
        for f in cover_frame.get("files") or []:
            manifest_entries.append(_file_entry(out_dir, os.path.join(out_dir, f["path"]), "cover-frame"))
    # 单页规格表 publish-spec.md（人读：平台规格 + 来源档位 + 交付结论 + 编辑档位 + 产物清单）
    spec_rows = ["| 平台 | 画布 | 画幅 | 时长上限 | 安全区 上/下/左/右% | source | verified_at | 交付核对 |",
                 "|---|---|---|---|---|---|---|---|"]
    for key in keys:
        k = platforms_out[key]
        s = k["spec"]
        sa = s.get("safe_area") or {}
        d = k.get("delivery") or {}
        if d.get("checked"):
            dv = "pass" if d.get("ok") else "FAIL"
            if d.get("unverified"):
                dv += "（未核对：%s）" % ",".join(d["unverified"])
        else:
            dv = "未判定（%s）" % (d.get("reason") or d.get("checked_error") or "缺画布")
        lim = "未核对" if s.get("max_duration_s") is None else ("%gs" % float(s["max_duration_s"]))
        src = ("⚠️" + s["source"]) if s.get("source") == "inferred" else s.get("source")
        spec_rows.append("| %s（%s） | %dx%d | %s | %s | %.0f/%.0f/%.0f/%.0f | %s | %s | %s |"
                         % (s["name"], key, int(s["size"][0]), int(s["size"][1]), s["aspect"], lim,
                            sa.get("top_pct", 0), sa.get("bottom_pct", 0), sa.get("left_pct", 0), sa.get("right_pct", 0),
                            src, s.get("verified_at"), dv))
    spec_md = ["# 发布规格表 — 《%s》" % title, "",
               "- 实测时长：%.2fs（来源：work/timeline.json）" % total,
               "- 交付画布：%s" % (("%dx%d" % (W, H)) if (W is not None and H is not None) else "未声明"),
               "- 产线：%s" % line_kind,
               "- 生成：publishkit.py（本地物料，不自动上传、不调用平台 API）", "",
               "## 平台规格与来源（数值来自 platforms.py，不编造官方规格）", ""] + spec_rows + ["",
               "> 来源三档：official_verified=官方文档逐条核对过（platforms.py 当前 0 条）；observed=生产规格表/公开资料移植；inferred=经验/推断（标 ⚠️，不得当官方规格引用）。安全区百分比全部是经验值。", "",
               "## 封面与封面帧", ""]
    for key in keys:
        for c in platforms_out[key].get("covers") or []:
            spec_md.append("- `%s`（%s）" % (c, key))
    if cover_frame.get("status") == "verified":
        for f in cover_frame.get("files") or []:
            spec_md.append("- `%s`（封面帧，取自 %s @ %.2fs）" % (f["path"], cover_frame.get("source"), cover_frame.get("frameTime") or 0))
    else:
        spec_md.append("- 封面帧：skipped（%s）" % cover_frame.get("reason"))
    spec_md += ["", "## 平台文案产物", ""]
    for key in keys:
        k = platforms_out[key]
        spec_md.append("- **%s**（`%s`）：标题候选 %d 个 · 话题 %d 个（%s）· 章节 %d 条"
                       % (k["platform_name"], key, len(k.get("title_candidates") or []), len(k.get("topics") or []),
                          k.get("topics_source"), len(k.get("chapters") or [])))
    spec_md += ["", "## 编辑档位（启发式，非平台官方限制）", "",
                "| 平台 | 标题建议上限 | 话题建议上限 | 简介含章节 |", "|---|---|---|---|"]
    for key in keys:
        ed = EDITORIAL.get(key) or {}
        spec_md.append("| %s | ≤%s 字 | ≤%s 个 | %s |" % (key, ed.get("title_max"), ed.get("topics_max"),
                                                   "是" if ed.get("chapters_in_desc") else "否"))
    spec_md += ["", "## 说明", "", "- " + EDITORIAL_NOTE, "- 未发现成片时封面帧如实标 skipped；缺 film/timeline 时整份物料失败关闭、不落盘。", ""]
    spec_path = os.path.join(out_dir, "publish-spec.md")
    _atomic_write_text(spec_path, "\n".join(spec_md))
    manifest_entries.append(_file_entry(out_dir, spec_path, "spec-sheet"))
    files.append(spec_path)
    if cover_frame.get("status") == "verified":
        files += [os.path.join(out_dir, f["path"]) for f in cover_frame.get("files") or []]
    # 先写 manifest 与 matrix JSON（互相引用前先落盘再回填 sha256 会自指；manifest 不包含 matrix json 自身）
    manifest_entries.sort(key=lambda e: e["path"])
    verification = {"schema": VERIFY_SCHEMA, "filmSha256": _sha256_file(film_path),
                    "timelineSha256": _sha256_file(os.path.join(str(work or "work"), "timeline.json")),
                    "duration_seconds": round(total, 2)}
    manifest = {"schema": MANIFEST_SCHEMA, "kind": "publish-manifest", "generatedAt": _now_iso(),
                "title": title, "line": line_kind, "platforms": keys,
                "verification": verification, "coverFrame": {"status": cover_frame.get("status"),
                                                              "reason": cover_frame.get("reason", ""),
                                                              "frameTime": cover_frame.get("frameTime"),
                                                              "source": cover_frame.get("source", "")},
                "files": manifest_entries,
                "note": "本地发布物料校验清单：每文件 sha256+大小；film/timeline 变化即视为过期，verify 失败关闭。"}
    manifest_path = os.path.join(out_dir, "publish-manifest.json")
    _atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    files += [manifest_path]
    matrix = {"schema": MATRIX_SCHEMA, "ok": True, "kind": "matrix", "generatedAt": _now_iso(),
              "title": title, "duration_seconds": round(total, 2), "line": line_kind,
              "delivery_canvas": {"width": W, "height": H},
              "platforms": platforms_out,
              "coverFrame": manifest["coverFrame"], "covers": {k: platforms_out[k].get("covers") for k in keys},
              "specSheet": os.path.relpath(spec_path, out_dir).replace("\\", "/"),
              "manifest": os.path.relpath(manifest_path, out_dir).replace("\\", "/"),
              "verification": verification,
              "note": "仅生成本地发布文案与封面，不自动上传、不调用平台 API；平台规格见 spec，编辑建议为启发式。"}
    matrix_path = os.path.join(out_dir, "publish-matrix.json")
    _atomic_write_text(matrix_path, json.dumps(matrix, ensure_ascii=False, indent=2))
    files.append(matrix_path)
    return {"ok": True, "kind": "matrix", "platforms": platforms_out, "files": files,
            "specSheet": spec_path, "manifest": manifest_path, "matrix": matrix_path,
            "verification": verification, "coverFrame": manifest["coverFrame"], "line": line_kind}


def verify_platform_kits(film_path, work, out_dir, platforms=None):
    """核对各平台（bilibili 走 bilibili-publish.json，其余走 <key>-publish.json）的 verification。"""
    keys = _platform_keys(platforms)
    if not film_path or not os.path.isfile(str(film_path)):
        return {"state": "stale", "stale": ["film.json(缺失，无法核对发布物料)"], "kits": {}}
    tl_path = os.path.join(str(work or "work"), "timeline.json")
    film_sha = _sha256_file(film_path)
    tl_sha = _sha256_file(tl_path) if os.path.isfile(tl_path) else ""
    try:
        cur_total = round(float((_load(tl_path, {}) or {}).get("total")), 2)
    except (TypeError, ValueError):
        cur_total = None
    stale, kits = [], {}
    for key in keys:
        name = "bilibili-publish.json" if key == "bilibili" else key + "-publish.json"
        p = os.path.join(str(out_dir), name)
        if not os.path.isfile(p):
            stale.append("%s(缺失)" % name)
            kits[key] = "missing"
            continue
        doc = _load(p, None)
        if not isinstance(doc, dict) or doc.get("ok") is not True or doc.get("kind") != "kit":
            stale.append("%s(ok/kind 不合法)" % name)
            kits[key] = "stale"
            continue
        v = doc.get("verification") if isinstance(doc.get("verification"), dict) else None
        if not v:
            stale.append("%s(缺 verification，无法核对)" % name)
            kits[key] = "unverified"
            continue
        bad = False
        if v.get("filmSha256") != film_sha:
            stale.append("%s(film 已变化)" % name); bad = True
        if not tl_sha or v.get("timelineSha256") != tl_sha:
            stale.append("%s(timeline 已变化/缺失)" % name); bad = True
        if cur_total != v.get("duration_seconds"):
            stale.append("%s(duration 与 timeline 不一致)" % name); bad = True
        kits[key] = "stale" if bad else "verified"
    if stale:
        return {"state": "stale", "stale": stale, "kits": kits,
                "reason": "平台发布物料与当前 film/timeline 不一致或缺失：%s" % "；".join(stale[:6])}
    return {"state": "verified", "stale": [], "kits": kits, "reason": ""}


def verify_manifest(film_path, work, out_dir):
    """校验 publish-manifest.json：film/timeline 哈希 + 每个产物 sha256/大小。
    返回 {state: verified|stale|unverified|missing, stale: [...], reason}。任何缺失/变化都不算通过。"""
    p = os.path.join(str(out_dir), "publish-manifest.json")
    if not os.path.isfile(p):
        return {"state": "missing", "stale": ["publish-manifest.json(缺失)"],
                "reason": "还没有发布物料校验清单（先跑 publishkit.py matrix / make.py publish-kit --matrix）"}
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        return {"state": "unverified", "stale": [],
                "reason": "publish-manifest.json 读不了或不是合法 JSON：%s" % str(exc)[:120]}
    if not isinstance(doc, dict) or doc.get("ok") is False or doc.get("kind") != "publish-manifest":
        return {"state": "stale", "stale": ["publish-manifest.json(kind 不合法)"],
                "reason": "校验清单结构不对"}
    v = doc.get("verification") if isinstance(doc.get("verification"), dict) else None
    if not v:
        return {"state": "stale", "stale": ["publish-manifest.json(缺 verification)"],
                "reason": "校验清单没有绑定 film/timeline 哈希，无法核对"}
    stale = []
    if not film_path or not os.path.isfile(str(film_path)):
        return {"state": "stale", "stale": ["film.json(缺失，无法核对发布物料)"],
                "reason": "找不到当前 film.json，发布物料不可验证（%s）" % film_path}
    tl_path = os.path.join(str(work or "work"), "timeline.json")
    if v.get("filmSha256") != _sha256_file(film_path):
        stale.append("film 已变化")
    if not os.path.isfile(tl_path) or v.get("timelineSha256") != _sha256_file(tl_path):
        stale.append("timeline 已变化/缺失")
    try:
        cur_total = round(float((_load(tl_path, {}) or {}).get("total")), 2)
    except (TypeError, ValueError):
        cur_total = None
    if cur_total != v.get("duration_seconds"):
        stale.append("duration 与 timeline 不一致")
    entries = doc.get("files") if isinstance(doc.get("files"), list) else []
    if not entries:
        stale.append("publish-manifest.json(文件清单为空)")
    for ent in entries:
        if not isinstance(ent, dict) or not ent.get("path"):
            stale.append("publish-manifest.json(清单条目损坏)")
            continue
        fp = os.path.join(str(out_dir), str(ent["path"]))
        if not os.path.isfile(fp):
            stale.append("%s(缺失)" % ent["path"])
            continue
        if ent.get("bytes") is not None and os.path.getsize(fp) != ent.get("bytes"):
            stale.append("%s(大小已变化)" % ent["path"])
        elif ent.get("sha256") and _sha256_file(fp) != ent.get("sha256"):
            stale.append("%s(内容已变化)" % ent["path"])
    if stale:
        return {"state": "stale", "stale": stale,
                "reason": "发布物料与校验清单不一致（film/timeline 或产物已变化，需重跑 publishkit.py matrix）：%s" % "；".join(stale[:8])}
    return {"state": "verified", "stale": [], "reason": ""}


def verify_all(film_path, work, out_dir, platforms=None):
    """发布矩阵总校验：kit（legacy bilibili）+ 各平台 kit + manifest。全部 verified 才 ok。"""
    kit = verify_kit(film_path, work, out_dir)
    kits = verify_platform_kits(film_path, work, out_dir, platforms)
    man = verify_manifest(film_path, work, out_dir)
    states = {"kit": kit.get("state"), "platformKits": kits.get("state"), "manifest": man.get("state")}
    stale = list(kit.get("stale") or []) + list(kits.get("stale") or []) + list(man.get("stale") or [])
    ok = all(st == "verified" for st in states.values())
    return {"ok": ok, "state": "verified" if ok else "stale", "states": states, "stale": stale,
            "kits": kits.get("kits") or {}, "kit": kit, "manifest": man,
            "reason": "" if ok else (kit.get("reason") or kits.get("reason") or man.get("reason") or "发布物料未全部通过校验")}


def main(argv=None):
    ap = argparse.ArgumentParser(description="本地发布物料：多平台文案矩阵 / 横竖屏封面 / 规格表 / 校验（不上传）")
    ap.add_argument("action", nargs="?", default="cover", choices=("cover", "kit", "matrix", "all", "verify"))
    ap.add_argument("--film", default="film.json")
    ap.add_argument("--work", default="work")
    ap.add_argument("--out", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--cover-font", default="", help="封面主字体 TTF/OTF 路径（默认自动找 Noto Serif SC）")
    ap.add_argument("--platforms", default="", help="发布矩阵平台（逗号分隔；缺省 douyin,xiaohongshu,shipinhao,kuaishou,bilibili）")
    ap.add_argument("--video", default="", help="封面帧取帧的成片路径（缺省自动找 out/film.mp4；找不到如实记 skipped）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    out = a.out or os.path.join("out", "publish")
    res = []
    try:
        if a.action in ("cover", "all"):
            res.append(make_cover(a.film, a.work, out, a.title, a.cover_font or None))
        if a.action in ("kit", "all"):
            res.append(make_kit(a.film, a.work, out))
        if a.action in ("matrix", "all"):
            res.append(make_matrix(a.film, a.work, out, a.title, a.cover_font or None,
                                   a.platforms or None, a.video or ""))
        if a.action == "verify":
            v = verify_all(a.film, a.work, out, a.platforms or None)
            if a.json:
                print(json.dumps(v, ensure_ascii=False))
            else:
                print("[publish] verify: %s%s" % (v["state"], ("（%s）" % v["reason"]) if v.get("reason") else ""))
                for s in v.get("stale") or []:
                    print("  - " + s)
            return 0 if v.get("ok") else 1
    except PublishError as exc:
        if a.json:
            print(json.dumps(exc.as_dict(), ensure_ascii=False))
        else:
            print("[publish] 失败（%s）：%s" % (exc.code, exc.message))
        return 1
    if a.json:
        print(json.dumps(res if len(res) > 1 else res[0], ensure_ascii=False))
    else:
        for r in res:
            print("[publish] %s" % r.get("kind"))
            for p in r.get("files", []):
                print("  " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
