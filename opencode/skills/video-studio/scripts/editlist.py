#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""editlist.py — 剪辑交接清单：把成片拆成「哪个镜头、从第几秒到第几秒、配哪句旁白」。

为什么需要它：本技能出的是**最终成片**，但真实工作流里常要交给人在剪映/PR 里再改一轮
（换镜、加花字、调色）。直接给一个 mp4，剪辑师得自己听一遍重新对齐；给一句话说明，
他照样得对一遍。

所以这里导出的是**剪辑师直接能用的清单**：
  work/editlist.json   机器可读（每个镜头的 in/out 点、旁白、字幕、音效提示）
  work/EDITLIST.md     人可读（一张表，照着一刀刀剪）

它只读 work/timeline.json + cues.json + audio 源，不重渲、不改任何东西。

口径：**时间轴真源只有一个**——都是 timeline.json 里的绝对秒。剪辑师按这张表剪出来的
顺序与成片逐帧一致；如果对不上，是表错了而不是成片错了（所以这张表也进交付证据）。

除默认的 json+md 之外，另有两个**纯新增**出口（默认行为一字不变，都不重渲、不引三方依赖）：

  --format otio     work/editlist.otio    OpenTimelineIO JSON：Timeline→Stack→Track，
                                          镜头=Clip（name + source_range）、空档=Gap，
                                          时间=RationalTime{value,rate}。纯 dict 构造，
                                          **不 import opentimelineio**（技能要"整目录拷走就能跑"）。
  --format cmx3600  work/editlist.edl     标准 CMX3600 EDL：TITLE / FCM / EVENT NNN +
                                          HH:MM:SS:FF 时间码；每镜一条 EVENT，注释行带
                                          旁白、字幕与音效提示；空档补 BL 事件保总长。

两者都只从现有 editlist.json（缺了才从 timeline.json+cues.json 现建）还原信息，导出的
时间与成片逐帧一致——所以它们也属于交付证据，别当"顺手生成的中间文件"随手删掉。

CLI::

    python editlist.py --work work                    # 默认：editlist.json + EDITLIST.md
    python editlist.py --work work --format otio      # 追加 work/editlist.otio
    python editlist.py --work work --format cmx3600   # 追加 work/editlist.edl
    python editlist.py --selftest
"""
from __future__ import annotations

import json
import os
import sys


def _load(work, name):
    p = os.path.join(work, name)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:                                  # noqa: BLE001
        return None


def build(timeline, cues=None, out_mp4=""):
    """timeline(+cues) -> 剪辑清单 dict（纯函数）。

    不接 script：清单里的信息（旁白/字幕/音效）全部来自 timeline 与 cues.json，
    剧本只贡献标题（那是 write() 的事）。留一个用不到的参数会让调用方以为它能影响结果。
    """
    tl = timeline or {}
    scenes = tl.get("scenes") or []
    fps = int(tl.get("fps") or 30)
    cue_rows = ((cues or {}).get("cues") or []) if cues else []
    items = []
    for i, s in enumerate(scenes):
        st = float(s.get("start") or 0.0)
        en = float(s.get("end") or 0.0)
        # 每个镜头内属于它的 cue（按时间落入区间；边界归前一段）
        # "归前一段"必须两个边界都体现，否则边界上的 cue 会被**两段各算一次**或整条丢失：
        #   * 左边界：除第一段外，正好落在本段 start 的 cue 属于上一段的末尾 -> 左开；
        #   * 右边界：正好落在本段 end 的 cue 属于本段（也就是下一步的 start）-> 右闭。
        # 旧实现是 [st, en - 1e-6)：边界 cue 全被推给下一段，末段末尾的 cue 直接丢失。
        lo = st + 1e-6 if i > 0 else st - 1e-6
        inside = [c for c in cue_rows
                  if lo <= float(c.get("t") or 0.0) <= en + 1e-6]
        items.append(dict(
            n=i + 1,
            id=str(s.get("id") or ("s%02d" % (i + 1))),
            kind=str(s.get("kind") or "body"),
            scene_type=str(s.get("type") or ""),
            in_s=round(st, 3),
            out_s=round(en, 3),
            dur=round(en - st, 3),
            in_frame=int(round(st * fps)),
            out_frame=int(round(en * fps)),
            narration=str(s.get("text") or ""),
            subtitle=str(s.get("sub") or ""),
            audio=str(s.get("path") or ""),
            cues=[dict(t=round(float(c.get("t") or 0.0), 3),
                       local=round(float(c.get("t") or 0.0) - st, 3),
                       type=str(c.get("type") or ""),
                       at=str(c.get("at") or "")) for c in inside],
        ))
    return dict(version=1, fps=fps, total=round(float(tl.get("total") or 0.0), 3),
                frames=int(tl.get("frames") or 0), source_mp4=str(out_mp4 or ""),
                shots=items)


def markdown(editlist, title=""):
    """人可读清单：剪辑师照这一张表剪。"""
    el = editlist or {}
    shots = el.get("shots") or []
    out = []
    out.append("# 剪辑交接清单" + (("：" + str(title)) if title else ""))
    out.append("")
    out.append("> 时间都是**成片绝对秒**（与交付 mp4 逐帧一致）。in 含、out 不含：")
    out.append("> 第 n 段的长度 = out - in。旁白列是该段配音原文，音效列是提示点（相对段首）。")
    out.append("")
    out.append("| # | id | 类型 | in | out | 时长 | 帧 | 旁白 | 音效 |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for s in shots:
        cues = "、".join("%s%.2fs %s" % ("+" if c["local"] >= 0 else "", c["local"], c["type"])
                         for c in s.get("cues") or []) or "—"
        nar = (s.get("narration") or "").replace("|", "｜")
        if len(nar) > 40:
            nar = nar[:40] + "…"
        out.append("| %d | %s | %s | %.2f | %.2f | %.2f | %d–%d | %s | %s |" % (
            s["n"], s["id"], s.get("scene_type") or s.get("kind") or "",
            s["in_s"], s["out_s"], s["dur"], s["in_frame"], s["out_frame"],
            nar or "—", cues))
    out.append("")
    out.append("## 交接注意")
    out.append("")
    out.append("- 总时长 %.2fs / %d 帧 @%dfps" % (float(el.get("total") or 0),
                                                 int(el.get("frames") or 0),
                                                 int(el.get("fps") or 30)))
    out.append("- **不要**在剪映里重排顺序：这张表的顺序就是成片顺序，重排会让字幕与旁白错位。")
    out.append("- 亮度/响度已按交付标准调过（-16 LUFS / 真峰 ≤ -1 dBTP）；在剪辑软件里别再加「音量标准化」。")
    out.append("- 改完任一段长度，字幕与音效都要按本表重新对，不能只拖画面。")
    out.append("")
    return "\n".join(out)


def write(work, out_mp4="", title=""):
    """从 work/ 读时间轴与提示点，写 editlist.json + EDITLIST.md -> (json_path, md_path)。"""
    tl = _load(work, "timeline.json")
    if not tl:
        raise SystemExit("没有 work/timeline.json，先跑 --stage layout")
    cues = _load(work, "cues.json")
    # 标题由调用方给（film.json 在工程目录，不在 work/ 里——早先版本到这里找，永远找不到）。
    el = build(tl, cues, out_mp4=out_mp4)
    os.makedirs(work, exist_ok=True)
    jp = os.path.join(work, "editlist.json")
    mp = os.path.join(work, "EDITLIST.md")
    with open(jp, "w", encoding="utf-8") as fh:
        json.dump(el, fh, ensure_ascii=False, indent=1)
    with open(mp, "w", encoding="utf-8") as fh:
        fh.write(markdown(el, title))
    return jp, mp


# ---------------------------------------------------------------- CMX3600 时间码
def _cmx_fps(fps):
    """CMX3600 的帧率：时间码是"整帧计数"，所以必须是正整数。

    为什么不用 29.97 自动换算 drop-frame：DF 时间码每 10 分钟丢 2 帧，写错一帧就是音画
    错位；本技能的 timeline.fps 只有 24/25/30/50/60（整数），真拿到 29.97 说明上游把非整数
    帧率塞了进来——要修的是那个根因，不能在这里悄悄取整（取整后每 10 分钟差 2 帧，
    剪辑师按表剪会越剪越偏）。
    """
    try:
        val = float(fps if fps is not None else 30)
    except (TypeError, ValueError):
        raise ValueError("帧率必须是数字，收到 %r" % (fps,)) from None
    if not val.is_integer() or val <= 0:
        raise ValueError(
            "CMX3600 需要正整数帧率，收到 %r：非整数帧率（29.97/23.976）要先定 drop-frame"
            " 策略再导，这里不能悄悄取整（每 10 分钟差 2 帧，音画会越剪越偏）。"
            "本技能的 timeline.fps 只出整数（24/25/30/50/60），先把上游改成整数帧率。"
            % (fps,))
    return int(val)


def frames_to_tc(frames, fps):
    """帧号 -> HH:MM:SS:FF（CMX3600 非 drop-frame 时间码）。"""
    rate = _cmx_fps(fps)
    try:
        n = int(frames)
        if float(frames) != float(n):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("帧号必须是整数，收到 %r" % (frames,)) from None
    if n < 0:
        raise ValueError("帧号不能为负：%d（时间码从 00:00:00:00 起）" % n)
    return "%02d:%02d:%02d:%02d" % (n // (rate * 3600), (n // (rate * 60)) % 60,
                                    (n // rate) % 60, n % rate)


def tc_to_frames(tc, fps):
    """HH:MM:SS:FF -> 帧号（frames_to_tc 的逆；非法时间码抛 ValueError）。"""
    rate = _cmx_fps(fps)
    parts = str(tc).strip().split(":")
    if len(parts) != 4:
        raise ValueError("时间码格式应为 HH:MM:SS:FF，收到 %r" % (tc,))
    try:
        hh, mm, ss, ff = (int(x) for x in parts)
    except ValueError:
        raise ValueError("时间码里必须都是整数：%r" % (tc,)) from None
    if hh < 0 or not (0 <= mm < 60 and 0 <= ss < 60 and 0 <= ff < rate):
        raise ValueError("时间码越界：%r（帧率 %d 下 MM/SS 是 00~59、FF 是 00~%02d）"
                         % (tc, rate, rate - 1))
    return hh * rate * 3600 + mm * rate * 60 + ss * rate + ff


# ---------------------------------------------------------------- 读清单（两个新出口共用）
def _read_editlist(work):
    """读 work/editlist.json；没有才从 timeline+cues 现建一份（不落盘）。

    与 _load() 的关键差别：editlist.json **存在但坏了**时这里直接报错，不退回"从 timeline
    重算一份"——那会让一份手改过的清单被静默换掉，导出的 OTIO/EDL 与剪辑师手里那张表对
    不上，而错误发现得越晚越贵。
    """
    p = os.path.join(work, "editlist.json")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as fh:
                el = json.load(fh)
        except Exception as exc:                              # noqa: BLE001
            raise ValueError(
                "work/editlist.json 解析失败（%s）：先修好或删掉它重跑 --stage editlist；"
                "不能在这里退回「从 timeline 重算」，否则导出的表会和剪辑师手里那份对不上"
                % exc) from None
        if not isinstance(el, dict) or not isinstance(el.get("shots"), list):
            raise ValueError("work/editlist.json 结构不对（缺 shots 数组）：重跑 --stage editlist")
        return el
    tl = _load(work, "timeline.json")
    if not tl:
        raise SystemExit("没有 work/editlist.json，也没有 work/timeline.json：先跑 --stage editlist")
    return build(tl, _load(work, "cues.json"))


def _editlist_for_export(work, out_mp4=""):
    """导出用的清单：优先 editlist.json；给了 out_mp4 就覆盖 source_mp4（不动磁盘）。"""
    el = _read_editlist(work)
    if out_mp4:
        el = dict(el, source_mp4=str(out_mp4))
    return el


def _ordered_shots(editlist, where):
    """取镜头数组并保证非空（空清单没有可导出的内容，报错比写个空文件诚实）。"""
    shots = list((editlist or {}).get("shots") or [])
    if not shots:
        raise ValueError("%s：清单里没有镜头（shots 为空），没有可导出的内容" % where)
    return shots


def _shot_frames(shot, fps, idx):
    """一镜的 (in_frame, out_frame)：优先用清单里的帧号，缺了才由 in_s/out_s 现算。

    为什么优先帧号：editlist.json 里的 in/out 是 round(…, 3) 的秒值，再乘 fps 会差 1 帧
    （1.9995 这类值必然抖动）。帧号是 build() 时按同一 fps 算好的，用它才是"与成片逐帧
    一致"的那份数。
    """
    def _pick(key, sec_key):
        if shot.get(key) is not None:
            try:
                return int(shot[key])
            except (TypeError, ValueError):
                raise ValueError("第 %d 镜的 %s 不是整数：%r"
                                 % (idx, key, shot[key])) from None
        try:
            return int(round(float(shot.get(sec_key) or 0.0) * float(fps)))
        except (TypeError, ValueError):
            raise ValueError("第 %d 镜缺 %s/%s，无法换算帧号" % (idx, key, sec_key)) from None
    return _pick("in_frame", "in_s"), _pick("out_frame", "out_s")


# ---------------------------------------------------------------- OTIO（纯 dict 构造）
# 为什么手搓 JSON 而不是 import opentimelineio：本技能是"整目录拷走就能跑"的离线产物，
# 多一个三方依赖就多一个用户机器上没有的库。OTIO 的交换格式是**公开稳定**的，我们只用到
# Timeline/Stack/Track/Clip/Gap/TimeRange/RationalTime 这几个 schema，字段就那几个；
# 手拼比引依赖更可控——代价是写错不会被库校验，所以 --selftest 逐层断言结构。
def _rt(frames, fps):
    """OTIO RationalTime：value=帧号，rate=帧率（OTIO 的时间单位就是"帧 @ rate"）。"""
    return {"OTIO_SCHEMA": "RationalTime.1", "value": float(frames), "rate": float(fps)}


def _time_range(start_frames, dur_frames, fps):
    """OTIO TimeRange：start_time + duration 两个 RationalTime。"""
    return {"OTIO_SCHEMA": "TimeRange.1",
            "start_time": _rt(start_frames, fps),
            "duration": _rt(dur_frames, fps)}


def _otio_fps(editlist):
    """OTIO 的 rate 可以是小数（RationalTime 本来就支持），但必须 > 0。"""
    raw = (editlist or {}).get("fps")
    try:
        val = float(raw if raw is not None else 30)
    except (TypeError, ValueError):
        raise ValueError("editlist.fps 必须是数字，收到 %r" % (raw,)) from None
    if val <= 0:
        raise ValueError("editlist.fps 必须 > 0，收到 %r" % (raw,))
    return val


def _otio_clip(shot, in_frame, out_frame, fps):
    """一镜 -> OTIO Clip。name 用清单里的镜头 id；旁白/字幕/音效全塞 metadata.filmkit。

    用 metadata 而不是额外轨道：这些是**交接信息**，不是画面内容；塞进 metadata 后
    OTIO 读进时间线也不会凭空多出一条看不懂的轨。Clip.1 而不是 Clip.2：老读入端也认，
    新版 OTIO 读的时候会自动 upgrade。
    """
    meta = dict(
        shot=shot.get("n"), id=str(shot.get("id") or ""),
        kind=str(shot.get("kind") or ""), scene_type=str(shot.get("scene_type") or ""),
        in_s=shot.get("in_s"), out_s=shot.get("out_s"), dur=shot.get("dur"),
        narration=str(shot.get("narration") or ""),
        subtitle=str(shot.get("subtitle") or ""),
        audio=str(shot.get("audio") or ""),
        cues=[dict(t=c.get("t"), local=c.get("local"), type=str(c.get("type") or ""),
                   at=str(c.get("at") or "")) for c in (shot.get("cues") or [])],
    )
    return {"OTIO_SCHEMA": "Clip.1",
            "name": str(shot.get("id") or ("shot_%03d" % int(shot.get("n") or 0))),
            "metadata": {"filmkit": meta},
            "source_range": _time_range(in_frame, out_frame - in_frame, fps),
            "media_reference": None}


def to_otio(editlist, title=""):
    """editlist dict -> OTIO JSON dict（纯函数；不 import opentimelineio）。

    结构：Timeline(global_start_time=RationalTime(0, fps))
          -> Stack("tracks") -> Track("V1", kind=Video)
          -> Clip(每镜一条) + Gap(空档)。

    空档有两种来源，都用 Gap 表示：镜头之间 timeline 没排满的空隙、以及片尾到
    editlist.frames 的余量——不补 Gap 的话 Track 会短一截，剪辑师看到的时长和交付成片对
    不上。单轨表达不了镜头重叠（两只 Clip 抢同一段 record 时间），所以检测到重叠直接
    报错，而不是任选顺序导出一份"看起来像"的时间线。
    """
    fps = _otio_fps(editlist)
    shots = _ordered_shots(editlist, "OTIO")
    try:
        total = int(editlist.get("frames") or 0)
    except (TypeError, ValueError):
        raise ValueError("editlist.frames 必须是整数，收到 %r"
                         % (editlist.get("frames"),)) from None
    children = []
    cursor = 0
    for i, shot in enumerate(shots):
        n = i + 1
        st, en = _shot_frames(shot, fps, n)
        name = str(shot.get("id") or ("s%02d" % n))
        if en < st:
            raise ValueError("第 %d 镜（%s）out_frame=%d 小于 in_frame=%d：负长度镜头在 OTIO "
                             "里无法表示，先修 timeline" % (n, name, en, st))
        if en == st:
            raise ValueError("第 %d 镜（%s）时长为 0 帧：OTIO 的 Clip 不接受零长度，"
                             "先修 timeline（或把它从清单里去掉）" % (n, name))
        if st < cursor:
            raise ValueError(
                "第 %d 镜（%s）in_frame=%d 与上一镜 out_frame=%d 重叠：OTIO 单轨表达不了"
                "两镜抢同一段 record 时间，先修 timeline 的 start/end" % (n, name, st, cursor))
        if st > cursor:
            children.append({"OTIO_SCHEMA": "Gap.1",
                             "name": "gap_%02d" % (len(children) + 1),
                             "metadata": {"filmkit": {"frames": st - cursor,
                                                      "start_frame": cursor}},
                             "source_range": _time_range(cursor, st - cursor, fps)})
        children.append(_otio_clip(shot, st, en, fps))
        cursor = en
    if total > cursor:
        children.append({"OTIO_SCHEMA": "Gap.1",
                         "name": "tail_gap",
                         "metadata": {"filmkit": {"frames": total - cursor,
                                                  "start_frame": cursor}},
                         "source_range": _time_range(cursor, total - cursor, fps)})
    track = {"OTIO_SCHEMA": "Track.1", "name": "V1", "kind": "Video",
             "metadata": {"filmkit": {"fps": fps,
                                      "source_mp4": str(editlist.get("source_mp4") or "")}},
             "source_range": None, "children": children}
    stack = {"OTIO_SCHEMA": "Stack.1", "name": "tracks", "metadata": {},
             "source_range": None, "children": [track]}
    return {"OTIO_SCHEMA": "Timeline.1",
            "name": str(title or "film"),
            "metadata": {"filmkit": {"generator": "editlist.py", "fps": fps,
                                     "total_s": editlist.get("total"), "frames": total,
                                     "source_mp4": str(editlist.get("source_mp4") or "")}},
            "global_start_time": _rt(0, fps),
            "tracks": stack}


def write_otio(work, out="", title="", out_mp4=""):
    """work -> OTIO JSON 文件（缺省 work/editlist.otio），返回写出路径。"""
    data = to_otio(_editlist_for_export(work, out_mp4), title=title)
    p = out or os.path.join(work, "editlist.otio")
    d = os.path.dirname(os.path.abspath(p))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    return p


# ---------------------------------------------------------------- CMX3600 EDL
def _edl_text(text, limit=200):
    """注释行内容压成一行：CMX 的 * 注释到行尾为止，换行会把后半句变成非法行。"""
    s = " ".join(str(text or "").split())
    return s[:limit]


def to_cmx3600(editlist, title=""):
    """editlist dict -> 标准 CMX3600 EDL 文本（LF 分行；落盘时转 CRLF）。

    格式（照 CMX3600 通行的列宽）::

        TITLE:   <片名>
        FCM: NON-DROP FRAME
        001  AX       V     C        00:00:00:00 00:00:02:00 01:00:00:00 01:00:02:00
        * FROM CLIP NAME: s01
        * NARRATION: ...
        * CUE +1.20s impact (beat:2)

    * 记录时间码从 01:00:00:00 起（广播交接惯例，给 NLE 留前导余量）；源时间码从
      00:00:00:00 起，对应成片自身的时间轴。
    * 空档用 BL（black）事件补齐，保证事件记录时间码首尾相接、总长等于成片；不补的话
      剪辑软件会把后面的段整体前移，音画就错位了。
    * 时间码一律由 frames_to_tc() 换算，不在这里另算一套。
    """
    fps = _cmx_fps(editlist.get("fps"))
    shots = _ordered_shots(editlist, "CMX3600")
    try:
        total = int(editlist.get("frames") or 0)
    except (TypeError, ValueError):
        raise ValueError("editlist.frames 必须是整数，收到 %r"
                         % (editlist.get("frames"),)) from None
    base = 3600 * fps                       # 记录时间码起点 01:00:00:00
    reel = "AX"                             # AX=辅助/未知源；真实文件路径写在头注释里
    head = ["TITLE:   " + (_edl_text(title, 72) or "FILM"),
            "FCM: NON-DROP FRAME",
            "* FILMKIT EDITLIST -> CMX3600（每镜一条 EVENT；空档补 BL 事件）"]
    src = _edl_text(editlist.get("source_mp4") or "", 160)
    head.append("* SOURCE FILE: " + (src or "（editlist 没记 source_mp4）"))
    head.append("* SHOTS: %d / FRAMES: %d / FPS: %d" % (len(shots), total, fps))
    head.append("")
    body = []

    def _event(rec_in, rec_out, src_in, src_out, comments, reel_name=reel):
        n = len([ln for ln in body if ln[0] != "*"]) + 1
        body.append("%03d  %-8s %-5s %-8s %s %s %s %s" % (
            n, reel_name, "V", "C", frames_to_tc(src_in, fps), frames_to_tc(src_out, fps),
            frames_to_tc(base + rec_in, fps), frames_to_tc(base + rec_out, fps)))
        for c in comments:
            body.append("* " + _edl_text(c))

    cursor = 0
    for i, shot in enumerate(shots):
        n = i + 1
        st, en = _shot_frames(shot, fps, n)
        name = str(shot.get("id") or ("s%02d" % n))
        if en <= st:
            raise ValueError("第 %d 镜（%s）帧长 %d <= 0：CMX3600 的 EVENT 不接受零/负长度"
                             % (n, name, en - st))
        if st < cursor:
            raise ValueError("第 %d 镜（%s）in=%d 与上一镜 out=%d 重叠：EDL 是顺序组装，"
                             "表达不了重叠，先修 timeline" % (n, name, st, cursor))
        if st > cursor:
            # 空档必须是 BL（black）事件、源时间码全 0：文档与 docstring 一直这么承诺，
            # 但以前所有事件共用 reel="AX"，于是空档被写成"AX 辅助源的一段真实素材"——
            # 导入 Resolve/Premiere 会去找不存在的 AX 素材（显示离线/要重链），而不是黑场。
            _event(cursor, st, 0, 0, ["BLACK GAP（timeline 里的空档，不是镜头）"], reel_name="BL")
        comments = ["FROM CLIP NAME: " + name]
        nar = _edl_text(shot.get("narration") or "", 160)
        if nar:
            comments.append("NARRATION: " + nar)
        sub = _edl_text(shot.get("subtitle") or "", 120)
        if sub:
            comments.append("SUBTITLE: " + sub)
        aud = _edl_text(shot.get("audio") or "", 120)
        if aud:
            comments.append("AUDIO: " + aud)
        for c in (shot.get("cues") or []):
            try:
                local = float(c.get("local") or 0.0)
            except (TypeError, ValueError):
                local = 0.0
            comments.append("CUE %s%.2fs %s%s" % (
                "+" if local >= 0 else "", local, c.get("type") or "",
                (" (" + str(c.get("at")) + ")") if c.get("at") else ""))
        _event(st, en, st, en, comments)
        cursor = en
    if total > cursor:
        _event(cursor, total, 0, 0, ["BLACK GAP（片尾余量，保持总长）"], reel_name="BL")
    elif total and total < cursor:
        raise ValueError("editlist.frames=%d 小于最后一镜 out_frame=%d：清单自身不一致"
                         % (total, cursor))
    return "\n".join(head + body) + "\n"


def write_cmx3600(work, out="", title="", out_mp4=""):
    """work -> CMX3600 EDL 文件（缺省 work/editlist.edl），返回写出路径。

    行尾必须 CRLF：CMX3600 是 DOS 时代的格式，有些 NLE 对裸 LF 的解析不严格但仍有踩坑
    记录，按规范给 CRLF 最稳。写的时候 newline="" 关掉 Python 的换行转换，避免在
    Windows 上把 CRLF 变成 CRCRLF。
    """
    text = to_cmx3600(_editlist_for_export(work, out_mp4), title=title)
    p = out or os.path.join(work, "editlist.edl")
    d = os.path.dirname(os.path.abspath(p))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as fh:
        fh.write(text.replace("\r\n", "\n").replace("\n", "\r\n"))
    return p


# ---------------------------------------------------------------- 自检
def _selftest():
    """editlist 自检：时间码换算、OTIO/EDL 结构完整性、默认 json+md 行为没变。

    纯标准库、不联网、不读仓库里的 work/（全在临时目录里造数据）。
    """
    import re
    import tempfile

    checks = []

    def ck(name, cond, detail=""):
        checks.append((str(name), bool(cond), str(detail)))

    def shot(n, sid, st, en, nar="", sub="", cues=None, audio=""):
        return dict(n=n, id=sid, kind="body", scene_type="statement",
                    in_s=round(st / 30.0, 3), out_s=round(en / 30.0, 3),
                    dur=round((en - st) / 30.0, 3), in_frame=st, out_frame=en,
                    narration=nar, subtitle=sub, audio=audio, cues=list(cues or []))

    def raises(fn, *a, **kw):
        try:
            fn(*a, **kw)
        except ValueError:
            return True
        return False

    # ===== 1) 时间码换算 =====
    ck("frames_to_tc(0,30) = 00:00:00:00", frames_to_tc(0, 30) == "00:00:00:00")
    ck("frames_to_tc(29,30) = 00:00:00:29", frames_to_tc(29, 30) == "00:00:00:29")
    ck("frames_to_tc(30,30) = 00:00:01:00", frames_to_tc(30, 30) == "00:00:01:00")
    ck("frames_to_tc 24fps 时分秒进位", frames_to_tc(24 * 3661, 24) == "01:01:01:00",
       frames_to_tc(24 * 3661, 24))
    ck("tc_to_frames 逆换算", tc_to_frames("01:00:02:15", 30) == 3600 * 30 + 2 * 30 + 15)
    ck("时间码往返（30fps 抽样）",
       all(tc_to_frames(frames_to_tc(n, 30), 30) == n for n in range(0, 200000, 997)))
    ck("时间码往返（24fps 抽样）",
       all(tc_to_frames(frames_to_tc(n, 24), 24) == n for n in range(0, 200000, 991)))
    for bad in ("00:00:00:30", "00:60:00:00", "00:00:60:00", "1:2:3", "aa:bb:cc:dd"):
        ck("非法时间码被拒绝：%s" % bad, raises(tc_to_frames, bad, 30))
    ck("负帧号被拒绝", raises(frames_to_tc, -1, 30))
    ck("29.97 帧率被拒绝并说明 drop-frame",
       raises(frames_to_tc, 0, 29.97)
       and "drop-frame" in str(_exc_text(frames_to_tc, 0, 29.97)))
    ck("整数帧率写成 float 也接受", frames_to_tc(30, 30.0) == "00:00:01:00")

    # ===== 2) OTIO 结构完整性 =====
    el = dict(version=1, fps=30, total=6.0, frames=180, source_mp4="out/film.mp4", shots=[
        shot(1, "s01", 0, 60, "旁白甲", "字幕甲",
             [{"t": 1.0, "local": 1.0, "type": "impact", "at": "beat:2"}], "work/tts/l01.mp3"),
        shot(2, "s02", 90, 150, "旁白乙", "", [{"t": 3.2, "local": 0.2, "type": "whoosh", "at": ""}]),
    ])
    data = to_otio(el, "片名")
    ck("OTIO 顶层是 Timeline.1 且带 name",
       data.get("OTIO_SCHEMA") == "Timeline.1" and data.get("name") == "片名", str(data.get("name")))
    ck("Timeline.global_start_time = RationalTime{0, 30}",
       data.get("global_start_time") == {"OTIO_SCHEMA": "RationalTime.1",
                                         "value": 0.0, "rate": 30.0},
       repr(data.get("global_start_time")))
    stack = data.get("tracks") or {}
    ck("tracks 是 Stack.1", stack.get("OTIO_SCHEMA") == "Stack.1", repr(stack.get("OTIO_SCHEMA")))
    track = (stack.get("children") or [{}])[0]
    ck("Track 是 Track.1 且 kind=Video",
       track.get("OTIO_SCHEMA") == "Track.1" and track.get("kind") == "Video", repr(track.get("kind")))
    kids = track.get("children") or []
    kinds = [k.get("OTIO_SCHEMA") for k in kids]
    ck("children 顺序 = Clip/Gap/Clip/Gap（空档与片尾余量都是 Gap）",
       kinds == ["Clip.1", "Gap.1", "Clip.1", "Gap.1"], repr(kinds))
    c0, gap1, c1, tail = (kids + [{}] * 4)[:4]
    sr0 = c0.get("source_range") or {}
    ck("Clip name=镜头 id，source_range=RationalTime(0)/RationalTime(60)",
       c0.get("name") == "s01"
       and (sr0.get("start_time") or {}).get("value") == 0.0
       and (sr0.get("start_time") or {}).get("rate") == 30.0
       and (sr0.get("duration") or {}).get("value") == 60.0, repr(sr0))
    ck("镜头间空档是 Gap 且长度 = 90-60 = 30 帧",
       (gap1.get("source_range") or {}).get("duration", {}).get("value") == 30.0, repr(gap1))
    ck("第二镜 source start = 90 帧",
       (c1.get("source_range") or {}).get("start_time", {}).get("value") == 90.0,
       repr(c1.get("source_range")))
    ck("片尾余量补 Gap（180-150=30 帧）",
       tail.get("name") == "tail_gap"
       and (tail.get("source_range") or {}).get("duration", {}).get("value") == 30.0)
    total_frames = sum(float((k.get("source_range") or {}).get("duration", {}).get("value", 0.0))
                       for k in kids)
    ck("Track 总时长 = editlist.frames（180 帧）", total_frames == 180.0, str(total_frames))
    meta0 = ((c0.get("metadata") or {}).get("filmkit") or {})
    ck("Clip metadata 完整保留旁白/字幕/音效提示",
       meta0.get("narration") == "旁白甲" and meta0.get("subtitle") == "字幕甲"
       and meta0.get("audio") == "work/tts/l01.mp3"
       and len(meta0.get("cues") or []) == 1
       and meta0["cues"][0]["type"] == "impact", repr(meta0.get("cues")))
    ck("OTIO 可 JSON 序列化", bool(json.dumps(data, ensure_ascii=False)))
    ck("不 import opentimelineio（纯 dict 构造，不引三方依赖）",
       not re.search(r"(?m)^\s*(import|from)\s+opentimelineio",
                     open(__file__, encoding="utf-8").read()))
    el_before = json.loads(json.dumps(el))
    to_otio(el, "x")
    ck("to_otio 不修改入参", el_before == el)
    ck("空清单 / 重叠 / 零长度镜头都被拒绝",
       raises(to_otio, dict(el, shots=[]))
       and raises(to_otio, dict(el, shots=[shot(1, "a", 0, 60), shot(2, "b", 30, 90)]))
       and raises(to_otio, dict(el, shots=[shot(1, "a", 0, 0)])))

    # ===== 3) CMX3600 结构完整性 =====
    text = to_cmx3600(el, "片名")
    lines = text.split("\n")
    ck("EDL 首行是 TITLE:", lines[0].startswith("TITLE:") and "片名" in lines[0], lines[0])
    ck("EDL 有 FCM: NON-DROP FRAME", "FCM: NON-DROP FRAME" in lines)
    events = [ln for ln in lines if ln[:3].isdigit() and ln[3:5] == "  "]
    ck("2 镜 + 1 空档 + 1 片尾 BL = 4 条 EVENT", len(events) == 4, "\n".join(events))
    rec = [ln.split() for ln in events]
    ck("EVENT 列 = 序号/REEL/TRACK/TRANS/源入出/记录入出",
       len(rec[0]) == 8 and rec[0][1] == "AX" and rec[0][2] == "V" and rec[0][3] == "C",
       repr(rec[0]))
    ck("记录时间码从 01:00:00:00 起、首镜 2s",
       rec[0][6] == "01:00:00:00" and rec[0][7] == "01:00:02:00", repr(rec[0][6:8]))
    ck("源时间码从 00:00:00:00 起、首镜 2s",
       rec[0][4] == "00:00:00:00" and rec[0][5] == "00:00:02:00", repr(rec[0][4:6]))
    ck("记录时间码首尾相接（不能断/叠）",
       all(rec[i][6] == rec[i - 1][7] for i in range(1, len(rec))),
       repr([[r[6], r[7]] for r in rec]))
    ck("EDL 里每个时间码都能被 tc_to_frames 解析",
       all(tc_to_frames(tc, 30) >= 0 for r in rec for tc in r[4:]))
    joined = "\n".join(lines)
    ck("注释行带旁白", "* NARRATION: 旁白甲" in joined and "* NARRATION: 旁白乙" in joined)
    ck("注释行带字幕", "* SUBTITLE: 字幕甲" in joined)
    ck("注释行带音效提示（相对段首）", "* CUE +1.00s impact (beat:2)" in joined, joined[-300:])
    ck("每镜有 FROM CLIP NAME", "* FROM CLIP NAME: s01" in joined
       and "* FROM CLIP NAME: s02" in joined)
    tight = dict(el, frames=150, shots=[shot(1, "s01", 0, 75), shot(2, "s02", 75, 150)])
    ev2 = [ln for ln in to_cmx3600(tight, "").split("\n") if ln[:3].isdigit()]
    ck("连续镜头不补 BL（正好每镜一条 EVENT）", len(ev2) == 2, "\n".join(ev2))
    ck("CMX3600 拒绝非整数帧率（29.97）", raises(to_cmx3600, dict(el, fps=29.97), "x"))
    ck("CMX3600 拒绝零长度/重叠镜头",
       raises(to_cmx3600, dict(el, shots=[shot(1, "a", 0, 0)]), "x")
       and raises(to_cmx3600,
                  dict(el, shots=[shot(1, "a", 0, 60), shot(2, "b", 30, 90)]), "x"))

    # ===== 4) 默认行为（json+md）一字不变 =====
    with tempfile.TemporaryDirectory(prefix="editlist-selftest-") as tmp:
        with open(os.path.join(tmp, "timeline.json"), "w", encoding="utf-8") as fh:
            json.dump({"fps": 30, "total": 4.0, "frames": 120, "scenes": [
                {"id": "l01", "start": 0.0, "end": 2.0, "dur": 2.0, "text": "甲"},
                {"id": "l02", "start": 2.0, "end": 4.0, "dur": 2.0, "text": "乙"},
            ]}, fh, ensure_ascii=False)
        jp, mp = write(tmp, out_mp4="out/film.mp4", title="自检片")
        doc = json.load(open(jp, encoding="utf-8"))
        md = open(mp, encoding="utf-8").read()
        ck("默认 write() 仍写 editlist.json + EDITLIST.md",
           os.path.exists(jp) and os.path.exists(mp))
        ck("editlist.json 结构没变（version/fps/total/frames/source_mp4/shots）",
           set(doc) == {"version", "fps", "total", "frames", "source_mp4", "shots"}
           and len(doc["shots"]) == 2, repr(sorted(doc)))
        ck("EDITLIST.md 仍含表头与「in 含、out 不含」口径",
           "| # | id |" in md and "in 含、out 不含" in md)
        el3 = _read_editlist(tmp)
        ck("_read_editlist 优先读 editlist.json", (el3.get("shots") or [{}])[0].get("id") == "l01")
        op = write_otio(tmp, title="自检片")
        ep = write_cmx3600(tmp, title="自检片")
        otio_doc = json.load(open(op, encoding="utf-8"))
        edl_raw = open(ep, "rb").read()
        ck("write_otio 写出合法 OTIO（两镜都是 Clip，无空档 Gap）",
           otio_doc.get("OTIO_SCHEMA") == "Timeline.1"
           and [k.get("OTIO_SCHEMA")
                for k in otio_doc["tracks"]["children"][0]["children"]] == ["Clip.1", "Clip.1"])
        first = otio_doc["tracks"]["children"][0]["children"][0]
        ck("OTIO 从 editlist.json 还原出旁白",
           ((first.get("metadata") or {}).get("filmkit") or {}).get("narration") == "甲",
           repr(first.get("metadata")))
        ck("EDL 文件行尾是 CRLF（CMX3600 规范）",
           b"\r\n" in edl_raw and edl_raw.count(b"\n") == edl_raw.count(b"\r\n"),
           repr(edl_raw[:80]))
        ck("EDL 事件数与 editlist.json 镜头数一致",
           len([ln for ln in edl_raw.decode("utf-8").split("\r\n")
                if ln[:3].isdigit()]) == 2)
        bad_work = os.path.join(tmp, "bad")
        os.makedirs(bad_work, exist_ok=True)
        with open(os.path.join(bad_work, "editlist.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        ck("坏 editlist.json 直接报错（不静默退化成从 timeline 重算）",
           raises(_read_editlist, bad_work))
        ck("CLI 默认 --format json 仍走原 write()", main(["--work", tmp]) == 0)
        ck("CLI --format otio 写出 editlist.otio",
           main(["--work", tmp, "--format", "otio"]) == 0
           and os.path.exists(os.path.join(tmp, "editlist.otio")))
        ck("CLI --format cmx3600 写出 editlist.edl",
           main(["--work", tmp, "--format", "cmx3600"]) == 0
           and os.path.exists(os.path.join(tmp, "editlist.edl")))

    ok = 0
    for name, cond, detail in checks:
        print("%s  %-46s %s" % ("PASS" if cond else "FAIL", name, detail))
        ok += 1 if cond else 0
    print("-" * 72)
    print("editlist selftest: %d/%d PASS" % (ok, len(checks)))
    return 0 if ok == len(checks) else 1


def _exc_text(fn, *a, **kw):
    """跑一个本该抛 ValueError 的调用，返回异常文本（selftest 断言关键词用）。"""
    try:
        fn(*a, **kw)
    except ValueError as exc:
        return str(exc)
    return ""


def main(argv=None):
    """CLI：默认仍是 json+md（与 --stage editlist 同一实现），额外提供 OTIO / CMX3600 出口。"""
    import argparse

    from stdio_setup import setup_stdio
    setup_stdio()
    ap = argparse.ArgumentParser(
        prog="editlist.py",
        description="剪辑交接清单：默认写 editlist.json + EDITLIST.md；另可导出 OTIO / CMX3600 EDL")
    ap.add_argument("--work", default="work", help="work 目录（缺省 work）")
    ap.add_argument("--format", dest="fmt", choices=("json", "otio", "cmx3600"), default="json",
                    help="json=editlist.json+EDITLIST.md（默认，与 --stage editlist 同一实现）；"
                         "otio=OpenTimelineIO JSON；cmx3600=标准 CMX3600 EDL")
    ap.add_argument("--out", default="", help="输出路径（缺省 work/editlist.<ext>）")
    ap.add_argument("--title", default="", help="片名（OTIO name / EDL TITLE）")
    ap.add_argument("--mp4", default="", help="成片路径（覆盖清单里的 source_mp4；不传就沿用）")
    ap.add_argument("--selftest", action="store_true",
                    help="跑内置用例（纯标准库、不联网、<3 秒；不读仓库里的 work/）")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    try:
        if a.fmt == "json":
            jp, mp = write(a.work, out_mp4=a.mp4, title=a.title)
            print("[editlist] 镜头清单 -> %s" % jp)
            print("[editlist] 人可读表 -> %s" % mp)
            return 0
        if a.fmt == "otio":
            p = write_otio(a.work, out=a.out, title=a.title, out_mp4=a.mp4)
        else:
            p = write_cmx3600(a.work, out=a.out, title=a.title, out_mp4=a.mp4)
    except ValueError as exc:
        print("[editlist] %s" % exc, file=sys.stderr)
        return 2
    print("[editlist] %s -> %s" % (a.fmt, p))
    return 0


if __name__ == "__main__":
    sys.exit(main())
