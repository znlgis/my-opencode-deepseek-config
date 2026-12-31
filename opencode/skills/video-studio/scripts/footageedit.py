# -*- coding: utf-8 -*-
"""footageedit.py — 素材剪辑生产线的剪辑层。

与零素材线的 render.py 对照看：
  * render.py 的"帧"来自 draw_frame(t, frame)，时间轴由 timeline.json 定；
  * 这里的"帧"来自素材文件，时间轴由**旁白实测时长**反推，镜头长度跟着旁白走。
两条线共同的纪律（一条都不能破）：
  1. 音频先做、画面后做：镜头窗口 = 旁白起点 - lead .. 旁白终点 + tail；
  2. 混音在 numpy 里按采样点叠加，不用 ffmpeg 多输入（Windows 上会非确定性静音）；
  3. 视频与音频总线**严格等长**，否则 -shortest 会悄悄截掉片尾。

只提供函数；命令行入口在 footage.py。画面治理滤镜来自
footagekit.build_treatment_filter，与抽帧预览共用同一份，避免"预览好看、成片不一样"。
"""
from __future__ import annotations

import os
import subprocess
import sys
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import filmkit      # noqa: E402
import footagekit   # noqa: E402

_run = filmkit._run      # 同目录 filmkit 的子进程封装（capture_output，支持 cwd=）
SR = 48000
DEFAULT_LEAD = 0.35
DEFAULT_TAIL = 0.55

# 每条字幕（按 ASS Style）最多允许几行。写入端 write_ass 折行、门禁 F9 判行数
# 都必须用这两个数：以前写入端 Note 折 3 行、门禁一律 <=2 行，多来源版权说明
# （≥164 字）必然折成 3 行，于是**合法的出处卡**每次都被 F9 判 fail（假红）。
MAX_LINES_BY_STYLE = {"Main": 2, "Note": 3}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ============================================================================
# 1. 时间轴：由 TTS 实测时长反推镜头窗口
# ============================================================================

def build_timeline(footage, tts_rows):
    """把实测旁白排成镜头时间轴。

    规则：
      shot_start = start - lead（画面先进，声音后起，听感更稳）
      shot_end   = end + tail + 本句 hold（最后一个字不能贴剪辑点）
      收尾 outro 的留白**并进最后一镜**：预算成独立空档会让视频比音频短，
      assemble 的等长校验会直接拒片（实测差 1.55s 就是这么来的）。
    """
    pacing = footage.get("pacing") or {}
    lead = float(pacing.get("lead", DEFAULT_LEAD))
    tail = float(pacing.get("tail", DEFAULT_TAIL))
    by_id = {str(r["id"]): r for r in tts_rows}
    rows, t = [], 0.0
    for ln in footage["lines"]:
        lid = str(ln["id"])
        dur = float(by_id[lid]["dur"])
        hold = float(ln.get("hold") or pacing.get("hold") or 0.0)
        t += lead
        start = t
        t += dur + hold + tail
        end = start + dur
        # sub（上屏字幕）必须跟着时间轴走：write_ass 只读 timeline 行，行里没有 sub
        # 就退回 text（整句朗读原文），contract 里写的字幕被静默忽略。
        rows.append({"id": lid, "text": str(ln["text"]),
                     "sub": str(ln.get("sub") or ""),
                     "dur": round(dur, 3),
                     "start": round(start, 3), "end": round(end, 3),
                     "hold": round(hold, 3),
                     "shot_start": round(start - lead, 3),
                     "shot_end": round(end + tail + hold, 3)})
    outro = float(pacing.get("outro", 2.2))
    if rows and outro > 0:
        rows[-1]["shot_end"] = round(rows[-1]["shot_end"] + outro, 3)
    total = round(rows[-1]["shot_end"], 3) if rows else 0.0
    for r in rows:
        r["shot_len"] = round(r["shot_end"] - r["shot_start"], 3)
    rows[0]["shot_start"] = 0.0 if rows else 0.0
    return {"total": total, "lead": lead, "tail": tail, "outro": outro,
            "lines": rows, "created": footagekit._now()}


# ============================================================================
# 2. EDL：镜头 -> 源文件时间码（可审计、可手改）
# ============================================================================

def make_edl(footage, timeline, sources_info=None, roughcut=None, transcripts=None):
    """由 lines[].shot 生成 EDL，落盘 work/edl.json（可手改后重跑 cut）。

    两种写法：
      shot: {"source": "film1983", "at": 175.0}          # at = 源文件内绝对秒数
      shot: {"source": "film1983", "at": 175.0, "len": 9.0}
    len 省掉时用时间轴的 shot_len（推荐：改台词后镜头自动跟着变长变短）。

    roughcut：已确认的 work/roughcut.json（dict）。给了就把每个 shot.at 从**原片秒数**
    经 timemap 映射成粗剪后保留时间轴的秒数（len 仍按时间轴/显式秒数，属于粗剪后域）；
    原片秒数保留在 shot.orig_at，edl.roughcut 记录签名与各源粗剪后时长供 F1/F10 核对。
    不给 roughcut 时输出与历史完全一致（footage.json 路径默认不变）。
    transcripts：可选的转写列表，给了就一起跑词级 EDL 不变量（见 edl_word_invariants）。
    """
    srcs = footagekit.source_map(footage)
    rows = {r["id"]: r for r in timeline["lines"]}
    # 只消费**已确认**的粗剪（confirmed=true）：候选永远只是候选，未经确认不得改 EDL。
    rc_doc = roughcut if (isinstance(roughcut, dict) and roughcut.get("confirmed")
                          and roughcut.get("sources")) else None
    rc_sources = (rc_doc or {}).get("sources") or {}
    shots = []
    for ln in footage["lines"]:
        lid = str(ln["id"])
        row = rows[lid]
        shot = ln.get("shot") or {}
        sid = str(shot.get("source") or "")
        if not sid or sid not in srcs:
            raise SystemExit(
                "lines[%s] 没有可用的 shot.source（可选：%s）。\n"
                "  素材线必须给每一句指定画面；只想用一张图就一路指同一个源。"
                % (lid, ", ".join(sorted(srcs))))
        at = shot.get("at")
        if at is None:
            raise SystemExit("lines[%s].shot 缺 at（源文件内绝对秒数）" % lid)
        # 手填的 at/len 是字符串（"175"）时 float() 可以接受，但写错字（"1分30"）会在
        # 这里抛裸 ValueError：栈里看不出是哪一句，用户只能猜。统一转成可读的报错。
        try:
            at_v = float(at)
        except (TypeError, ValueError):
            raise SystemExit("lines[%s].shot.at 必须是秒数（收到 %r）" % (lid, at)) from None
        if at_v < 0:
            raise SystemExit("lines[%s].shot.at=%s 不能是负数" % (lid, at_v))
        try:
            length = float(shot["len"]) if shot.get("len") is not None else row["shot_len"]
        except (TypeError, ValueError):
            raise SystemExit("lines[%s].shot.len 必须是秒数（收到 %r）"
                             % (lid, shot.get("len"))) from None
        if length <= 0.2:
            raise SystemExit("lines[%s] 的镜头长度 %.2fs 过短（至少 0.3s）" % (lid, length))
        row_shot = {"id": lid, "source": sid, "at": round(at_v, 3),
                    "len": round(length, 3), "why": shot.get("why") or "",
                    "text": str(ln["text"])[:60]}
        if rc_doc and sid in rc_sources:
            mapped = footagekit.roughcut_map_time(rc_doc, sid, at_v, snap="forward")
            if mapped is None:
                mapped = at_v
            row_shot["orig_at"] = round(at_v, 3)
            row_shot["at"] = round(float(mapped), 3)
            row_shot["roughcut"] = True
            if abs(float(mapped) - at_v) > 1e-3:
                log("  [roughcut] %s shot.at %.3fs（原片）-> %.3fs（粗剪后）" % (lid, at_v, mapped))
        shots.append(row_shot)
    edl = {"schema": 1, "title": footage.get("title"), "total": timeline["total"],
           "lead": timeline["lead"], "tail": timeline["tail"],
           "shots": shots, "created": footagekit._now()}
    if rc_doc and any(s.get("roughcut") for s in shots):
        edl["roughcut"] = {
            "used": True,
            "sig": rc_doc.get("candidate_sig") or footagekit.roughcut_confirm_sig(rc_doc),
            "confirmed_at": rc_doc.get("confirmed_at"),
            "sources": {sid: {"kept": footagekit.roughcut_kept_duration(rc_doc, sid),
                             "orig_dur": float((rc_doc.get("sources") or {}).get(sid, {}).get("dur") or 0.0)}
                        for sid in sorted({s["source"] for s in shots if s.get("roughcut")})},
        }
    # sources_info 必须传进来才有源时长可比：不传时越界检查会静默"通过"
    # （自检里踩过：at=22 + len=4.4 超过 24s 源，却没报任何问题）。
    return edl, check_edl(edl, footage, sources_info=sources_info,
                          roughcut=rc_doc, transcripts=transcripts)


def check_edl(edl, footage, sources_info=None, roughcut=None, transcripts=None):
    """EDL 静态检查：越界 / 素材缺失 / 总长与时间轴差太多。返回问题列表（空=通过）。

    套用过粗剪的源（edl.roughcut.sources 或 roughcut 参数）按**粗剪后保留时长**判越界，
    而不是原片时长；transcripts 给了且含词级时间戳时追加词级映射不变量问题
    （切点切词只是 advisory，不在这里判失败，见 edl_word_invariants）。"""
    info = sources_info or {}
    srcs = footagekit.source_map(footage)
    rc_used = (edl or {}).get("roughcut") or {}
    rc_kept = {sid: v.get("kept") for sid, v in (rc_used.get("sources") or {}).items()
               if isinstance(v, dict) and v.get("kept") is not None}
    if isinstance(roughcut, dict) and roughcut.get("confirmed"):
        for sid in (roughcut.get("sources") or {}):
            kd = footagekit.roughcut_kept_duration(roughcut, sid)
            if kd is not None:
                rc_kept.setdefault(sid, kd)
    problems = []
    for s in edl["shots"]:
        sid = s["source"]
        if sid not in srcs:
            problems.append("[%s] source=%r 不存在" % (s["id"], sid))
            continue
        rec = info.get(sid) or {}
        # 图片源没有"源内时间码"语义：probe 给它的 dur 是单帧的 0.04s，而 cut 是 -loop 1
        # 铺满本镜。按 dur 判越界会让**每一张静帧**都报越界（实测：png 源 + 3s 镜头
        # -> "at=0.0 + len=3.0 > 源时长 0.04"），静帧素材直接不可用。
        # footage.md 里写的就是"图片源不参与越界"，这里与文档/F1 的未知时长分支对齐。
        is_image = bool(rec.get("is_image")) or Path(str(srcs[sid].get("path") or "")).suffix.lower() in footagekit.IMAGE_EXT
        dur = rec.get("dur")
        if dur and not is_image:
            eff_dur = dur
            if s["source"] in rc_kept and rc_kept[s["source"]] is not None:
                eff_dur = float(rc_kept[s["source"]])
                dur_note = "（粗剪后保留时长；原片 %s）" % dur
            else:
                dur_note = ""
            if s["at"] + s["len"] > eff_dur + 0.05:
                problems.append("[%s] 越界：at=%s + len=%s > 源时长 %s%s（会切到不存在的画面）"
                                % (s["id"], s["at"], s["len"], eff_dur, dur_note))
            if s["at"] < 0:
                problems.append("[%s] at=%s < 0" % (s["id"], s["at"]))
    want = float(edl.get("total") or 0.0)
    got = sum(s["len"] for s in edl["shots"])
    if want and abs(got - want) > 0.6:
        problems.append("镜头总长 %.2fs 与时间轴 %.2fs 差 %.2fs（>0.6s：画面会被截断或留黑）"
                        % (got, want, abs(got - want)))
    # 帧对齐核对：cut 现在是按累计帧切的，Σround(len*fps) 必须等于 round(total*fps)。
    # 不等就说明 EDL 的 len 与时间轴对不上，音画会随片长累积错位（实测 24 镜差 0.469s）。
    if want:
        fps = float((footage.get("video") or {}).get("fps") or 30)
        cum, frames = 0.0, 0
        for s in edl["shots"]:
            f0 = int(round(cum * fps))
            cum += float(s["len"])
            frames += int(round(cum * fps)) - f0
        want_frames = int(round(want * fps))
        if frames != want_frames:
                problems.append("帧数合计 %d 与时间轴 %d 帧不符（差 %d 帧 / %.3fs）："
                                "音画会随片长累积错位，检查 EDL 的 len 与 timeline.total"
                                % (frames, want_frames, frames - want_frames,
                                   (frames - want_frames) / fps))
    if transcripts:
        # 词级不变量：有词级时间戳才查；切点切词只记 warnings（advisory）
        winv = edl_word_invariants(edl, transcripts, footage=footage, roughcut=roughcut)
        if winv.get("checked"):
            problems.extend(winv.get("violations") or [])
    return problems




# ---------------------------------------------------------------- 词级 EDL 不变量（F10 / check_edl 共用）
WORD_MAP_TOL_S = 0.006          # 镜头/词映射误差上限（herk validate-plan 口径 6 ms）
WORD_BOUNDARY_GUARD_S = 0.03    # 切点落进词内部超过它才算"切到词"（首尾 30 ms 余量不算）


def _transcript_source_words(edl, transcripts, footage=None):
    """把转写里的词级时间戳对到 EDL 的 source id 上：source_id 优先，其次 src 路径/stem。"""
    srcs = footagekit.source_map(footage) if footage else {}
    shot_srcs = {str(s.get("source") or "") for s in (edl or {}).get("shots") or []}
    out = {}
    docs = [d for d in (transcripts or []) if isinstance(d, dict)]
    for d in docs:
        ws = footagekit._rc_words(d)
        if not ws:
            continue
        sid = str(d.get("source_id") or "")
        if sid not in shot_srcs:
            sid = ""
            src = d.get("src")
            if src and footage is not None:
                try:
                    target = os.path.normcase(str(Path(str(src)).resolve()))
                except OSError:
                    target = os.path.normcase(os.path.abspath(str(src)))
                for cand in sorted(shot_srcs):
                    if cand not in srcs:
                        continue
                    try:
                        sp = footagekit.source_path(footage, srcs[cand])
                        cur = os.path.normcase(str(sp.resolve()))
                    except (OSError, SystemExit):
                        cur = ""
                    if cur and cur == target:
                        sid = cand
                        break
            if not sid and src:
                stem = Path(str(src)).stem
                cands = [c for c in shot_srcs if c == stem]
                if len(cands) == 1:
                    sid = cands[0]
            if not sid and len(shot_srcs) == 1 and len(docs) == 1:
                sid = next(iter(shot_srcs))
        if sid and sid not in out:
            out[sid] = ws
    return out


def edl_word_invariants(edl, transcripts, *, footage=None, roughcut=None):
    """词级 EDL 映射不变量 + 切点切词 advisory（纯逻辑；herk validate-plan 的裁剪版）。

    只在转写带词级时间戳（--asr-words 产出的 words 或 segs[].words）时真的检查：
      * 套用过粗剪：shot.orig_at 经 timemap 映射必须等于 shot.at（误差 <= 6 ms）；
        词的原片区间经 timemap 投到粗剪后时间轴，再按镜头投到成片秒数，必须落在本镜窗口内；
      * 未套用粗剪：与 [at, at+len) 实际交叠的词投到成片秒数，必须落在本镜窗口内；
        所有镜头的词在成片时间轴上必须单调不降（切点乱序/重叠会被抓出来）；
      * 切点切词（advisory，不判 fail）：词 [a,b] 被镜头 in/out 切点从内部切开超过 30 ms，
        记进 cut_words——"切点不丢词"的核对线索，不阻断。
    返回 {checked, words, mapped, dropped, violations, warnings, cut_words, sources, detail}；
    checked=False 时 reason 写明为什么没查（没有词级时间戳 / 没有 EDL）。"""
    shots = (edl or {}).get("shots") or []
    if not shots:
        return {"checked": False, "reason": "没有 EDL", "words": 0, "mapped": 0, "dropped": 0,
                "violations": [], "warnings": [], "cut_words": [], "sources": [],
                "detail": "没有 EDL，词级不变量未检查"}
    words_by = _transcript_source_words(edl, transcripts, footage=footage)
    if not words_by:
        return {"checked": False,
                "reason": "转写没有词级时间戳（transcribe 加 --asr-words 重转后才有词级不变量）",
                "words": 0, "mapped": 0, "dropped": 0, "violations": [], "warnings": [],
                "cut_words": [], "sources": [],
                "detail": "没有词级时间戳，词级不变量未执行（不是通过）"}
    rc = roughcut if isinstance(roughcut, dict) and roughcut.get("sources") else None
    violations, warnings, cut_words = [], [], []
    covered_any = set()
    film_words = []
    total_words = sum(len(ws) for ws in words_by.values())
    cum = 0.0
    for s in shots:
        s_out_a = cum
        s_out_b = cum + float(s["len"])
        cum = s_out_b
        sid = str(s.get("source") or "")
        ws = words_by.get(sid)
        if not ws:
            continue
        is_rc = bool(s.get("roughcut")) and rc is not None
        at_v, len_v = float(s["at"]), float(s["len"])
        if s.get("roughcut") and rc is None:
            warnings.append("[%s] 镜头标记了 roughcut，但调用方没传 roughcut 文档：只核对了粗剪后域，"
                            "未核对原片->粗剪映射" % s.get("id"))
        if is_rc:
            orig_at = float(s.get("orig_at", at_v))
            expect = footagekit.roughcut_map_time(rc, sid, orig_at, snap="forward")
            if expect is None:
                violations.append("[%s] roughcut timemap 里没有 source=%s 的映射（EDL 是旧的？重跑 --stage edl）"
                                  % (s.get("id"), sid))
            else:
                err = abs(float(expect) - at_v)
                if err > WORD_MAP_TOL_S + 1e-9:
                    violations.append("[%s] EDL at=%.3f 与 roughcut timemap 映射 %.3f 差 %.1f ms"
                                      "（>%.0f ms）：重跑 --stage edl"
                                      % (s.get("id"), at_v, expect, err * 1000.0,
                                         WORD_MAP_TOL_S * 1000.0))
        for w in ws:
            if is_rc:
                ta = footagekit.roughcut_map_time(rc, sid, w["a"], snap=None)
                tb = footagekit.roughcut_map_time(rc, sid, w["b"], snap=None)
                if ta is None or tb is None:
                    # 被粗剪删除 / 跨删除边界的词：不算进任何镜头
                    continue
                a_c, b_c = float(ta), float(tb)
            else:
                a_c, b_c = float(w["a"]), float(w["b"])
            overlap = min(b_c, at_v + len_v) - max(a_c, at_v)
            if overlap <= 0.005:
                continue
            fully = (a_c >= at_v - 0.005) and (b_c <= at_v + len_v + 0.005)
            if fully:
                fa = s_out_a + (a_c - at_v)
                fb = s_out_a + (b_c - at_v)
                if fa < s_out_a - 0.02 or fb > s_out_b + 0.02 or fb < fa - 1e-6:
                    violations.append("[%s] 词「%s」映射到成片 %.3f–%.3fs 超出本镜窗口 %.3f–%.3fs"
                                      % (s.get("id"), w["w"], fa, fb, s_out_a, s_out_b))
                    continue
                covered_any.add((sid, w["a"], w["b"]))
                film_words.append((s_out_a, fa, fb, s.get("id"), sid, w["w"]))
                continue
            # 词被镜头边界切开：只有切入词内部超过 guard 才记 advisory
            for bd, which in ((at_v, "in"), (at_v + len_v, "out")):
                if a_c + WORD_BOUNDARY_GUARD_S < bd < b_c - WORD_BOUNDARY_GUARD_S:
                    item = {"shot": s.get("id"), "source": sid, "boundary": which,
                            "t": round(bd, 3), "word": w["w"], "word_a": round(a_c, 3),
                            "word_b": round(b_c, 3),
                            "overlap_ms": round(min(bd - a_c, b_c - bd) * 1000.0, 1)}
                    if is_rc:
                        ot = footagekit.roughcut_unmap_time(rc, sid, bd)
                        if ot is not None:
                            item["orig_t"] = round(ot, 3)
                    cut_words.append(item)
    # 单调性：成片时间轴上的词按镜头顺序不得倒退（重叠/乱序镜头会违反）
    prev = None
    for it in sorted(film_words, key=lambda x: (x[1], x[0])):
        if prev is None:
            prev = it
            continue
        if it[1] >= prev[1] - 0.02:
            if it[1] > prev[1]:
                prev = it
            continue
        violations.append("词级映射在成片时间轴上不单调：%s「%s」@%.3fs 早于前词 %s「%s」@%.3fs"
                          % (it[3], it[5], it[1], prev[3], prev[5], prev[1]))
    mapped = len(covered_any)
    dropped = max(0, total_words - mapped)
    detail = ("词 %d 个：入镜 %d / 未进保留区间 %d；切点切词 %d 处（advisory）；不变量违例 %d"
              % (total_words, mapped, dropped, len(cut_words), len(violations)))
    return {"checked": True, "words": total_words, "mapped": mapped, "dropped": dropped,
            "violations": violations, "warnings": warnings, "cut_words": cut_words,
            "sources": sorted(words_by.keys()),
            "tolerance": {"map_s": WORD_MAP_TOL_S, "boundary_guard_s": WORD_BOUNDARY_GUARD_S},
            "detail": detail}

# ============================================================================
# 3. cut：切镜（画面治理 + 音轨分离）
# ============================================================================

def cut_shots(footage, edl, work, *, crf=16, preset="veryfast"):
    """按 EDL 逐镜切出统一画幅的片段，同时抽出该镜的原声音轨。

    单独抽音轨的原因：素材自带的解说/对白是污染源，但里面也有枪炮、脚步、风和水
    这些有用环境声。素材线的做法是把原声整体压到很低（默认约 -18 dB）当环境层，
    而不是整段静音——静音会让画面显得"死"。
    """
    work = Path(work)
    segs = work / "segs"
    segs.mkdir(parents=True, exist_ok=True)
    srcs = footagekit.source_map(footage)
    video_cfg = footage.get("video") or {}
    # treatment 按**源**编译：全片一套 crop 只对同构素材成立，真实素材是混分辨率的
    # （4:3 档案片 / 竖屏手机 / 2.39 宽银幕）。sources[].treatment 深合并到全片 treatment 上。
    # 结果按 (源 id, 帧数) 缓存：同一源复用多次时滤镜串一模一样，不必重算。
    vf_cache = {}
    # 帧对齐切镜：逐镜 -t 取整会在 20+ 镜时累积到半秒级的音画错位
    # （实测 24 镜差 0.469s，表现为后段字幕/叠加层落后画面，还可能被帧级质检误报成闪烁）。
    # 这里按**累计帧**分配每镜帧数，Σframes == round(total*fps)，与时间轴严格一一对应。
    fps = float((footage.get("video") or {}).get("fps") or 30)
    audio_cache = {}

    def _src_has_audio(path):
        """源文件有没有音轨（每个源只探一次）。

        没有音轨的源很常见：图片、--download-sections 只给视频流的分段下载。
        这类源不抽音轨，cut.json 里记 audio=None（表示"本来就没有"，不是"丢了"）；
        探测失败（streams 为空）时按有音轨处理，让下面的退出码检查去报错，
        而不是把"没探到"当"没音轨"静默丢一条环境声。
        """
        key = str(path)
        if key not in audio_cache:
            raw = filmkit.probe(key) or {}
            streams = raw.get("streams") or []
            audio_cache[key] = (any(x.get("codec_type") == "audio" for x in streams)
                                if streams else True)
        return audio_cache[key]

    src_info = {}

    def _src_info(path):
        """源体检（只探一次）：旋转角与显示宽高是切镜几何的唯一依据。

        竖拍素材容器里是 1920x1080 + rotation 90，显示是 1080x1920。crop 写在显示空间，
        与容器宽高比对就会"看着只裁了点边"却让 ffmpeg 直接 rc=-22（Invalid too big）。
        探测失败不在这里炸：让下面的 ffmpeg 报错，但报错文案会区分几何与素材太短。
        """
        key = str(path)
        if key not in src_info:
            try:
                src_info[key] = footagekit.probe_file(path)
            except SystemExit:
                src_info[key] = {}
        return src_info[key]

    out = []
    cum = 0.0
    for i, s in enumerate(edl["shots"]):
        # edl.json 可以手改/来自别的工具：id 会进 segs/<n>_<id>.mp4 文件名，必须在落盘前
        # 和 sources[].id 同口径校验（load_footage 已守正常路径，这里守被改过的 EDL）。
        if not footagekit.valid_id(s.get("id")):
            raise SystemExit("[cut] 第 %02d 镜的 id=%r 非法：只允许字母、数字、下划线、点、连字符"
                             "（^[A-Za-z0-9_.-]+$）。edl.json 被手改过？改回合法 id 再切"
                             % (i, s.get("id")))
        src = footagekit.source_path(footage, srcs[s["source"]])
        if not src.exists():
            raise SystemExit("[cut] 素材不存在：%s（source=%s，先跑 --stage fetch）"
                             % (src, s["source"]))
        dst = segs / ("%02d_%s.mp4" % (i, s["id"]))
        wav = segs / ("%02d_%s.wav" % (i, s["id"]))
        f0 = int(round(cum * fps))
        cum += float(s["len"])
        f1 = int(round(cum * fps))
        n = max(1, f1 - f0)                      # 本镜帧数（累计差，不是单段四舍五入）
        span = n / fps                           # 与画面严格等长的秒数
        still = src.suffix.lower() in footagekit.IMAGE_EXT
        # 图片源只有一帧：不加 -loop 1 时 -frames:v n 也只输出 1 帧（实测 0.033s），
        # 成片会拼成一堆 1 帧碎片、assemble 的等长校验直接拒片。静帧按 -loop 1 铺满本镜。
        lead = ["-loop", "1"] if still else []
        # 静帧才加运动：视频源自带运动，再叠 zoompan 是画蛇添足且会重采样两遍
        tr = footagekit.treatment_for(footage, srcs[s["source"]])
        info = {} if still else _src_info(src)
        rotation = int(info.get("rotation") or 0) % 360
        disp_w = int(info.get("display_width") or info.get("width") or 0)
        disp_h = int(info.get("display_height") or info.get("height") or 0)
        # 几何预检：crop 是显示空间坐标，尺寸超过帧会让 ffmpeg 在滤镜里 rc=-22。
        # 判据与 ffmpeg 实测行为对齐（960x412 帧上 crop=960:412:0:44 仍 rc=0、
        # crop=960:413:0:44 才 rc=-22）：**只有 w/h 超过帧尺寸才算几何错误**，
        # 偏移越界由 ffmpeg 自己截断，不在这里误杀（基线自检里就有 379px@y=44 这种
        # "底边溢出但尺寸合法"的 crop）。旧报错写死"素材比镜头短"，把人引到 EDL 的
        # at/len 上反复调参——这才是这次要分开的两类失败。
        crop_box = footagekit.parse_crop(tr)
        if crop_box and disp_w and disp_h:
            cw, chh, cx, cy = crop_box
            if cw < 2 or chh < 2 or cw > disp_w or chh > disp_h:
                raise SystemExit(
                    "[cut] 第 %02d 镜（%s）crop=%d:%d:%d:%d 的尺寸超出素材显示尺寸 %dx%d —— "
                    "这是**几何错误**，与素材长短无关。\n"
                    "  源 %s 旋转=%d°，容器宽高 %sx%s（显示宽高 %sx%s）。"
                    "crop/字幕带/水印框都按显示空间写：\n"
                    "  要么把 crop 缩到 %dx%d 以内，要么给该源单独写 sources[].treatment.crop。"
                    % (i, s["id"], cw, chh, cx, cy, disp_w, disp_h, src.name, rotation,
                       info.get("width"), info.get("height"), disp_w, disp_h,
                       disp_w, disp_h))
        log("  [cut] %02d %-8s %-24s at=%7.2f len=%.2f (%d 帧)%s" %
            (i, s["id"], src.name, s["at"], span, n,
             ("  旋转=%d° 显示=%dx%d" % (rotation, disp_w, disp_h)) if rotation else ""))
        ck = (s["source"], n if still else 0, rotation)
        if ck not in vf_cache:
            vf_cache[ck] = footagekit.build_treatment_filter(
                tr, video_cfg, motion=tr.get("motion") if still else None,
                frames=n if still else None, src_rotation=rotation)
        vf = vf_cache[ck]
        # -noautorotate 只加给旋转过的视频源：转正改由滤镜链的 transpose 显式完成，
        # 否则 ffmpeg 自动转一次 + 滤镜再转一次 = 转两遍（180° 素材正好转回原样）。
        # 静帧不加：图片的 EXIF 旋转靠 ffmpeg 默认行为，关了反而会倒。
        rot_args = ["-noautorotate"] if (rotation and not still) else []
        p = _run([filmkit.FFMPEG, "-v", "error", "-y"] + lead + rot_args + [
            "-ss", "%.3f" % s["at"], "-i", str(src), "-frames:v", str(n),
            "-r", "%g" % fps, "-vf", vf, "-an",
            "-c:v", "libx264", "-crf", str(crf), "-preset", preset,
            "-pix_fmt", "yuv420p", str(dst)])
        if p.returncode != 0 or not dst.exists():
            err_tail = (p.stderr or b"").decode("utf-8", "replace").strip()[-600:]
            hint = ("  先看 stderr 里的 [Parsed_*] / Invalid 一行：crop/scale 与素材显示尺寸"
                    "%dx%d 不符属于**几何错误**（改 treatment 或 sources[].treatment）；"
                    "只有没有任何滤镜报错、仅是帧数不足时，才是素材比镜头短"
                    "（at=%.2fs + len=%.2fs 超出源可用画面）。"
                    % (disp_w, disp_h, s["at"], span))
            raise SystemExit("[cut] 第 %02d 镜（%s）切镜失败（ffmpeg exit=%d）：\n%s\n%s"
                             % (i, s["id"], p.returncode, err_tail, hint))
        # 源素材比镜头短时 ffmpeg 会"成功"但只给几帧：必须自己量一遍，
        # 否则音画从这一镜起累积错位，最后在 assemble 里被含糊地报成"音视频不一致"。
        try:
            seg_dur = filmkit.media_dur_checked(str(dst), "切出的镜头")
        except RuntimeError as e:
            raise SystemExit("[cut] 第 %02d 镜（%s）读不出时长（素材可能比镜头短）：%s"
                             % (i, s["id"], e)) from None
        if seg_dur < span - 1.5 / fps:
            raise SystemExit("[cut] 第 %02d 镜（%s）只切到 %.3fs，应切 %.3fs："
                             "素材比镜头短（at=%.2fs + len=%.2fs 超出源可用画面）。\n"
                             "  改 EDL 的 at/len，或给这段旁白换更长的素材"
                             % (i, s["id"], seg_dur, span, s["at"], span))
        has_audio = (not still) and _src_has_audio(src)
        if has_audio:
            p = _run([filmkit.FFMPEG, "-v", "error", "-y", "-ss", "%.3f" % s["at"],
                      "-t", "%.4f" % span, "-i", str(src), "-vn",
                      "-af", "aresample=%d" % SR, "-ac", "2", "-ar", str(SR), str(wav)])
            if p.returncode != 0 or not wav.exists():
                raise SystemExit("[cut] 第 %02d 镜（%s）抽原声失败（ffmpeg exit=%d）：%s"
                                 % (i, s["id"], p.returncode,
                                    (p.stderr or b"").decode("utf-8", "replace").strip()[-600:]))
        else:
            log("  [cut] %02d %s 没有音轨（图片源 / 分段下载只给视频流）：本镜环境层跳过"
                % (i, s["id"]))
        out.append({"id": s["id"], "video": str(dst),
                    "audio": str(wav) if has_audio else None,
                    "len": round(span, 4), "frames": n,
                    "at": s["at"], "source": s["source"]})
    return out


# ============================================================================
# 4. 混音：旁白 + 环境层 + 配乐，采样级叠加
# ============================================================================

def decode_audio(path, sr=SR):
    """解成 (N,2) float32；单声道自动复制成双声道，保证总线形状统一。

    解码失败**必须抛错**，不能返回空数组：调用方会把它直接加进总线，
    空数组等于"这一轨整条消失"，而 QC 报告里看不出任何痕迹。
    （2026-11 审查实测：素材路径存在但内容坏时，原实现静默丢轨。）
    """
    import numpy as np
    proc = subprocess.run([filmkit.FFMPEG, "-v", "error", "-i", str(path),
                           "-f", "f32le", "-ac", "2", "-ar", str(sr), "-"],
                          capture_output=True)
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("音频解码失败（%s，ffmpeg rc=%d）：%s"
                           % (path, proc.returncode, (tail[-1] if tail else "无 stderr")[:200]))
    a = np.frombuffer(proc.stdout, dtype=np.float32)
    if len(a) % 2:
        a = a[:-1]
    if a.size == 0:
        raise RuntimeError("音频解码结果为空（%s）：文件存在但没有可解的音轨" % path)
    return a.reshape(-1, 2).copy()


def mix_tracks(tts_rows, timeline, cut_rows, footage, work):
    """三条总线叠加：旁白（voice_gain=1.0）/ 素材原声（env_gain≈0.05）/ 配乐（music_gain≈0.05）。

    总长取 timeline.total 而不是各轨自然长度：视频按时间轴拼，音频必须同长。
    """
    import numpy as np
    audio = footage.get("audio") or {}
    work = Path(work)
    total = float(timeline["total"])
    n = int(round(total * SR))
    # 三条总线分开建：旁白 / 环境 / 配乐。分开是为了能对"非人声轨"做侧链 ducking，
    # 最后再相加 —— 全都往一个 bus 里加就没法只压配乐了。
    bus = np.zeros((n + SR, 2), dtype=np.float32)          # 旁白
    env_bus = np.zeros((n + SR, 2), dtype=np.float32)      # 素材原声
    music_bus = np.zeros((n + SR, 2), dtype=np.float32)    # 配乐

    def add(path, at, gain, loop=False, *, required=True, label="", dest=None):
        # 缺失的音轨必须炸：静默 return 等于"这条轨整条消失"，而 QC 只看音画等长
        # （等长比的是总线长度，丢一条轨看不出来）。audio=None 表示"这个源本来就没有
        # 音轨"（图片 / 分段下载只给视频流），由调用方显式传 None，不算缺失。
        if path is None or str(path) == "":
            return
        p = Path(path)
        if not p.is_file():
            if not required:
                log("  [mix] WARN 跳过缺失音轨 %s（%s）" % (p, label or "可选轨"))
                return
            raise SystemExit("[mix] 缺音轨 %s（%s）：不会静默丢轨，先补文件或重跑对应阶段"
                             % (p, label or "必需轨"))
        a = decode_audio(p) * float(gain)
        tgt = bus if dest is None else dest
        i0 = int(round(max(0.0, at) * SR))
        if loop and a.shape[0]:
            while i0 < tgt.shape[0]:
                j = min(tgt.shape[0], i0 + a.shape[0])
                tgt[i0:j] += a[:j - i0]
                i0 += a.shape[0]
            return
        j = min(tgt.shape[0], i0 + a.shape[0])
        if j > i0:
            tgt[i0:j] += a[:j - i0]

    rows = {r["id"]: r for r in timeline["lines"]}
    for r in tts_rows:
        add(work / "tts" / (str(r["id"]) + ".mp3"),
            rows[str(r["id"])]["start"], float(audio.get("voice_gain", 1.0)),
            label="旁白 %s（先跑 --stage tts）" % r["id"])
    # 旁白侧链包络：先把"有人声的时间段"记成 0/1 掩码，后面给配乐 / 环境层做 ducking。
    # 文档（SKILL.md「声音三层」/ audio.md §13.2.1）承诺"人声处再压 6 dB"，素材线原先
    # 没有实现，只能靠把 BGM 整体压小 —— 那等于全片都闷。
    voice_db = float(audio.get("voice_duck_db", 6.0))
    duck_mask = None
    if voice_db > 0:
        duck_mask = np.zeros(bus.shape[0], dtype=np.float32)
        for r in tts_rows:
            row = rows.get(str(r["id"])) or {}
            s = int(round(max(0.0, float(row.get("start") or 0.0)) * SR))
            e = int(round(min(total, float(row.get("end") or 0.0)) * SR))
            if e > s:
                duck_mask[s:min(e, duck_mask.shape[0])] = 1.0
        # 30ms 起落，避免硬切换出咔哒声
        ramp = max(1, int(0.03 * SR))
        kern = np.ones(ramp, dtype=np.float32) / ramp
        duck_mask = np.convolve(duck_mask, kern, mode="same")
        duck_gain = 10.0 ** (-voice_db / 20.0)
        log("  [mix] 旁白侧链：人声处压 %.1f dB（%d 句）" % (voice_db, len(tts_rows)))

    def duck(x):
        """按旁白包络压低一条轨（返回新的数组，不改原对象）。"""
        if duck_mask is None:
            return x
        m = duck_mask[: x.shape[0]]
        if m.shape[0] < x.shape[0]:
            m = np.pad(m, (0, x.shape[0] - m.shape[0]), mode="edge")
        g = (1.0 - m * (1.0 - duck_gain))[:, None]
        return x * g

    # 默认 0.05 而不是 0.12：0.12 时 F6（旁白/背景 >= 12 dB）实测只有 12.1 dB 余量，
    # 换一批环境声更响的素材就翻红。素材原声在这里的作用只是"别让画面死掉"，不需要更响。
    env_gain = float(audio.get("env_gain", 0.05))
    if env_gain > 0:
        for c in cut_rows:
            add(c.get("audio"), rows[c["id"]]["shot_start"], env_gain, dest=env_bus,
                label="镜头 %s 的原声（先跑 --stage cut）" % c["id"])
    # 默认 0.05（≈ -26 dB）：F6 要求"旁白比间隙高 >=12 dB"，而 BGM 自身约 -9.4 dBFS，
    # 用旧默认 0.10 时理论差只有 9.4 dB —— 按文档默认值配出来的片子过不了自家门禁
    # （本会话实测 6.0 dB，降到 0.034 才 13.9 dB）。0.05 在旁白偏轻时仍留余量。
    music_gain = float(audio.get("music_gain", 0.05))
    if music_gain > 0:
        mf = audio.get("music_file")
        if mf:
            # 相对路径以 footage.json 所在目录（load_footage 写入 _base）为基准，与零素材线
            # filmkit.music_file_path 的口径一致；不能按 cwd 解析——同一份配置换目录运行
            # （如 --footage proj/footage.json）会找不到配乐或拿到 cwd 下同名的另一首。
            mf_path = Path(str(mf))
            if not mf_path.is_absolute():
                mf_path = Path(str(footage.get("_base") or ".")) / mf_path
            add(str(mf_path), 0.0, music_gain, loop=True, dest=music_bus,
                label="audio.music_file（footage.json 指定的配乐）")
        else:
            mpath = work / "music.wav"
            if not mpath.exists():
                from musicgen import render as music_render
                spec = dict(audio.get("music") or {})
                spec.setdefault("duration", round(total, 3))
                log("  [music] musicgen 现场编排 %.1fs 配乐" % total)
                samples, rep = music_render(**spec)
                filmkit.wav_write(str(mpath), samples)
                log("  [music] %s（%s BPM / %s）"
                    % (mpath.name, rep.get("bpm"), rep.get("key") or rep.get("scale")))
            add(mpath, 0.0, music_gain, loop=True, dest=music_bus)

    # 侧链：人声段把环境层与配乐压 duck_gain 倍，间隙恢复（30ms 起落，避免咔哒声）。
    # 这条是 SKILL.md「声音三层」与 audio.md §13.2.1 承诺过的行为，之前素材线没实现。
    if duck_mask is not None and voice_db > 0:
        bus = bus + duck(env_bus) + duck(music_bus)
        log("  [mix] 侧链已应用：人声段配乐/环境 -%.1f dB" % voice_db)
    else:
        bus = bus + env_bus + music_bus

    peak = float(np.abs(bus).max()) if bus.size else 0.0
    log("  [mix] 叠加峰值 %.3f" % peak)
    if peak > 0.92:
        bus *= 0.92 / peak
        log("  [mix] 软限幅至 0.92（原 %.3f）" % peak)
    out = work / "mix.wav"
    pcm = (np.clip(bus[:n], -1.0, 1.0) * 32767.0).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    log("  [mix] -> %s（%.2fs）" % (out.name, n / float(SR)))
    return str(out)


# ============================================================================
# 5. 字幕：ASS（PlayRes = 输出分辨率，字号/位置都是像素）
# ============================================================================

ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font},{size},&H00F2F2F2,&H000000FF,&H80101010,&H96000000,-1,0,0,0,100,100,{spacing},0,1,{outline},{shadow},2,{ml},{mr},{mv},1
Style: Note,{font},{note_size},&H00C8C8C8,&H000000FF,&H80101010,&H96000000,0,0,0,0,100,100,1,0,1,1.4,0.8,2,{ml},{mr},{note_mv},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _ts(sec):
    # 先化成"厘秒"整数再拆 h/m/s：直接 "%05.2f" 会把 59.996 打成 "60.00"，
    # 得到 "0:00:60.00" 这种非法 ASS 时间戳（libass 解析结果不可靠，字幕会错位/丢行）。
    cs = int(round(max(0.0, float(sec)) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return "%d:%02d:%02d.%02d" % (h, m, s, cs)


def write_ass(timeline, footage, path):
    """生成 ASS 字幕（逐句对齐旁白）+ 片尾出处卡。

    三条硬约束（每一条都来自真实返工）：
      1. 换行用单反斜杠 + N（ASS 规范），ASS 头是 WrapStyle:2，不显式断行就会横穿画面；
      2. 每行像素宽必须 <= 安全宽——判据与门禁（F9）用同一把尺子（filmkit.text_w）；
      3. 行数按 Style 分：Main 最多 2 行、Note（出处卡）最多 3 行——与 F9 共用
         MAX_LINES_BY_STYLE 常量（各写一份就会出现"写端 3 行、门禁 2 行"的假红）；
         ASS 的 Style 只有一个字号，所以只能**全局选一个字号**，
         用该字号把所有句子重新折行，直到全部满足 1/2/3（逐句降字号会让 Style 对不上）。
    """
    video = footage.get("video") or {}
    w = int(video.get("width") or 1920)
    h = int(video.get("height") or 1080)
    sub = footage.get("subtitle") or {}
    size = int(sub.get("size", 46))
    note_size = int(sub.get("note_size", max(24, int(size * 0.62))))
    margin_v = int(sub.get("margin_v", max(28, int(h * 0.035))))
    ml = int(sub.get("margin_l", 110))
    mr = int(sub.get("margin_r", 110))
    max_w = max(240, int(w) - ml - mr)
    safe_w = int(max_w * 0.97)      # 折行留 3% 余量：标点会被整体补到行尾
    family = (sub.get("family") or "sans")
    NL = chr(92) + "N"
    try:
        import filmkit as _K
        _wrap = _K.wrap_cn
        _font = _K.font
        _tw = _K.text_w
    except Exception:                                        # noqa: BLE001
        _K = None

    def _lines_at(text, sz, max_lines=2):
        """按给定字号折行；行数或宽度不满足就返回 None（由调用方降字号）。"""
        if _K is None:
            return [text]
        f = _font(max(14, int(sz)), "reg", family)
        lines = _wrap(text, f, safe_w)
        if len(lines) > max_lines:
            return None
        if any(_tw(x, f) > max_w for x in lines):
            return None
        return lines

    halfwidth = bool(sub.get("halfwidth_commas", True))
    # 老 work/timeline.json（本次修复之前生成）没有 sub 键：按 id 回查 footage["lines"]，
    # 否则"只重跑 assemble"的工程仍会拿整句原文上屏。回查不到才退回朗读文本。
    lines_by_id = {}
    for _ln in footage.get("lines") or []:
        if isinstance(_ln, dict) and _ln.get("id") is not None:
            lines_by_id[str(_ln.get("id"))] = _ln
    items = []
    for r in timeline["lines"]:
        src_line = lines_by_id.get(str(r.get("id"))) or {}
        text = str(r.get("sub") or src_line.get("sub") or r["text"])
        if halfwidth:
            text = text.replace(",", "，")
        items.append((r, text))
    credit = footage.get("credit") or {}
    ct = str(credit.get("text") or "")

    gsize = int(size)
    main_lines = None
    while gsize >= 14:
        trial = []
        ok = True
        for _r, text in items:
            ls = _lines_at(text, gsize, MAX_LINES_BY_STYLE["Main"])
            if ls is None:
                ok = False
                break
            trial.append(ls)
        if ok:
            main_lines = trial
            break
        gsize = int(gsize * 0.94)
    if main_lines is None:
        # 极端兜底：按 14px 折行，再按宽度硬切（宁可三行，也不让字出画）
        gsize = 14
        f14 = _font(14, "reg", family) if _K else None
        main_lines = []
        for _r, text in items:
            base = _wrap(text, f14, safe_w) if _K else [text]
            out2 = []
            for seg in base:
                while _K and seg and _tw(seg, f14) > max_w:
                    lo, hi = 1, len(seg)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        if _tw(seg[:mid], f14) <= max_w:
                            lo = mid
                        else:
                            hi = mid - 1
                    out2.append(seg[:max(1, lo)])
                    seg = seg[max(1, lo):]
                if seg:
                    out2.append(seg)
            main_lines.append(out2)

    ev = []
    for (r, _text), ls in zip(items, main_lines):
        ev.append("Dialogue: 0,%s,%s,Main,,0,0,0,,%s"
                  % (_ts(r["start"]), _ts(r["end"] + 0.15), NL.join(ls)))
    if ct:
        nsize = int(note_size)
        clines = None
        while nsize >= 14:
            ls = _lines_at(ct, nsize, MAX_LINES_BY_STYLE["Note"])
            if ls is not None:
                clines = ls
                note_size = nsize
                break
            nsize = int(nsize * 0.94)
        if clines is None:
            clines = _wrap(ct, _font(14, "reg", family), safe_w) if _K else [ct]
            note_size = 14
        # 出处卡必须排在**最后一句字幕之后**：原来默认 at=total-2.6，若最后一句还没说完
        # （末句 end 常到 total-0.8）就会和署名同屏叠字（实测重叠 1.8s）。
        # 用户显式写了 at 也一律夹到末句结束之后 —— 叠字是硬错误，不该靠人记得算。
        last_end = max([float(r["end"]) for r in timeline["lines"]] or [0.0])
        total_t = float(timeline["total"] or 0.0)
        # 末句字幕会渲染到 end+0.15（见上面 Main 的写盘），所以出处卡最早从那里开始；
        # 若片尾留白不够（最后一句几乎顶到片尾），就把出处卡挤进最后的尾巴上，
        # 但**绝不允许早于字幕结束** —— 叠字是硬错误，宁可署名显示时间短。
        floor = last_end + 0.20
        c_start = max(float(credit.get("at") or max(0.0, total_t - 2.6)), floor)
        c_end = float(credit.get("end") or max(c_start + 1.2, total_t - 0.15))
        c_end = max(c_end, c_start + 0.5)
        if c_start >= total_t - 0.55:
            # 片尾连 0.5s 留白都不够：出处卡只能和最后一句字幕同屏 —— 这是叠字，是硬错误。
            # 不静默压缩（那样等于用"看起来出片了"掩盖交付缺陷），直接报错并给最小修法。
            raise SystemExit(
                "[subs] 片尾留白不足：最后一句字幕 %.2fs 结束，片长 %.2fs，中间只剩 %.2fs，"
                "放不下片尾出处卡。\n"
                "  修法（任选）：把 pacing.outro 加到 %.1f；或给最后一句加 hold；"
                "或缩短最后一句 sub。\n"
                "  也可以写 credit.at 明确指定位置，但必须落在 %.2fs 之后。"
                % (last_end + 0.15, total_t, max(0.0, total_t - last_end - 0.15),
                   0.8, last_end + 0.2))
        ev.append("Dialogue: 0,%s,%s,Note,,0,0,0,,%s"
                  % (_ts(c_start), _ts(c_end), NL.join(clines)))

    head = ASS_HEAD.format(
        w=w, h=h, font=sub.get("font") or "Microsoft YaHei", size=gsize,
        spacing=sub.get("spacing", 1.2), outline=sub.get("outline", 2.2),
        shadow=sub.get("shadow", 1.4), ml=ml, mr=mr, mv=margin_v,
        note_size=note_size,
        note_mv=max(10, margin_v - int(gsize * 0.7)))
    Path(path).write_text(head + "\n".join(ev) + "\n", encoding="utf-8")
    log("  [subs] %s（%d 条，主字幕 %dpx）" % (Path(path).name, len(ev), gsize))
    return {"path": str(path), "lines": len(ev)}

def ass_filter(path):
    """ASS 滤镜参数：转义后的**绝对路径**（不再依赖 cwd）。

    以前用"cd 到 ass 目录 + 只写文件名"绕 Windows 盘符冒号，但这只在文件名不含
    [ ] , ; ' 时成立——文件名带这些字符时滤镜串照样被拆坏（素材从网上下载时很常见）。
    现在统一走 filmkit.escape_filter_path()：反斜杠归一 + 特殊字符前置反斜杠 + 单引号包裹，
    绝对路径也能安全进滤镜串；assemble 仍保留 cwd（对同名相对资源无害）。
    """
    # 单引号路径在滤镜串里无法表达（见 filmkit.filter_safe_path 的实测说明）：
    # 先复制到同目录的安全名再转义，否则 libass 拿到被截断的路径、字幕静默不烧。
    safe = filmkit.filter_safe_path(Path(path).resolve())
    return "ass=filename='%s'" % filmkit.escape_filter_path(safe)


# ============================================================================
# 6. assemble：拼接 + 字幕 + loudnorm 成片
# ============================================================================

def _concat_escape(path):
    r"""concat 列表里的单引号转义。

    ffmpeg 的 concat demuxer 用 '...' 包路径，**不支持 \' 转义**，标准写法是把
    单引号写成 '\''（先闭合、再转义引号、再重开）。不转义时 Windows 上
    "Bob's work" 这类目录名会让列表在引号处提前结束，ffmpeg 报 No such file。
    """
    return str(path).replace("'", "'\\''")


def concat_video(cut_rows, work):
    """按顺序拼接镜头（流拷贝，不二次编码）。"""
    work = Path(work)
    if not cut_rows:
        raise SystemExit("没有可拼接的镜头（cut.json 为空）：先跑 --stage cut")
    lst = work / "concat.txt"
    lines = ["file '%s'" % _concat_escape(Path(c["video"]).resolve().as_posix())
             for c in cut_rows]
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = work / "silent.mp4"
    p = _run([filmkit.FFMPEG, "-v", "error", "-y", "-f", "concat", "-safe", "0",
              "-i", str(lst), "-c", "copy", str(out)])
    # _run 不检查退出码：拼接失败时原来只会在日志里写 "0.00s" 并把不存在的文件
    # 交给 assemble。这里必须自己判。
    if p.returncode != 0 or not Path(out).exists():
        raise SystemExit("concat 拼接失败（ffmpeg exit=%d）：\n%s"
                         % (p.returncode,
                            (p.stderr or b"").decode("utf-8", "replace").strip()[-800:]))
    try:
        dur = filmkit.media_dur_checked(str(out), "拼接后的无声视频")
    except RuntimeError as e:
        raise SystemExit("concat 产出的 silent.mp4 读不出时长：%s" % e) from None
    log("  [concat] %d 镜 -> silent.mp4（%.2fs）" % (len(cut_rows), dur))
    return str(out)


def assemble(footage, work, out_path, *, ass_path=None, crf=19, preset="medium"):
    """拼视频 + 混音 -> 成片（两遍 loudnorm 到 -16 LUFS / 真峰 ≤ -1.5 dBTP）。

    这一步自己再编一遍视频（而不是 copy）：因为要烧字幕。
    """
    work = Path(work).resolve()
    # 统一成绝对路径：后面会把 cwd 切到 ass 所在目录（Windows 盘符冒号的替代方案），
    # 相对路径一旦遇上 cwd 就找不到文件（实测 exit=4294967294 / No such file）。
    silent = (work / "silent.mp4").resolve()
    mix = (work / "mix.wav").resolve()
    if not silent.exists():
        raise SystemExit("缺 %s（先跑 cut/concat）" % silent)
    if not mix.exists():
        raise SystemExit("缺 %s（先跑 mix）" % mix)
    # 用 checked 版：media_dur 读不到返回 0.0，而 0.0 为假值会让下面这条等长校验整条跳过。
    vd = filmkit.media_dur_checked(str(silent), "无声视频")
    ad = filmkit.media_dur_checked(str(mix), "混音音轨")
    if abs(vd - ad) > 0.05:
        raise SystemExit("音视频时长不一致：video %.3fs vs audio %.3fs（差 %.3fs）"
                         % (vd, ad, abs(vd - ad)))
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 输出不许覆盖源：素材线同样是"同目录同名前缀"的高危区（silent.mp4 / mix.wav / film.mp4）。
    filmkit.guard_output(str(out_path), str(silent), str(mix))
    # 整段合成共享一个总时限：两遍 loudnorm + 时长探测 + 编码，每步单看都远小于单步上限。
    with filmkit.Deadline(filmkit._RUN_TIMEOUT_S, "素材线成片合成（loudnorm + 探测 + 编码）"):
        return _assemble_encode(footage, silent, mix, out_path, ass_path, vd,
                                crf=crf, preset=preset)


def _assemble_encode(footage, silent, mix, out_path, ass_path, vd, *, crf, preset):
    """assemble 的编码主体（由 assemble 在 Deadline 内调用）。"""
    af = filmkit.loudnorm_two_pass(str(mix), target_i=-16.0, target_tp=-2.2) or ""
    cmd = [filmkit.FFMPEG, "-v", "error", "-y", "-i", str(silent), "-i", str(mix)]
    if ass_path:
        ass_path = Path(ass_path).resolve()
        cmd += ["-vf", ass_filter(ass_path)]
    video = footage.get("video") or {}
    cmd += ["-c:v", "libx264", "-crf", str(footage.get("crf", crf)),
            "-preset", str(footage.get("preset", preset)),
            "-pix_fmt", "yuv420p", "-r", str(video.get("fps") or 30),
            "-c:a", "aac", "-b:a", str(footage.get("audio_bitrate", "192k")),
            "-ar", str(SR), "-ac", "2"]
    if af:
        cmd += ["-af", af]
    # 显式 -t 而不是 -shortest：-shortest 会按较短一路截断（素材线实测吃掉过 16 秒片尾），
    # 这里音视频已校验等长，直接用视频时长封口。
    if vd:
        cmd += ["-t", "%.3f" % vd]
    cmd.append(str(out_path))
    p = _run(cmd, cwd=str(Path(ass_path).parent) if ass_path else None)
    # _run 只是 subprocess.run，**不检查 returncode**：ffmpeg 失败时它照样返回，
    # 于是"输出没生成"会被当成成功（实测 out/ 是空的但日志写 [assemble] ->）。
    # 素材线每个 stage 都必须自己判退出码，否则门禁会对着一个不存在的文件跑。
    if p.returncode != 0:
        raise SystemExit("assemble 编码失败（exit=%d）：\n%s"
                         % (p.returncode, (p.stderr or b"").decode("utf-8", "replace")[-1500:]))
    if not out_path.exists() or out_path.stat().st_size < 1024:
        raise SystemExit("assemble 命令返回成功但没产出文件：%s" % out_path)
    log("  [assemble] -> %s（%.1f MB）" % (out_path, out_path.stat().st_size / 1048576.0))
    return str(out_path)
