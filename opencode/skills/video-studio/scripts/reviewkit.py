# -*- coding: utf-8 -*-
"""reviewkit.py — 每镜固定验收帧 + 输出音轨偏移补偿。

两块都是"交付凭据"的地基，故意做成**纯函数**（不读文件、不碰画布），
好让 selfcheck 在不装 ffmpeg 的机器上也能断言。

## 一、每镜固定验收帧（review frames）

问题：抽帧靠手感。同一部片这次抽 3.2s、下次抽 4.7s，"上次那帧是好的"没法复核，
评审也只能对着随手抽的图说话。

做法：在 layout 阶段就把每段的两个帧号**算死并写进 timeline.json**：

    enter   入场后一点点（动作已经起来、还没落定）
    settle  落定后一点点（关键信息已经就在画面上）

两个都夹在 [start, end-1] 里，越界一律夹紧而不是报错——段长由实测语音决定，
短到 1.2s 的过渡句也必须能出两张图。

为什么不取 start / end 本身：start 那帧往往还是上一段的尾巴（转场中点），
end 那帧已经压在下一段的第一帧上，都不代表"这一段长什么样"。

## 二、输出音轨偏移（audio out offset）

ffmpeg 的 AAC 编码器会在音轨前面留 priming 帧，mux 出来的 mp4 里音频相对
视频墙钟会有一个**系统性**偏移（48 kHz、AAC 常见 ~1.28 帧 @30fps）。它不大，
但"音画同步"门禁量的是毫秒级——不补这一项，整片会稳定地早/晚一点点，
然后被误判成 cues 打错。

这里只负责**算**：offset_seconds -> 采样点。真正怎么用（把总线整体后移/前移）
由调用方决定，本模块不碰 numpy。
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess


# 两个帧都离段边界多远（秒）。数值是经验值：进入 0.55s 处主体动作已过半，
# 落定留 0.25s 让缓动收尾完成、同时避开下一段的第一帧。
ENTER_SEC = 0.55
SETTLE_BACK_SEC = 0.25
ENTER_FRAC = 0.35          # 段太短时改用"段长的比例"，但要被下面两个硬夹钳住
SETTLE_FRAC = 0.75

# ---- P0-6 审片证据采样（全部为纯函数；不碰 ffmpeg/PIL，除非调用专门的抽帧/缩略图 helper）----
# beat 帧取场景起点后 0.3s：入场动作（默认 enter 0.45s / 缓动 0.85）还没完全落定，
# 但版式主体已经出现；hyperframes snapshotReview 用同一口径抓"入场稳定后"的一帧。
BEAT_AFTER_START_SEC = 0.3
# 切点接缝条：边界前后各 0.2/0.1s 与切点本身，用来核对转场有没有闪烁/跳变/半截字。
SEAM_OFFSETS = (-0.2, -0.1, 0.0, 0.1, 0.2)
# 360px = 主流手机逻辑宽；缩略图仍保留整幅比例（不裁切），用来检查小屏可读性。
PHONE_WIDTH = 360
# FAIL 自动抽帧的上限：强制看帧但不该把失败轮变成一次全片抽帧。
FAIL_FRAME_MAX = 3
FAIL_FRAME_TIMEOUT_S = 20


def _clamp(v, lo, hi):
    if hi < lo:
        hi = lo
    return lo if v < lo else (hi if v > hi else v)


def review_frames_for_scene(start, end, fps, index=0):
    """单段 -> {enter, settle, enter_s, settle_s}（帧号 int、秒保留 3 位）。

    fps <= 0 时抛 ValueError：调用方一定是从 timeline 里拿的，拿到 0 说明上游坏了，
    静默按 30 会算出一套和成片对不上的帧号（比报错糟得多）。
    """
    fps = int(fps or 0)
    if fps <= 0:
        raise ValueError("fps 必须是正整数，收到 %r" % (fps,))
    s = float(start)
    e = float(end)
    if e <= s:                                  # 0 长段：两张图钉在同一帧，不崩
        e = s + 1.0 / fps
    dur = e - s
    enter_s = s + min(ENTER_SEC, max(0.0, dur * ENTER_FRAC))
    settle_s = e - min(SETTLE_BACK_SEC, max(0.0, dur * (1.0 - SETTLE_FRAC)))
    if settle_s <= enter_s:                     # 极短段：至少隔一帧
        settle_s = enter_s + 1.0 / fps
    last = int(max(s, e - 1.0 / fps) * fps)
    enter_f = int(_clamp(int(round(enter_s * fps)), int(s * fps), last))
    settle_f = int(_clamp(int(round(settle_s * fps)), enter_f, last))
    return {
        "index": int(index),
        "enter": enter_f,
        "settle": settle_f,
        "enter_s": round(enter_f / float(fps), 3),
        "settle_s": round(settle_f / float(fps), 3),
    }


def review_marks(timeline):
    """整条 timeline -> review 块（写进 timeline["review"]）。

    只依赖 scenes[].start/end 与 fps，因此可以在 layout 末尾无条件调用：
    旧 timeline（没有 review 块）照样能跑，重新 layout 一次就补上。
    """
    fps = int((timeline or {}).get("fps") or 30)
    scenes = list((timeline or {}).get("scenes") or [])
    marks = []
    for i, sc in enumerate(scenes):
        m = review_frames_for_scene(sc.get("start", 0.0), sc.get("end", 0.0), fps, i)
        m["id"] = sc.get("id")
        marks.append(m)
    out = {
        "fps": fps,
        "enter_sec": ENTER_SEC,
        "settle_back_sec": SETTLE_BACK_SEC,
        "marks": marks,
        # 评审时要"每段两张"：这里先算总数，评审包拿它核对有没有漏段
        "expect_frames": len(marks) * 2,
        # ---- 以下为附加采样（只增字段，不改 marks / expect_frames 的旧口径）----
        "beat_after_start_sec": BEAT_AFTER_START_SEC,
        "beats": beat_marks(timeline).get("marks") or [],
        "seam_offsets": list(SEAM_OFFSETS),
        "seams": seam_marks(timeline).get("cuts") or [],
    }
    return out


# ---------------------------------------------------------------- 附加采样：beat / 接缝
def _num(value):
    try:
        got = float(value)
    except (TypeError, ValueError):
        return None
    return got if got == got and got not in (float("inf"), float("-inf")) else None


def _valid_scenes(timeline):
    """timeline.scenes 里 start/end 可用的段（不抛异常：坏段跳过，由上游门禁报告）。"""
    out = []
    for i, sc in enumerate((timeline or {}).get("scenes") or []):
        if not isinstance(sc, dict):
            continue
        s, e = _num(sc.get("start")), _num(sc.get("end"))
        if s is None or e is None or e < s:
            continue
        out.append({"index": i, "id": sc.get("id"), "start": s, "end": e})
    return out


def beat_frame_for_scene(start, end, fps, index=0):
    """场景起点后 0.3s 的"入场稳定帧"帧号；夹在 [start, end-1] 内，极短段不越界。

    与 review_frames_for_scene 的 enter 不同：enter 取 0.55s/35% 处（动作起来但没落定），
    beat 固定取 0.3s 处，用来跟参考片/上一版按同一秒点对照；段太短同样夹紧不报错。
    """
    fps = int(fps or 0)
    if fps <= 0:
        raise ValueError("fps 必须是正整数，收到 %r" % (fps,))
    s, e = float(start), float(end)
    if e <= s:
        e = s + 1.0 / fps
    last = int(max(s, e - 1.0 / fps) * fps)
    beat_s = min(s + BEAT_AFTER_START_SEC, e - 1.0 / fps)
    beat_f = int(_clamp(int(round(beat_s * fps)), int(s * fps), last))
    return {"index": int(index), "beat": beat_f, "beat_s": round(beat_f / float(fps), 3)}


def beat_marks(timeline):
    """整条 timeline -> 每段一个 beat 帧（场景起点后 0.3s）。"""
    fps = int((timeline or {}).get("fps") or 30)
    scenes = _valid_scenes(timeline)
    rows = []
    for sc in scenes:
        m = beat_frame_for_scene(sc["start"], sc["end"], fps, sc["index"])
        m["id"] = sc["id"]
        rows.append(m)
    return {"fps": fps, "after_start_sec": BEAT_AFTER_START_SEC, "marks": rows,
            "expect_frames": len(rows)}


def seam_times_for_cut(cut_s, offsets=SEAM_OFFSETS, duration=None):
    """一个切点 -> 接缝条采样秒数（切点 ± 偏移）；越界（<0 或 >duration）的采样丢弃，不硬夹成重复帧。"""
    base = _num(cut_s)
    if base is None or base <= 0:
        return []
    out = []
    for off in offsets:
        t = round(base + float(off), 3)
        if t < 0:
            continue
        if duration is not None and t > float(duration) + 1e-9:
            continue
        out.append({"offset": float(off), "sec": t})
    return out


def seam_marks(timeline):
    """相邻场景的切点列表 + 每个切点 ±0.2/±0.1/0s 的接缝帧号。

    切点取前一段的 end；相邻段首尾不接（比如有意留白/叠化）也按"前一段 end"作为可见景别切点。
    frame 夹在 [0, total_frames-1]；timeline 没有 frames/total 时只给 sec 不给 frame。
    """
    fps = int((timeline or {}).get("fps") or 30)
    scenes = _valid_scenes(timeline)
    total = _num((timeline or {}).get("total"))
    total_frames = None
    raw_frames = _num((timeline or {}).get("frames"))
    if raw_frames is not None and raw_frames > 0:
        total_frames = int(raw_frames) - 1
    elif total is not None and total > 0:
        total_frames = int(round(total * fps)) - 1
    cuts = []
    for i in range(len(scenes) - 1):
        a, b = scenes[i], scenes[i + 1]
        cut_t = round(float(a["end"]), 3)
        if cut_t <= 0 or cut_t > b["end"]:
            continue
        frames = []
        for row in seam_times_for_cut(cut_t, SEAM_OFFSETS, duration=total):
            item = dict(row)
            if total_frames is not None:
                item["frame"] = int(_clamp(int(round(item["sec"] * fps)), 0, max(0, total_frames)))
            frames.append(item)
        if not frames:
            continue
        cuts.append({"cut": len(cuts), "index": len(cuts) + 1, "at": cut_t,
                     "from": a.get("id"), "to": b.get("id"),
                     "sceneBefore": a.get("id"), "sceneAfter": b.get("id"),
                     "frames": frames})
    return {"fps": fps, "offsets": list(SEAM_OFFSETS), "cuts": cuts,
            "expect_frames": sum(len(c["frames"]) for c in cuts)}


# ---------------------------------------------------------------- 手机宽度缩略图 / 对照拼图 / FAIL 抽帧
def file_sha256(path):
    """文件内容 sha256（流式）；读不了返回 None（不猜、不返回空串）。"""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
    except OSError:
        return None
    return h.hexdigest()


def phone_thumbnail(src, dst=None, width=PHONE_WIDTH):
    """把一张验收帧缩到手机逻辑宽（默认 360px），保持比例、不裁切（PIL 惰性导入）。

    为什么是"缩到手机宽"而不是"裁到手机安全区"：这一张图只回答"小屏上字还认不认得"，
    不是版式重排；裁切/安全区由门禁与截图检查负责。
    """
    from PIL import Image
    src = str(src)
    if dst is None:
        stem, _ext = os.path.splitext(src)
        dst = stem + "_phone%d.webp" % int(width)
    im = Image.open(src)
    w, h = im.size
    if w <= 0 or h <= 0:
        raise ValueError("非法图片尺寸：%s" % src)
    tw = max(1, int(width))
    th = max(1, int(round(h * tw / float(w))))
    resized = im.convert("RGB").resize((tw, th), Image.LANCZOS)
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    ext = os.path.splitext(dst)[1].lower()
    if ext in (".jpg", ".jpeg"):
        resized.save(dst, quality=88)
    elif ext == ".webp":
        resized.save(dst, "WEBP", quality=85)
    else:
        resized.save(dst)
    return dst


def phone_sheet(images, out_path, width=PHONE_WIDTH, cols=4, pad=10, bg=(16, 18, 24)):
    """把多张验收帧缩略到手机宽后拼成一张联系表（检查小屏可读性用）。返回 out_path。"""
    from PIL import Image
    imgs = [Image.open(p).convert("RGB") for p in (images or []) if p and os.path.isfile(str(p))]
    if not imgs:
        raise ValueError("没有可拼的手机缩略图")
    tw = max(1, int(width))
    thumbs = []
    for im in imgs:
        w, h = im.size
        th = max(1, int(round(h * tw / float(w))))
        thumbs.append(im.resize((tw, th), Image.LANCZOS))
    cols = max(1, min(int(cols or 1), len(thumbs)))
    rows = (len(thumbs) + cols - 1) // cols
    row_h = max(t.size[1] for t in thumbs)
    sheet_w = cols * tw + (cols + 1) * pad
    sheet_h = rows * row_h + (rows + 1) * pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), bg)
    for i, t in enumerate(thumbs):
        r, c = divmod(i, cols)
        sheet.paste(t, (pad + c * (tw + pad), pad + r * (row_h + pad)))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    sheet.save(out_path)
    return out_path


def compare_sheet(pairs, out_path, width=480, pad=10, bg=(16, 18, 24)):
    """参考 vs 输出 并排对照表。pairs 每项可为 (ref, out) 或 {reference, output, label}。

    两侧各缩到 width，保持比例；缺一侧（None）时那一侧留空，方便诚实标"无参考帧"。
    """
    from PIL import Image
    rows = []
    for item in pairs or []:
        if isinstance(item, dict):
            ref, out = item.get("reference"), item.get("output")
        else:
            ref, out = item
        rows.append((ref, out))
    if not rows:
        raise ValueError("compare_sheet 需要至少一组 (reference, output)")
    tw = max(1, int(width))
    cells = []
    for ref, out in rows:
        sides = []
        for p in (ref, out):
            if p and os.path.isfile(str(p)):
                im = Image.open(str(p)).convert("RGB")
                w, h = im.size
                sides.append(im.resize((tw, max(1, int(round(h * tw / float(w))))), Image.LANCZOS))
            else:
                sides.append(None)
        cells.append(sides)
    cell_h = max((s.size[1] for pair in cells for s in pair if s is not None), default=tw)
    sheet_w = 2 * tw + 3 * pad
    sheet_h = len(cells) * cell_h + (len(cells) + 1) * pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), bg)
    for i, (left, right) in enumerate(cells):
        y = pad + i * (cell_h + pad)
        for col, img in enumerate((left, right)):
            if img is not None:
                x = pad + col * (tw + pad)
                sheet.paste(img, (x, y + (cell_h - img.size[1]) // 2))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    sheet.save(out_path)
    return out_path


_TC_RE = re.compile(r"\b(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?\b")
_SEC_RE = re.compile(r"(?:@|t\s*=|第\s*)?(\d+(?:\.\d+)?)\s*(?:s\b|秒)")
_FRAME_NAME_RE = re.compile(r"(\d+(?:\.\d+)?)s\.(?:png|jpg|jpeg|webp)\b", re.I)
_FRAME_NO_RE = re.compile(r"(?:frame\s*#?|帧\s*#?|第\s*)(\d+)(?:\s*帧)?", re.I)


def _parse_anchor(text, fps, timeline):
    """从一段证据文本里尽力取一个可复现的秒数；取不到返回 None（不猜）。"""
    raw = str(text or "")
    m = _TC_RE.search(raw)
    if m:
        hh, mm, ss, frac = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4) or "0"
        return round(hh * 3600 + mm * 60 + ss + float("0." + frac), 3)
    m = _FRAME_NAME_RE.search(raw)
    if m:
        try:
            return round(float(m.group(1)), 3)
        except ValueError:
            pass
    m = _SEC_RE.search(raw)
    if m:
        try:
            return round(float(m.group(1)), 3)
        except ValueError:
            pass
    m = _FRAME_NO_RE.search(raw)
    if m and fps:
        try:
            fr = int(m.group(1))
            if fr >= 0:
                return round(fr / float(fps), 3)
        except (ValueError, ZeroDivisionError):
            pass
    # 只有 sceneId：退到该场景起点（可复现），并让调用方知道这是场景级锚点
    for sc in _valid_scenes(timeline):
        if sc.get("id") and str(sc["id"]) in raw:
            return round(float(sc["start"]), 3)
    return None


def fail_frame_plan(issues, timeline, max_frames=FAIL_FRAME_MAX):
    """未验证的阻断问题 -> 要强制看的帧列表（确定性、有界、按秒去重）。

    只看 severity ∈ {CRITICAL, MAJOR} 且 status != VERIFIED 的问题；优先用 locator
    （at/frame/sceneId），其次从 evidence 文本里解析秒/时间码/帧文件名。
    """
    fps = int((timeline or {}).get("fps") or 30)
    total = _num((timeline or {}).get("total"))
    scenes = _valid_scenes(timeline)
    out, seen = [], set()
    for issue in issues or []:
        if not isinstance(issue, dict):
            continue
        sev = issue.get("severity")
        status = issue.get("status")
        if sev not in ("CRITICAL", "MAJOR") or status == "VERIFIED":
            continue
        loc = issue.get("locator") if isinstance(issue.get("locator"), dict) else {}
        sec = None
        src = ""
        frame_no = loc.get("frame")
        if isinstance(frame_no, (int, float)) and not isinstance(frame_no, bool) and frame_no >= 0:
            sec = round(float(frame_no) / float(fps), 3)
            src = "locator.frame"
        if sec is None:
            at = _num(loc.get("at") if loc.get("at") is not None else loc.get("time"))
            if at is not None and at >= 0:
                sec, src = round(at, 3), "locator.at"
        if sec is None:
            sid = loc.get("sceneId") or loc.get("scene")
            if sid:
                for sc in scenes:
                    if str(sc.get("id")) == str(sid):
                        sec, src = round(float(sc["start"]) + BEAT_AFTER_START_SEC, 3), "locator.sceneId"
                        break
        if sec is None:
            hit = _parse_anchor(issue.get("evidence"), fps, timeline)
            if hit is not None:
                sec, src = hit, "evidence"
        if sec is None:
            continue
        if total is not None and total > 0:
            sec = max(0.0, min(sec, max(0.0, float(total) - 1.0 / fps)))
        key = round(sec, 1)
        if key in seen:
            continue
        seen.add(key)
        out.append({"issueId": str(issue.get("id") or ""), "severity": sev,
                    "sec": round(sec, 3), "frame": int(round(sec * fps)), "source": src})
        if max_frames and len(out) >= int(max_frames):
            break
    return out


def _ffmpeg_path():
    """定位 ffmpeg：先 exec_locate（同仓库口径），再 PATH；找不到返回 None。"""
    try:
        import exec_locate as EL
        got = EL.locate("ffmpeg")
        if got and got[0]:
            return got[0]
    except Exception:                                   # noqa: BLE001
        pass
    import shutil
    return shutil.which("ffmpeg")


def extract_fail_frames(mp4, plan, outdir, timeout=FAIL_FRAME_TIMEOUT_S):
    """按 fail_frame_plan 从成片抽帧到 outdir（默认 work/review/_failframes/）。

    抽不出来如实记 failed（不伪造图、不因为 ffmpeg/假片抛异常把评分打崩）。
    返回 {dir, attempted, extracted:[{issueId,sec,path,bytes,sha256}], failed:[{issueId,sec,error}]}。
    """
    rows, failed = [], []
    plan = list(plan or [])
    if not plan:
        return {"dir": None, "attempted": 0, "extracted": [], "failed": [], "skipped": "没有可定位的阻断帧"}
    if not mp4 or not os.path.isfile(str(mp4)):
        return {"dir": None, "attempted": len(plan), "extracted": [],
                "failed": [{"issueId": p.get("issueId"), "sec": p.get("sec"), "error": "成片不存在"} for p in plan],
                "skipped": "成片不存在"}
    ff = _ffmpeg_path()
    if not ff:
        return {"dir": None, "attempted": len(plan), "extracted": [],
                "failed": [{"issueId": p.get("issueId"), "sec": p.get("sec"), "error": "找不到 ffmpeg"} for p in plan],
                "skipped": "找不到 ffmpeg"}
    os.makedirs(outdir, exist_ok=True)
    for p in plan:
        iid = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(p.get("issueId") or "issue"))
        dst = os.path.join(outdir, "%s_%05.2fs.png" % (iid[:32], float(p.get("sec") or 0.0)))
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            rows.append({"issueId": p.get("issueId"), "sec": p.get("sec"), "path": dst,
                         "bytes": os.path.getsize(dst), "sha256": file_sha256(dst), "cached": True})
            continue
        cmd = [ff, "-y", "-v", "error", "-ss", "%.4f" % float(p.get("sec") or 0.0),
               "-i", str(mp4), "-frames:v", "1", dst]
        try:
            cp = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except Exception as exc:                        # noqa: BLE001
            failed.append({"issueId": p.get("issueId"), "sec": p.get("sec"), "error": str(exc)[:160]})
            continue
        if cp.returncode != 0 or not os.path.isfile(dst) or os.path.getsize(dst) == 0:
            err = (cp.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            try:
                if os.path.isfile(dst):
                    os.remove(dst)
            except OSError:
                pass
            failed.append({"issueId": p.get("issueId"), "sec": p.get("sec"),
                           "error": (err[-1] if err else "ffmpeg 失败")[:160]})
            continue
        rows.append({"issueId": p.get("issueId"), "sec": p.get("sec"), "path": dst,
                     "bytes": os.path.getsize(dst), "sha256": file_sha256(dst)})
    return {"dir": outdir, "attempted": len(plan), "extracted": rows, "failed": failed}


# ---------------------------------------------------------------- 音轨偏移
def offset_seconds_from_script(script, fps=None):
    """从 film.json 读输出偏移；三种写法都认，MV 缺省 0（不改既有行为）。

    1) mux.audio_offset_ms   数字（毫秒，最直白）
    2) mux.audio_offset_frames  数字（帧）
    3) audio.out_offset_frames  数字（帧，旧口径）
    读到不认识的值一律报错（不静默当 0）：这个参数的坏值会让整片音画错位，
    "以为在补偿，其实没补"是门禁里最难受的一类。
    """
    err = []
    ms = frames = None
    mux = script.get("mux") if isinstance(script.get("mux"), dict) else {}
    aud = script.get("audio") if isinstance(script.get("audio"), dict) else {}
    for key, box, conv in (
            ("audio_offset_ms", mux, "ms"),
            ("audio_offset_frames", mux, "f"),
            ("out_offset_frames", aud, "f")):
        if box.get(key) is None:
            continue
        try:
            val = float(box[key])
        except (TypeError, ValueError):
            err.append("%s 必须是数字，收到 %r" % (key, box[key]))
            continue
        if conv == "ms":
            ms = val
        else:
            frames = val
    if err:
        raise SystemExit("[audio] film.json 偏移写错：" + "；".join(err))
    if ms is not None and frames is not None:
        raise SystemExit("[audio] mux.audio_offset_ms 与 audio_offset_frames 只能写一个")
    if ms is not None:
        return ms / 1000.0
    if frames is not None:
        f = int(fps or 30)
        return float(frames) / float(f)
    return 0.0


def offset_samples(seconds, sr):
    """秒 -> 采样点。四舍五入到整数，避免半采样点的两套口径。"""
    try:
        secs = float(seconds or 0.0)
    except (TypeError, ValueError):
        secs = 0.0
    return int(round(secs * float(sr)))


def shift_signal(x, samples):
    """把一条总线整体**推迟** samples 个采样点（末尾截断，长度不变）。

    为什么推迟而不是提前：mux 之后音频比视频"晚听到"时才需要把它提前；
    但提前要补零到开头会吃掉开头的声音。实际做法交给调用方按探针实测符号定，
    这里只提供一个方向明确、可单测的基础操作。

    samples == 0 原样返回**同一个对象**（不复制）：默认路径零开销，
    大数组不会被无意多拷一份。
    """
    n = int(samples or 0)
    if n == 0 or x is None:
        return x
    total = len(x)
    if abs(n) >= total:
        import numpy as np
        return np.zeros_like(x)
    import numpy as np
    out = np.zeros_like(x)
    if n > 0:                                   # 推迟：前面补 n 个 0
        out[n:] = x[:total - n]
    else:                                       # 提前：掐掉开头 |n| 个采样
        out[:total + n] = x[-n:]
    return out
