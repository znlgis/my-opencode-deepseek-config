# -*- coding: utf-8 -*-
"""footage.py — 素材剪辑生产线（footage 模式）的一条龙入口。

    python footage.py --footage footage.json --work work --out out/film.mp4 --stage all

与零素材线的关系
----------------
render.py 是"每一帧由代码画出来"的生产线（画面 100% 可控、可复现、零素材）。
本脚本是"画面来自现成素材"的生产线：素材可以是网上下载的视频片段 / 电影镜头 /
图片，也可以是本地文件。两条线的**底盘完全一样**：

    TTS 实测时长 -> 时间轴 -> 采样级混音 -> loudnorm -> 质检报告

区别只在"画面从哪来"：一个来自 draw_frame(t, frame)，一个来自 sources[].at + len。

选哪条线（也是 SKILL.md 的分诊规则）
----------------------------------
  1. 用户给了素材（图片/视频/链接）            -> footage
  2. 没给素材，但网上能找到可用的画面素材      -> 先 fetch，再 footage
  3. 都找不到（或题材不该用现成画面）          -> 零素材线（render.py + design.json）

阶段（每个阶段只做自己的事，落盘后可单独重跑）
--------------------------------------------
    probe       素材体检（时长/分辨率/有无音轨）-> work/sources.json
    fetch       下载/落地素材 -> dl/ 或 sources[].path
    transcribe  转写 -> work/transcripts/*.json（定位镜头用；可 --allow-missing-asr 跳过）
    locate      关键词检索 -> 打印候选时间码（据此填 lines[].shot.at）
    tts         逐句旁白 + 实测时长 -> work/tts/、work/tts.json
    edl         时间轴 + EDL -> work/timeline.json、work/edl.json（越界镜头在这里拦住）
    cut         按 EDL 切镜（统一画幅 + 抽原声）-> work/segs/
    mix         三条总线混音 -> work/mix.wav
    assemble    拼接 + 字幕 + loudnorm -> 成片
    qa          F1..F9 专属门禁 + 通用质检 -> out/QC-REPORT-footage.md
    all         出片所需的阶段按依赖顺序跑完（素材已在本地时自动跳过 fetch）

--stage 之间是硬依赖：缺前置产物会明确说缺哪个、该先跑哪个，而不是半路炸在 ffmpeg 里。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import filmkit      # noqa: E402
import footageedit  # noqa: E402
import footagekit   # noqa: E402


def log(msg):
    print(msg, file=sys.stderr, flush=True)

def _setup_stdio():
    """被管道/文件重定向时切 UTF-8（与 render.py / filmcheck.py 同一口径）。

    Windows 控制台默认 cp936：日志一旦重定向进文件，下游按 UTF-8 读会整段乱码。
    实测（2026-11 素材线出片）568s 的 --stage all 日志全部读不出来，只能靠 grep 猜结论——
    而这正是"出了事故要复盘"和最需要日志的那一刻。交互式终端不动，避免改用户终端编码。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _load(args):
    return footagekit.load_footage(args.footage)


def _need(path, hint):
    p = Path(path)
    if not p.exists():
        raise SystemExit("缺 %s：先跑 --stage %s" % (p, hint))
    return p


def _write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ============================================================================
# stages
# ============================================================================

def st_probe(foot, work, args):
    log("== probe 素材体检")
    info = footagekit.probe_all(foot)
    _write_json(work / "sources.json", info)
    # 全部源缺失 = 这次体检**什么都没测**，不能报"全部完成"再返回 0：
    # 实测（2026-11）56 个源漏了 22 个，probe 打印 [missing] 后照样 exit 0，
    # 一句"全部完成"让人以为素材都就位。缺一部分留给 fetch 拦（那里有 --allow-missing-sources），
    # 全缺时这里直接失败，因为它连"素材能不能用"都没法回答。
    missing = [sid for sid, rec in info.items() if rec.get("missing")]
    if missing and len(missing) == len(info):
        raise SystemExit("[probe] %d 个源**全部**不存在，体检没有执行：%s\n"
                         "  先 --stage fetch 落地，或修 sources[].path"
                         "（路径基准是 footage.json 所在目录，不是当前工作目录）"
                         % (len(missing), ", ".join(missing[:6])))
    if missing:
        log("  [warn] %d/%d 个源不存在，fetch 阶段会拦：%s"
            % (len(missing), len(info), ", ".join(missing[:6])))
    video_cfg = foot.get("video") or {}
    need = []
    for sid, rec in info.items():
        if rec.get("missing"):
            continue
        sug = footagekit.suggest_treatment(rec, video_cfg)
        if sug.get("needs_crop") and sug.get("crop"):
            need.append(sid)
            log("  [treatment] %s 建议 crop=%s（%s）" % (sid, sug["crop"], sug["reason"]))
            if sug.get("burned_subs") or sug.get("watermark"):
                # 把要粘进 footage.json 的声明打出来：F2/F3 是几何判定，
                # 没有这些声明就只能记 skipped（"没查"不等于"通过"）。
                # 这是**条件声明**（如果原片真有字幕/水印），不是断言一定有。
                log("     若原片确实带烧录字幕/台标，sources[] 里补："
                    "\"burned_subs\": %s, \"watermark\": %s"
                    % (json.dumps(sug.get("burned_subs"), ensure_ascii=False),
                       json.dumps(sug.get("watermark"), ensure_ascii=False)))
    ok_n = sum(1 for r in info.values() if not r.get("missing")) - len(need)
    if ok_n:
        log("  [treatment] 其余 %d 个源与输出 %sx%s 同比例且尺寸够，默认无需裁切"
            % (ok_n, video_cfg.get("width") or 1920, video_cfg.get("height") or 1080))
    return info


def st_fetch(foot, work, args):
    log("== fetch 素材下载/落地")
    res = footagekit.fetch_all(foot, force=args.force)
    _write_json(work / "fetch.json", res)
    return res


def st_transcribe(foot, work, args):
    log("== transcribe 转写")
    info = _load_json(work / "sources.json") if (work / "sources.json").exists() else {}
    out = {}
    for sid, src in footagekit.source_map(foot).items():
        path = footagekit.source_path(foot, src)
        if not path.exists():
            log("  [skip] %s 没有本地文件（先 --stage fetch）" % sid)
            continue
        rec = info.get(sid) or footagekit.probe_file(path)
        if rec.get("is_image") or rec.get("is_audio_only"):
            log("  [skip] %s 是图片/纯音频，无需转写" % sid)
            continue
        out[sid] = footagekit.transcribe(path, work, model=args.model, lang=args.lang,
                                         force=args.force,
                                         allow_missing=args.allow_missing_asr,
                                         source_id=sid)
    _write_json(work / "transcripts" / "index.json",
                {k: {"segs": len(v.get("segs") or []), "dur": v.get("dur"),
                     "enabled": v.get("enabled")} for k, v in out.items()})
    return out


def st_locate(foot, work, args):
    log("== locate 关键词定位")
    if not args.keywords:
        raise SystemExit("--stage locate 需要 --keywords（逗号分隔，如 茅台,娄山关）"
                         "  —— 关键词走 Python 内部字符串，不要经 shell 参数（Windows 控制台 GBK 会乱码）")
    tdir = work / "transcripts"
    if not tdir.exists():
        raise SystemExit("缺转写目录：先跑 --stage transcribe")
    trs = []
    for p in sorted(tdir.glob("*.json")):
        if p.name == "index.json":
            continue
        d = _load_json(p)
        if d.get("segs"):
            trs.append(d)
    if not trs:
        raise SystemExit("没有可用的转写结果（faster-whisper 没装或没跑成功）")
    kws = [k.strip() for k in str(args.keywords).replace("，", ",").split(",") if k.strip()]
    report = {"keywords": kws, "results": {}}
    for d in trs:
        name = str(d.get("source_id") or Path(d.get("src") or "src").stem)
        hits = footagekit.locate(d, kws, n=args.n)
        report["results"][name] = hits
        log("\n### %s" % name)
        for line in footagekit.locate_report(hits, kws).splitlines():
            log("  " + line)
    _write_json(work / "locate.json", report)
    log("\n定位结果已写 work/locate.json；填进 lines[].shot（source + at）后跑 --stage edl")
    return report


def st_tts(foot, work, args):
    log("== tts 旁白")
    audio = foot.get("audio") or {}
    rows = filmkit.tts_batch(foot["lines"], str(work),
                             voice=audio.get("voice") or "zh-CN-YunyangNeural",
                             rate=audio.get("rate") or "+0%",
                             pitch=audio.get("pitch") or "+0Hz",
                             workers=int(audio.get("workers") or 4),
                             trim=bool(audio.get("trim_silence", True)),
                             words=bool(audio.get("words", True)))
    _write_json(work / "tts.json", rows)
    # 每句的 mp3 必须真的落地：tts_batch 只保证"合成调用返回了"，文件写失败/被清理时
    # 它不会替我们发现。等 mix 阶段才发现缺一句，代价是整片重跑；这里先点名。
    missing = [str(ln["id"]) for ln in foot["lines"]
               if not (Path(work) / "tts" / (str(ln["id"]) + ".mp3")).is_file()]
    if missing:
        raise SystemExit("这些句子的旁白文件没生成：%s（看上面 tts 的报错；重跑 --stage tts）"
                         % ", ".join(missing))
    log("  旁白总时长 %.2fs / %d 句" % (sum(float(r["dur"]) for r in rows), len(rows)))
    return rows


def _load_tts(work, foot):
    p = Path(work) / "tts.json"
    if not p.exists():
        raise SystemExit("缺 work/tts.json：先跑 --stage tts")
    rows = _load_json(p)
    # 契约文件被手改 / 半截写入是素材线常态：顶层不是数组时给一句人话，
    # 而不是 TypeError: string indices must be integers（实测过，栈里没有任何定位信息）。
    if not isinstance(rows, list):
        raise SystemExit("work/tts.json 顶层必须是句子数组（现在是 %s）：重跑 --stage tts"
                         % type(rows).__name__)
    broken = [i for i, r in enumerate(rows)
              if not isinstance(r, dict) or "id" not in r or "dur" not in r]
    if broken:
        raise SystemExit("work/tts.json 第 %s 项缺 id/dur：重跑 --stage tts"
                         % "、".join(str(i + 1) for i in broken[:6]))
    known = {str(r["id"]) for r in rows}
    missing = [str(l["id"]) for l in foot["lines"] if str(l["id"]) not in known]
    if missing:
        raise SystemExit("tts.json 缺这些句子：%s（改过台词？重跑 --stage tts）"
                         % ", ".join(missing))
    return rows


def st_edl(foot, work, args):
    log("== edl 时间轴 + 剪辑清单")
    tts_rows = _load_tts(work, foot)
    tl = footageedit.build_timeline(foot, tts_rows)
    _write_json(work / "timeline.json", tl)
    log("  时间轴 %.2fs（%d 句）" % (tl["total"], len(tl["lines"])))
    _budget = footagekit.source_budget(tl["total"])
    _have = len(footagekit.source_map(foot))
    log("  素材预算：%.0fs -> 推荐 %d 个独立来源（硬下限 %d）；当前声明 %d 个"
        % (_budget["total_sec"], _budget["recommended"], _budget["minimum"], _have))
    srcs_info = {}
    sp = work / "sources.json"
    if sp.exists():
        srcs_info = _load_json(sp)
    edl, problems = footageedit.make_edl(foot, tl, sources_info=srcs_info)
    _write_json(work / "edl.json", edl)
    if problems:
        log("  [F1] EDL 发现 %d 个问题：" % len(problems))
        for p in problems:
            log("    - %s" % p)
        if args.strict_edl:
            raise SystemExit("EDL 有问题（--strict-edl）：修好 lines[].shot 再跑")
        # 默认不阻断（历史行为），但必须明说"这次没拦"：否则只跑 --stage edl 的人
        # 看到 exit 0 会以为 EDL 干净，而 F1 其实已经报了问题（全链 qa 才会判 fail）。
        log("  [F1] 本次未加 --strict-edl：以上问题**不阻断**，edl.json 已照常写出；"
            "交付前请跑 --stage qa 确认 F1")
    else:
        log("  [F1] EDL 通过（%d 镜 / %.2fs）"
            % (len(edl["shots"]), sum(s["len"] for s in edl["shots"])))
    # 素材量闸（与 F8 同一口径，但**提前**到切镜之前）：切了 40 个镜头再发现
    # "只有 2 个源"就等于白cut一遍。默认 fail-closed，显式 --allow-sparse-sources 才继续。
    usage = footagekit.source_usage(edl)
    if usage["distinct"] < _budget["minimum"]:
        msg = ("素材太少：%d 个独立来源 / %.0fs（硬下限 %d、推荐 %d）。\n"
               "  画面会全程是同一张图在平移。补素材，或加 --allow-sparse-sources 显式放行\n"
               "  （F8 会把它记成 fail，不会因为放行就变成 pass）"
               % (usage["distinct"], _budget["total_sec"],
                  _budget["minimum"], _budget["recommended"]))
        if args.allow_sparse_sources:
            log("  [F8] WARN " + msg)
        else:
            raise SystemExit("[F8] " + msg)
    elif usage["distinct"] < _budget["recommended"]:
        log("  [F8] 提示：%d 个来源低于推荐 %d，画面重复度会偏高"
            % (usage["distinct"], _budget["recommended"]))
    return {"timeline": tl, "edl": edl, "problems": problems}


def st_cut(foot, work, args):
    log("== cut 切镜")
    edl = _load_json(_need(work / "edl.json", "edl"))
    rows = footageedit.cut_shots(foot, edl, work, crf=int(foot.get("crf", 16)),
                                 preset=str(foot.get("preset", "veryfast")))
    _write_json(work / "cut.json", rows)
    return rows


def st_mix(foot, work, args):
    log("== mix 混音")
    tl = _load_json(_need(work / "timeline.json", "edl"))
    cut = _load_json(_need(work / "cut.json", "cut"))
    tts_rows = _load_tts(work, foot)
    return footageedit.mix_tracks(tts_rows, tl, cut, foot, work)


def st_assemble(foot, work, args):
    log("== assemble 出片")
    tl = _load_json(_need(work / "timeline.json", "edl"))
    cut = _load_json(_need(work / "cut.json", "cut"))
    ass = footageedit.write_ass(tl, foot, work / "sub.ass")
    silent = footageedit.concat_video(cut, work)
    out = footageedit.assemble(foot, work, args.out, ass_path=ass["path"],
                               crf=int(foot.get("crf", 19)),
                               preset=str(foot.get("preset", "medium")))
    log("  [done] %s" % out)
    return {"out": out, "silent": silent, "ass": ass}


def _run_deep_check(work, out, tl):
    """跑 qa_frames 帧级深检（只读成片），返回 {ok, summary, errors, report}。

    失败不阻断 F 门禁的既有结论（flicker/空窗只是补充证据），但要如实写进 payload，
    并让 --strict-qa 把它一起判死 —— "没跑"和"跑了但有 error"必须能分开。
    """
    import subprocess as _sp
    shots = [round(float(r.get("shot_start", r["start"])), 3)
             for r in (tl.get("lines") or [])[1:]]
    shots_json = Path(work) / "qa" / "shot_cuts.json"
    shots_json.parent.mkdir(parents=True, exist_ok=True)
    shots_json.write_text(json.dumps(shots), encoding="utf-8")
    report = Path(work) / "qa" / "deep.json"
    cmd = [sys.executable, str(Path(__file__).with_name("qa_frames.py")), str(Path(out).resolve()),
           "--shots", str(shots_json), "--out", str(report)]
    cues = Path(work) / "cues.json"
    if cues.exists():
        cmd += ["--cues", str(cues)]
    p = _sp.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        return {"ok": False, "error": (p.stderr or p.stdout or "")[-400:].strip()}
    data = _load_json(report) if report.exists() else {}
    errs = data.get("errors") or []
    blacks = data.get("black_windows") or []
    fl = data.get("flicker") or []
    return {"ok": not errs, "report": str(report),
            "summary": "闪烁 %d（已解释 %d）/ 空窗 %d / error %d"
                       % (len(fl), sum(1 for f in fl if f.get("expected")), len(blacks), len(errs)),
            "errors": errs[:5]}


def st_qa(foot, work, args):
    log("== qa 质检")
    import footageqa
    out = Path(args.out)
    if not out.exists():
        raise SystemExit("找不到成片：先跑 --stage assemble")
    tl = _load_json(work / "timeline.json") if (work / "timeline.json").exists() else {"lines": []}
    edl = _load_json(work / "edl.json") if (work / "edl.json").exists() else {"shots": []}
    # 素材线原来只跑 F1..F9 + 容器级质检，**没有帧级深检**（闪烁/空窗/同步），
    # 而 SKILL.md 说这一步会自动继承深检 —— 报告就"看起来查过了"。这里补上：
    # 复用 qa_frames，切点用 shot_start（真硬切位置），cues.json 存在就带上。
    #
    # 顺序很关键：深检必须在 run_all **落盘之前**算好并传进去。以前的写法是
    # 先 run_all（写 footage-gates.json / QC 报告）再补 deep，于是 deep 只进了
    # stderr：gates 与报告里永远没有它，--strict-qa 也就不判它（深检有 error 照样 exit 0）。
    deep = None
    if os.environ.get("FOOTAGE_SKIP_DEEP") != "1" and not getattr(args, "no_deep", False):
        deep = _run_deep_check(work, out, tl)
        log("  [deep] %s" % (deep.get("summary") or deep.get("error") or ""))
    payload = footageqa.run_all(foot, work, out, tl, edl,
                                strict=args.strict_qa, deep=deep)
    return payload


def st_accept(foot, work, args):
    """写签核文件（省得手抄 fingerprint 再手写 JSON）。

    F7 的签核指纹是"内容指纹"：改了台词/镜头/配乐音量/片尾出处卡都会变。
    手工抄 16 位指纹容易抄错（抄错了 F7 会判"内容已变"→ skipped，看起来像没签）。
    这里直接从当前契约算指纹写盘，--by 记签核人（默认 user），--note 写备注。
    """
    import footageqa
    edl = _load_json(work / "edl.json") if (work / "edl.json").exists() else {}
    if not edl.get("shots"):
        raise SystemExit("[accept] 缺 work/edl.json：先跑 --stage edl（签核要绑 EDL 指纹）")
    fp = footageqa._fingerprint(foot, edl)
    so = work / "footage-signoff.json"
    verdict = "approved" if not args.reject else "rejected"
    payload = {"fingerprint": fp, "verdict": verdict,
               "by": str(args.by or "user"),
               "note": str(args.note or ("看过联系表：%s" % (work / "qa" / "footage-sheet.png").name))}
    so.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    log("== accept 已写签核 %s" % so)
    log("   fingerprint=%s  verdict=%s  by=%s" % (fp, verdict, payload["by"]))
    return payload


def st_explain(foot, work, args):
    """只报"哪些阶段过时了、为什么、该跑什么"，不跑任何阶段。

    为什么需要：改一句台词要重跑 tts→edl→cut→mix→assemble→qa；
    但如果只改了 treatment，tts/edl 是好的、cut 之后全废。没有这个命令时，
    只能凭记忆猜"这次该从哪跑"，猜错就是白跑 6 分钟（或更糟：拿旧分块拼新时间轴）。
    """
    def mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return None
    arts = [
        ("tts", work / "tts.json", [Path(args.footage)]),
        ("edl", work / "edl.json", [work / "tts.json", Path(args.footage)]),
        ("cut", work / "segs", [work / "edl.json", Path(args.footage)]),
        ("mix", work / "mix.wav", [work / "edl.json"]),
        ("assemble", Path(args.out), [work / "mix.wav", work / "edl.json"]),
        ("qa", Path(args.out).parent / "QC-REPORT-footage.md", [Path(args.out)]),
    ]
    rows = []
    for name, art, deps in arts:
        t_art = mtime(art)
        if t_art is None:
            rows.append((name, "缺失", "该跑 --stage %s" % name))
            continue
        older = [d.name for d in deps if mtime(d) is not None and mtime(d) > t_art]
        if older:
            rows.append((name, "过时", "%s 比它新 -> 重跑 --stage %s" % ("、".join(older), name)))
        else:
            rows.append((name, "新鲜", ""))
    stale = [r for r in rows if r[1] != "新鲜"]
    if stale:
        first = stale[0][0]
        hint = ("python footage.py --footage %s --work %s --out %s --from %s"
                % (args.footage, work, args.out, first))
    else:
        hint = "全部新鲜；要出片直接 --stage all（素材在地时 fetch 会自动跳过）"
    log("== explain（只看不跑）")
    for name, state, why in rows:
        log("  %-9s %-4s %s" % (name, state, why))
    log("  下一步：%s" % hint)
    return {"stages": [{"stage": n, "state": s, "why": w} for n, s, w in rows],
            "stale": [r[0] for r in stale], "next": hint}


STAGES = {
    "probe": st_probe, "fetch": st_fetch, "transcribe": st_transcribe, "locate": st_locate,
    "accept": st_accept, "explain": st_explain,
    "tts": st_tts, "edl": st_edl, "cut": st_cut, "mix": st_mix,
    "assemble": st_assemble, "qa": st_qa,
}
# 顺序即依赖：**fetch 必须在 probe 之前**。
# probe 要靠本地文件才能量出 dur/宽高；纯 url 素材在首跑时还没落地，probe 会把全部源判成
# missing 并 SystemExit（"体检没有执行"）——fetch 根本没机会跑，文档主打的"网上下载素材 +
# --stage all" 首跑必失败。混合源时更隐蔽：probe 先把远程源写成 missing（没有 dur），
# fetch 之后不刷新 sources.json，于是 EDL 不判越界、F1 在 qa 里永远 skipped。
# 反过来 fetch 不读 sources.json（它只按 path/url 落地），所以先 fetch 后 probe 没有副作用，
# 而且 probe 量到的就是落地后的真实文件。
ORDER = ["fetch", "probe", "transcribe", "tts", "edl", "cut", "mix", "assemble", "qa"]
# 不参与线性链路、必须单独调用的阶段（accept 是人工闸，explain 只读不跑）
SIDE_STAGES = ["accept", "explain"]


def _resolve_stages(raw, names):
    """把 --stage 解析成有序阶段名列表（"all" 原样返回）。

    原来只能跑一个阶段：改一镜素材（cut）要重跑 cut→mix→assemble→qa，只能跑四遍
    或者整条 all（实测每次约 230 s + qa 180 s）。这里支持 "cut,mix,assemble" 与
    "assemble,qa" 这种写法，顺序**按 ORDER 归一**（不按用户书写顺序），
    因为阶段之间是硬依赖，乱序跑没有意义。
    """
    text = str(raw or "all").strip()
    if text == "all":
        return "all"
    want = [x.strip() for x in text.split(",") if x.strip()]
    # 未知阶段必须先校验，再处理 side 阶段：以前 side 的提前 return 在 bad 校验之前，
    # 于是 `--stage accept,typo` 把 typo 静默吞掉（只跑 accept 并退 0），
    # 而 `--stage cut,typo` 却会报错——同一个开关两种行为。实测复现过。
    bad = [x for x in want if x not in names and x != "all"]
    if bad:
        raise SystemExit("--stage 里有未知阶段 %s（合法：all、%s）"
                         % (bad, "、".join(names)))
    side = [x for x in want if x in SIDE_STAGES]
    if side:
        # accept / explain 是人工闸 / 只读诊断，不是链路阶段：**必须单独跑**。
        # 以前这里直接 return side，于是 `--stage accept,cut,qa` 只跑 accept 并退 0，
        # 其余合法阶段被静默吞掉——用户看到 exit 0 会以为片子已经切好、质检过（实测复现）。
        # 选"显式报错"而不是"顺便把链路也跑了"：签核 accept 绑的是**当前** EDL 指纹，
        # 同一次调用里边签核边重切，签的到底是哪一版就说不清了。
        if len(want) > 1:
            others = [n for n in want if n not in SIDE_STAGES]
            raise SystemExit("--stage 里的 %s 是独立动作，必须单独跑；"
                             "不能和链路阶段混写（本次还带了：%s）"
                             % ("/".join(side), "、".join(others)))
        return side

    if "all" in want:
        return "all"
    return [n for n in ORDER if n in want]


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="素材剪辑生产线：下载/本地素材 -> 旁白 -> 时间轴 -> 切镜 -> 混音 -> 成片 -> 门禁",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--footage", default="footage.json", help="契约文件（默认 footage.json）")
    ap.add_argument("--work", default="work", help="中间产物目录（默认 work）")
    ap.add_argument("--out", default="out/film.mp4", help="成片路径（默认 out/film.mp4）")
    ap.add_argument("--stage", default="all",
                    help="跑哪个/哪些阶段：all、单个名，或逗号分隔的多个名前缀"
                         "（例 --stage cut,mix,assemble）。默认 all。"
                         "合法名：" + "/".join(list(STAGES.keys()) + ["all"]))
    ap.add_argument("--from", default="", dest="from_stage",
                    help="从某阶段跑到底（含该阶段），例 --from cut；"
                         "与 --stage 同时给时以 --stage 为准")
    ap.add_argument("--no-deep", action="store_true",
                    help="qa 阶段跳过帧级深检（闪烁/空窗/同步）。默认跑；"
                         "改台词后只想快速看门禁时用它省约 3 分钟")
    ap.add_argument("--by", default="", help="accept 用：签核人（默认 user）")
    ap.add_argument("--note", default="", help="accept 用：签核备注")
    ap.add_argument("--reject", action="store_true",
                    help="accept 用：写 rejected（看过但不同意，F7 会判 fail）")
    ap.add_argument("--force", action="store_true", help="忽略缓存（fetch / transcribe / tts）")
    ap.add_argument("--model", default="small", help="转写模型（默认 small）")
    ap.add_argument("--lang", default="zh", help="转写语种（默认 zh）")
    ap.add_argument("--allow-missing-asr", action="store_true",
                    help="没有 faster-whisper 也继续（定位退化为手填时间码）")
    ap.add_argument("--keywords", default="", help="locate 用：逗号分隔的关键词")
    ap.add_argument("--n", type=int, default=12, help="locate 返回的候选条数")
    ap.add_argument("--strict-edl", action="store_true", help="EDL 有问题直接失败")
    ap.add_argument("--strict-qa", action="store_true", help="F 门禁 fail/skipped、帧级深检失败或通用质检 error 直接失败")
    ap.add_argument("--allow-sparse-sources", action="store_true",
                    help="素材数低于硬下限也继续（会在 QC 报告里记 F8 fail 的旁路说明）")
    ap.add_argument("--allow-missing-sources", action="store_true",
                    help="有源下载失败也继续（默认 fail-closed：缺素材就别往下切）")
    ap.add_argument("--json", action="store_true", help="stdout 只输出 JSON")
    args = ap.parse_args(argv)
    stages_req = _resolve_stages(args.stage, list(STAGES.keys()))

    _setup_stdio()

    t0 = time.time()
    foot = _load(args)
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    args.out = str(out_path)

    log("footage  %s" % foot.get("title"))
    log("工作目录 %s" % work)

    if args.from_stage:
        fs = str(args.from_stage).strip()
        if fs not in ORDER:
            raise SystemExit("--from 里有未知阶段 %r（合法：%s）" % (fs, "、".join(ORDER)))
        if stages_req == "all":
            stages_req = ORDER[ORDER.index(fs):]
    run_all = stages_req == "all"
    summary, stages = {}, (ORDER if run_all else stages_req)
    for name in stages:
        if run_all:
            # all 只跑出片必需的阶段：下载与转写是准备动作，素材/定位已完成时不该重跑
            if name == "fetch":
                missing = [sid for sid, s in footagekit.source_map(foot).items()
                           if not footagekit.source_path(foot, s).exists()]
                if not missing:
                    log("== fetch 跳过（素材都在本地）")
                    continue
                log("== fetch 需要下载 %d 个源：%s" % (len(missing), ", ".join(missing)))
            if name in ("transcribe", "locate"):
                log("== %s 跳过（all 只跑出片必需阶段；定位请单独 --stage locate）" % name)
                continue
        t1 = time.time()
        summary[name] = STAGES[name](foot, work, args)
        log("-- %s 完成（%.1fs）" % (name, time.time() - t1))
        if name == "fetch":
            still = [sid for sid, s in footagekit.source_map(foot).items()
                     if not footagekit.source_path(foot, s).exists()]
            if still:
                msg = ("还有 %d 个源没落地：%s\n"
                       "  素材不全就往下切＝成片少画面。修复素材或加 --allow-missing-sources"
                       % (len(still), ", ".join(still)))
                if args.allow_missing_sources:
                    log("  [fetch] WARN " + msg)
                else:
                    raise SystemExit("[fetch] " + msg)

    dt = time.time() - t0
    payload = {"title": foot.get("title"), "stage": args.stage,
               "stages_requested": (stages_req if isinstance(stages_req, list) else "all"),
               "work": str(work),
               "out": args.out, "cost_s": round(dt, 1), "stages": list(summary.keys())}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    log("全部完成（%.1fs）" % dt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
