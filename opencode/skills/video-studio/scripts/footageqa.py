# -*- coding: utf-8 -*-
"""footageqa.py — 素材剪辑生产线的专属门禁（F1..F9）。

现有门禁（G0 / qa_frames / qaasr / VMAF）默认"画面是代码画出来的、同一参数重渲必然一致"。
素材线的头号问题不是帧闪烁，而是**画面里不该出现的东西**：

  F1 镜头越界        EDL 里 at+len 超过源时长 -> 切出尾帧冻结/黑帧
  F2 原字幕残留      源片烧录的中文字幕没治理干净 -> 成片"两行字幕打架"
  F3 水印残留        平台台标/水印没裁掉 -> 一看就是搬运
  F4 音画等长        音频总线与视频不等长 -> 会悄悄吃掉片尾
  F5 素材溯源        没出处标注 -> 无法交付（版权与诚实两重要求）
  F6 旁白/原声比例   原片自带解说盖住旁白 -> "很吵、听不清"
  F7 人工签核        联系表 + 逐镜台词，人看过才签

三档语义与技能其他门禁一致：pass = 真的查了且通过；fail = 查了没过；
skipped = 这次没执行（缺素材 / 显式跳过 / 内容已变），**skipped 不等于通过**。

设计取舍：
  * 不依赖 cv2：F2/F3 用 numpy 的行边缘能量与跨帧方差，缺 cv2 也能跑。
  * 每条门禁输出实测值，不是只给结论——"看起来没问题"不是凭据。
  * 门禁与签核绑内容指纹：改了 footage.json 或 EDL，旧签核自动失效。
  * 采样区一律先定位**活动画面区**（_longest_active_run）：素材线的成片有遮幅，
    直接按成片画布比例取样会把黑边当成画面（F2/F3 第一版都栽在这）。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import filmkit      # noqa: E402
import footageedit  # noqa: E402
import footagekit   # noqa: E402

# F6 阈值：旁白窗口 RMS 要比间隙 RMS 高多少 dB。判据不放松（真出现"听不清"就该红），
# 只在余量不足时提示——旧默认 env_gain=0.12 实测 12.1 dB，属于"刚好压线"的脆平衡。
VOICE_OVER_MIN_DB = 12.0
VOICE_OVER_MARGIN_DB = 2.0


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 抽帧与度量
def _grab_gray(path, t, w=320):
    """抽一帧转灰度 numpy（缩到 w 宽）。ffmpeg 直出 rawvideo，缺 cv2 也能跑。"""
    import numpy as np
    p = subprocess.run([filmkit.FFMPEG, "-v", "error", "-ss", "%.3f" % max(0.0, float(t)),
                        "-i", str(path), "-frames:v", "1", "-vf", "scale=%d:-2" % w,
                        "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
    if p.returncode != 0 or not p.stdout:
        return None
    a = np.frombuffer(p.stdout, dtype=np.uint8)
    if a.size % w:
        return None
    return a.reshape(-1, w).astype(np.float32)


def _longest_active_run(luma, spread, min_rows=40):
    """最长的一段连续"有内容"的行区间 (y0, y1)。

    成片结构是：上遮幅(黑) | 画面 | 下遮幅(黑) | 自产字幕。
    取最长连续段才能稳定落在画面本身；用 min..max 会把自产字幕也圈进来
    （F2 第一版就栽在这：把自家字幕当成源字幕，比值 3.82 必然 fail）。
    """
    # 阈值刻意放低：雾山、夜景、纯色暗部都是真实素材的常态，
    # 用 4.0/10 会把"低对比度但正常"的画面判成黑边，采样区漂到字幕带上。
    active = (luma > 8.0) & (spread > 2.0)
    best = (0, 0, 0)
    run = None
    for y in range(active.size):
        if active[y]:
            if run is None:
                run = y
        elif run is not None:
            if y - run > best[0]:
                best = (y - run, run, y)
            run = None
    if run is not None and active.size - run > best[0]:
        best = (active.size - run, run, active.size)
    if best[0] < min_rows:
        return None
    return best[1], best[2]


def _stable(value):
    """把契约值归一成"同一份内容算同一个哈希"的形态。

    为什么要递归归一：
      * JSON 里 1 与 1.0、0.3 与 0.30000000000000004（浮点累加）都是"人眼一样"的值，
        序列化字符串却不同；不过一手就会让没改过的工程"旧签核突然失效"。
        浮点统一 round(…, 6) 后转字符串。
      * dict 交给 json.dumps(sort_keys=True) 排序；list 保持顺序——lines / shots 的
        先后本身就是内容（决定画面与时间轴），不能被排序吃掉。
      * 只做数值归一，不做类型强转：None / "" / False 各代表不同语义，不能合并。
    """
    if isinstance(value, dict):
        return {str(k): _stable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stable(v) for v in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return repr(round(float(value), 6))
    if value is None:
        return None
    return str(value)


def _fingerprint(foot, edl):
    """签核指纹：契约 + EDL 的内容哈希。改内容 -> 旧签核自动失效。

    覆盖范围 = 会改变成片观感的全部"声明值"，**不包括文件路径与 url**
    （换机器、换素材目录不该让签核失效）：title / treatment / subtitle /
    video（fps 与分辨率）/ audio（voice、rate、pitch、三路增益、music 与
    music_file）/ pacing（lead/tail/hold/outro，直接决定镜头长短与片尾）/
    credit（片尾出处卡）/ sources（license_note、burned_subs、watermark——它们
    决定 F2/F3 的判定）/ lines（id、text、sub、shot、hold）/ EDL 的 shots。

    反过来说，下面任何一类改动都会让 work/footage-signoff.json 里的旧签核
    **自动失效**（F7 变 skipped 并写明"内容已变"），必须重新看片：
      * 改台词 / 上屏字幕 / 镜头指向 / 镜头长度 / 每句 hold；
      * 改画幅 fps 与分辨率、改字幕字号与边距；
      * 改旁白声线/语速/音高、改环境声/配乐增益，或换配乐文件与曲风参数；
      * 改 lead / tail / outro（镜头与片尾长度全会变）；
      * 改片尾出处卡文字或出现时间；
      * 改素材出处说明，或改字幕带 / 水印框声明（F2/F3 结论会变）。
    """
    sources = []
    for s in foot.get("sources") or []:
        # treatment / clean 必须进指纹：它们直接决定 F2/F3 的结论（crop 框、上屏声明）。
        # 漏掉的话，"给某源加了 crop 把字幕带裁掉"这种改动**不会**让旧签核失效，
        # F7 仍报"已签核"，等于拿旧片的签核给新画面背书。
        sources.append({"id": s.get("id"),
                        "license_note": s.get("license_note"),
                        "burned_subs": s.get("burned_subs"),
                        "watermark": s.get("watermark"),
                        "clean": s.get("clean"),
                        "treatment": s.get("treatment"),
                        "kind": s.get("kind")})
    audio = foot.get("audio") or {}
    payload = {"title": foot.get("title"),
               "treatment": foot.get("treatment"),
               "subtitle": foot.get("subtitle"),
               "video": foot.get("video"),
               "audio": {"voice": audio.get("voice"), "rate": audio.get("rate"),
                         "pitch": audio.get("pitch"),
                         "voice_gain": audio.get("voice_gain"),
                         "env_gain": audio.get("env_gain"),
                         "music_gain": audio.get("music_gain"),
                         # voice_duck_db 决定"人声处配乐/环境压多少 dB"（mix_tracks 读它）：
                         # 从 6 改到 12 是听感级改动，不进指纹就等于没改过。
                         "voice_duck_db": audio.get("voice_duck_db"),
                         "music_file": audio.get("music_file"),
                         "music": audio.get("music")},
               "pacing": foot.get("pacing"),
               "credit": foot.get("credit"),
               "licensing": foot.get("licensing"),
               "sources": sources,
               "lines": [{k: v for k, v in ln.items()
                          if k in ("id", "text", "sub", "shot", "hold")}
                         for ln in foot.get("lines") or []],
               "shots": [[s.get("id"), s.get("source"), s.get("at"), s.get("len")]
                         for s in (edl or {}).get("shots") or []]}
    h = hashlib.sha1()
    h.update(json.dumps(_stable(payload), ensure_ascii=False,
                        sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return h.hexdigest()[:16]


# ---------------------------------------------------------------- F1
def f1_edl(foot, work, out, tl, edl, ctx):
    srcs_info = {}
    sp = Path(work) / "sources.json"
    if sp.exists():
        srcs_info = json.loads(sp.read_text(encoding="utf-8"))
    shots = (edl or {}).get("shots") or []
    problems = footageedit.check_edl(edl, foot, sources_info=srcs_info) if shots else ["没有 EDL"]
    if problems:
        return dict(gate="F1", status="fail", detail="；".join(problems[:3]),
                    values={"problems": problems})
    # 覆盖度：check_edl 只在"源时长已知"时才判越界。sources.json 缺失、或某个源没探到
    # dur（探测失败 / 换过路径）时那条越界判定根本没执行，记 pass 就是"没查被当成通过"。
    # 图片源没有"源内时间码"语义（静帧循环铺满本镜），不参与越界判定。
    srcs = footagekit.source_map(foot)
    unknown = []
    for sid in sorted({str(s.get("source") or "") for s in shots}):
        rec = srcs_info.get(sid) or {}
        src = srcs.get(sid) or {}
        suffix = Path(str(src.get("path") or "")).suffix.lower()
        if rec.get("is_image") or suffix in footagekit.IMAGE_EXT:
            continue
        if not rec.get("dur"):
            unknown.append(sid)
    if unknown:
        return dict(gate="F1", status="skipped",
                    detail="缺源时长（work/sources.json 里没有 %s 的 dur），越界判定没执行："
                           "先跑 --stage probe 再重跑 qa（图片源不参与越界判定）"
                           % "、".join(unknown[:4]),
                    values={"unknown_duration": unknown, "shots": len(shots)})
    total = sum(s["len"] for s in shots)
    return dict(gate="F1", status="pass",
                detail="%d 镜 / %.2fs，无越界" % (len(shots), total),
                values={"shots": len(shots), "sum_len": round(total, 2),
                        "timeline_total": tl.get("total")})


# ---------------------------------------------------------------- F2/F3 共用
def _parse_crop(treatment):
    """解析 treatment.crop -> (x, y, w, h)；没写或格式不对返回 None。

    解析实现走 footagekit.parse_crop（cut 的几何预检用同一个）：
    门禁与切镜对 crop 的理解必须一致，各写一份就会"门禁说裁了、成片却没裁"。
    """
    box = footagekit.parse_crop(treatment)
    if not box:
        return None
    w, h, x, y = box
    return x, y, w, h


def _visible_box(foot):
    """素材视角下"最终会出现在画面里"的矩形 (x0, y0, x1, y1)，坐标是**源像素**。

    素材线的画面治理是"crop -> scale -> pad"，所以成片可见区 = crop 框本身；
    scale/pad 只是把它装进输出画布，不会把裁掉的内容加回来。
    没写 crop 时返回 None：源分辨率各不相同，算不出"整帧"到底是多大；调用方按
    skipped 处理（可见区未知 != 通过）。
    """
    treatment = foot.get("treatment") or {}
    crop = _parse_crop(treatment)
    if crop:
        x, y, w, h = crop
        return x, y, x + w, y + h
    return None


def _declared_band(src, key):
    """取 sources[].burned_subs / watermark 的声明值。

    两种写法：
      "burned_subs": {"y0": 740, "y1": 824}       # 字幕带的纵向范围
      "watermark":   {"x": 1580, "y": 16, "w": 316, "h": 44}
    也可以用 probe 的建议值（--stage probe 会打印）直接粘进来。
    """
    v = src.get(key)
    if not v:
        return None
    if isinstance(v, dict):
        return v
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        return {"y0": v[0], "y1": v[1]} if key == "burned_subs" else {"x": v[0], "y": v[1]}
    return None


def _clean_claim(src, key):
    """取 sources[].clean 的布尔声明：True/False，或 None（没声明）。

    为什么需要这个字段：F2/F3 是几何判定，必须先知道"字幕带/水印框在哪"。可素材本身
    **没有**字幕/水印时，没有区间可写，于是这两条门禁对干净素材永远 skipped——
    实测自己渲染的分镜（55 个源）就是这样，报告里两条永远是"没查"，而"没查"不等于"通过"。
    clean 让"我核实过它干净"成为一种可被审计的声明，而不是沉默。

    声明与区间同时出现 = 契约自相矛盾（既说干净又给出残留区间），交给调用方判 fail。
    """
    clean = (src or {}).get("clean")
    if not isinstance(clean, dict):
        return None
    v = clean.get(key)
    if v is None:
        return None
    return bool(v)


def _clean_why(src):
    clean = (src or {}).get("clean") or {}
    return str(clean.get("why") or "").strip()


def _load_sources_info(work):
    """读 work/sources.json（probe 结果）。读不到就返回空 dict —— 调用方自己决定降级。"""
    import json as _json
    p = Path(str(work)) / "sources.json"
    try:
        with open(p, encoding="utf-8") as fh:
            data = _json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _visible_box_for_source(foot, src, info=None):
    """单个源的"最终可见区"：有 crop 用 crop；没 crop 就是**整帧**（源自己的显示宽高）。

    二〇二六-12 修：这里原来只读全片 foot["treatment"]，而切镜用的是
    footagekit.treatment_for(foot, src)（全片 treatment 深合并 sources[].treatment）。
    只要某源单独写了 crop，门禁判的可见区和成片实际可见区就是两个矩形：
      * 源单独裁掉了字幕带 -> 门禁仍按全片 crop 判"相交" -> **假红**；
      * 全片 crop 被源覆盖成"不裁" -> 门禁以为裁了 -> **假绿**（烧录字幕上屏还记 pass）。
    现在逐源用同一函数解析 crop，坐标语义与 cut 完全一致。

    没裁切时可见区就是源整幅：只要声明了字幕带/水印框，它们必然可见 => fail，不是 skipped。
    宽高用**显示**尺寸（probe 的 display_width/height）：竖拍素材容器里是横的，
    用容器宽高会把 1080x1920 的画面当成 1920x1080，声明带判定整个错位。
    """
    tr = footagekit.treatment_for(foot, src)
    crop = _parse_crop(tr)
    if crop:
        x, y, w, h = crop
        return x, y, x + w, y + h
    rec = (info or {}).get(str(src.get("id"))) or {}
    w = rec.get("display_width") or rec.get("width")
    h = rec.get("display_height") or rec.get("height")
    if not (w and h):                      # 老版 sources.json 没有顶层宽高：退回 video[0]
        v0 = (rec.get("video") or [{}])[0] if rec.get("video") else {}
        w, h = v0.get("w"), v0.get("h")
    if w and h:
        return (0, 0, int(w), int(h))
    # 最后一条路：直接 ffprobe 这个源文件（sources.json 可能是旧版）
    try:
        pr = footagekit.probe_file(footagekit.source_path(foot, src))
        if pr.get("display_width") and pr.get("display_height"):
            return (0, 0, int(pr["display_width"]), int(pr["display_height"]))
        if pr.get("width") and pr.get("height"):
            return (0, 0, int(pr["width"]), int(pr["height"]))
    # SystemExit 必须一起接住：probe_file 对缺失文件是 raise SystemExit（不是 Exception），
    # 而 SystemExit 继承 BaseException，只有 `except Exception` 的写法接不住。
    # 后果不是"这一项判不了"，而是**整条 qa 崩掉**：F2/F3 会遍历契约里声明的所有源
    # （含 EDL 没用到、但已缺失的备选源），一个缺失源就让 run_all 连
    # work/footage-gates.json 与 QC 报告都写不出来——`--allow-missing-sources` 这条官方
    # 逃生口于是走到最后一步全盘作废，没有任何质检证据。
    except (Exception, SystemExit):         # noqa: BLE001 —— 探不到就按"无法判定"处理
        pass
    return None


def _overlaps(box, band, key):
    """声明区域是否与可见区相交（相交=没治理干净）。"""
    if not box or not band:
        return None
    x0, y0, x1, y1 = box
    if key == "burned_subs":
        b0 = float(band.get("y0", band.get("y", 0)))
        b1 = float(band.get("y1", b0 + band.get("h", 0) or 0))
        if b1 <= b0:
            return None
        return not (b1 <= y0 or b0 >= y1), (b0, b1)
    wx = float(band.get("x", 0)); wy = float(band.get("y", 0))
    ww = float(band.get("w", 0)); wh = float(band.get("h", 0))
    if ww <= 0 or wh <= 0:
        return None
    return (not (wx + ww <= x0 or wx >= x1 or wy + wh <= y0 or wy >= y1)), (wx, wy, ww, wh)


# ---------------------------------------------------------------- F2 原字幕残留
def f2_subtitle_bleed(foot, work, out, tl, edl, ctx):
    """烧录字幕有没有被治理掉。

    判据是**几何的**，不是"看画面像不像有字"：
      1. 每个源用它自己的分辨率声明字幕带（sources[].burned_subs，单位=源像素，
         通常由 --stage probe 的 suggest_treatment 给出建议值）；
      2. 算 treatment.crop 之后**还剩哪些源像素可见**；
      3. 声明带与可见区相交 -> 没治理干净，fail（报告里给出带子与可见区的具体区间）。

    为什么不用图像判据：实测下来"底部/中部能量比"在真实素材上正反例区间重叠
    （已治理成片 1.41、未治理原片 1.81），任何阈值都会误杀其中一类。
    门禁必须能明确回答"该裁的地方裁了没有"，而这个答案只有几何知道。
    同时仍会输出可疑度指标（底部亮像素占比）作为人工复核线索，但不参与判定。
    """
    frame_box = _visible_box(foot)
    info = _load_sources_info(work)
    srcs = footagekit.source_map(foot)
    problems, bad_decl, checked = [], [], 0
    clean_ok, contradict, unverified = [], [], []
    last_box = frame_box
    for sid, s in srcs.items():
        box = _visible_box_for_source(foot, s, info)
        last_box = box
        band = _declared_band(s, "burned_subs")
        claim = _clean_claim(s, "burned_subs")
        if claim is not None and band:
            # 既说"干净"又给出残留区间：契约自相矛盾，不能挑一个信
            contradict.append(sid)
            continue
        if claim is True:
            if not _clean_why(s):
                # clean 必须带 why：没有理由的"我核实过"不是证据，是免检条
                bad_decl.append(sid)
                continue
            clean_ok.append(sid)
            continue
        if not band:
            if s.get("burned_subs"):
                # 有声明但解析不出 band：不能当成"没声明"混过去，否则下面的 pass 会谎称查过
                bad_decl.append(sid)
            else:
                unverified.append(sid)
            continue
        checked += 1
        if box is None:
            continue                    # 可见区未知：交给下面的 skipped 分支
        rec = _overlaps(box, band, "burned_subs")
        if rec is None:
            bad_decl.append(sid)        # 声明区间非法（y1<=y0 / 非数字）
            continue
        hit, rng = rec
        if hit:
            problems.append("%s：字幕带 y=%.0f..%.0f 仍在可见区 y=%.0f..%.0f 内（crop 没盖住）"
                            % (sid, rng[0], rng[1], box[1], box[3]))
    suspicion = None
    times = ctx.get("sample_times") or []
    if times:
        vals = []
        for t in times:
            img = _grab_gray(out, t, w=480)
            if img is None:
                continue
            run = _longest_active_run(img.mean(axis=1), img.std(axis=1))
            if not run:
                continue
            y0, y1 = run
            band = img[y1 - max(6, int((y1 - y0) * 0.18)): y1]
            if band.size:
                vals.append(float((band > 190).mean()))
        if vals:
            suspicion = round(max(vals), 4)
    if problems:
        return dict(gate="F2", status="fail", detail="；".join(problems[:3]),
                    values={"problems": problems, "visible_box": frame_box,
                            "bright_suspicion": suspicion})
    if contradict:
        return dict(gate="F2", status="fail",
                    detail="这些源同时声明了 clean.burned_subs=true 与 burned_subs 区间（%s）："
                           "既说干净又给出残留区间，契约自相矛盾，挑一个信都是假绿"
                           % "、".join(contradict[:4]),
                    values={"contradiction": contradict, "bright_suspicion": suspicion})
    if bad_decl:
        # 顺序有意：**写坏了**的声明要先于"没声明"报出来。clean 少了 why、区间非法
        # 都是"声明了但不可用"，记 skipped 会让人以为只是没查——那正是本仓库反复
        # 强调的假绿：错的声明不能被当成沉默。
        return dict(gate="F2", status="fail",
                    detail="这些源的 burned_subs/clean 声明无法用于几何判定：%s"
                           "（burned_subs 需 {y0,y1} 且 y1>y0；clean 需 true/false + why）"
                           % "、".join(bad_decl[:4]),
                    values={"bad_declaration": bad_decl})
    if not checked and not clean_ok:
        # 顺序有意义：先看"有没有声明"。没声明时最该提示的是补 burned_subs，
        # 而不是叫人补 crop（那是两种完全不同的修法）。
        return dict(gate="F2", status="skipped",
                    detail="没有源声明 burned_subs（字幕带位置），也没有源声明 clean.burned_subs=true；"
                           "无法判定是否治理干净。用 --stage probe 的建议值填进 sources[].burned_subs，"
                           "或对确认无字幕的源写 sources[].clean（需带 why）",
                    values={"bright_suspicion": suspicion})
    # 用 last_box（逐源算出来的）而不是 frame_box（全片 treatment）：全片没写 crop、
    # 但 sources[].treatment.crop 写了的情况，frame_box 是 None 而判定其实已经做过。
    if last_box is None and checked:
        return dict(gate="F2", status="skipped",
                    detail="既没有 treatment.crop，work/sources.json 也没有源显示宽高："
                           "无法判定字幕带是否被裁掉。先跑 --stage probe，或补 treatment.crop",
                    values={"bright_suspicion": suspicion})
    if unverified:
        # 部分声明 = 部分素材**根本没查**。以前只要有一个源声明就记 pass：5 个源里
        # 4 个底部挂着烧录字幕，F2 照样是绿的（--strict-qa 也拦不住）。skipped 不是
        # 通过，这条必须如实降级并点名没声明的源。
        return dict(gate="F2", status="skipped",
                    detail="有 %d 个源既没声明 burned_subs 也没声明 clean（%s），等于没查；"
                           "其余 %d 个已声明。补齐后重跑（--stage probe 会给建议值）"
                           % (len(unverified), "、".join(sorted(unverified)[:4]),
                              checked + len(clean_ok)),
                    values={"bright_suspicion": suspicion, "declared": checked,
                            "declared_clean": sorted(clean_ok),
                            "sources": len(srcs), "unverified": sorted(unverified)})
    parts = []
    if checked:
        parts.append("%d 个源声明了烧录字幕带，且都在 crop 之外" % checked)
    if clean_ok:
        parts.append("%d 个源声明 clean（无烧录字幕）" % len(clean_ok))
    shown = last_box or frame_box
    if shown:
        parts.append("可见区 y=%.0f..%.0f" % (shown[1], shown[3]))
    return dict(gate="F2", status="pass",
                detail="；".join(parts),
                values={"visible_box": shown, "bright_suspicion": suspicion,
                        "declared": checked, "declared_clean": sorted(clean_ok),
                        "clean_why": {sid: _clean_why(srcs[sid]) for sid in clean_ok},
                        "sources": len(srcs)})


# ---------------------------------------------------------------- F3 水印残留
def f3_watermark(foot, work, out, tl, edl, ctx):
    """平台水印/台标有没有被治理掉（同样是几何判定）。

    水印是"位置固定、每帧都印着"的东西，但它常常压在画面内的角落，
    只靠"边缘能量 + 跨帧方差"这种图像指标，会把"静止的云/静止的天空"一起判进来
    （实测：真实素材上正反例的静度指标 0.47 vs 1.07，重叠且方向不稳定）。
    所以这里同样要求源声明水印框 sources[].watermark，然后判"它还在不在可见区里"。
    """
    frame_box = _visible_box(foot)
    info = _load_sources_info(work)
    srcs = footagekit.source_map(foot)
    problems, bad_decl, checked = [], [], 0
    clean_ok, contradict, unverified = [], [], []
    last_box = frame_box
    for sid, s in srcs.items():
        box = _visible_box_for_source(foot, s, info)
        last_box = box
        band = _declared_band(s, "watermark")
        claim = _clean_claim(s, "watermark")
        if claim is not None and band:
            contradict.append(sid)      # 既说干净又给出水印框：契约自相矛盾
            continue
        if claim is True:
            if not _clean_why(s):
                bad_decl.append(sid)    # clean 必须带 why，否则等于免检条
                continue
            clean_ok.append(sid)
            continue
        if not band:
            if s.get("watermark"):
                bad_decl.append(sid)    # 有声明但解析不出来：不能当成"没声明"
            else:
                unverified.append(sid)
            continue
        checked += 1
        if box is None:
            # 可见区未知时仍要先校验声明本身能否解析：坏框（如 x 非数字）不能因跳过几何判定
            # 而被 skipped 掩盖；交给下面的 bad_decl → fail 分支。
            x, y, w, h = (band.get("x", 0), band.get("y", 0), band.get("w", 0), band.get("h", 0))
            try:
                if w <= 0 or h <= 0 or min(float(x), float(y), float(w), float(h)) < 0:
                    bad_decl.append(sid)
            except (TypeError, ValueError):
                bad_decl.append(sid)
            continue
        rec = _overlaps(box, band, "watermark")
        if rec is None:
            bad_decl.append(sid)        # 声明区间非法（w/h<=0 / 非数字）
            continue
        hit, rng = rec
        if hit:
            problems.append("%s：水印 x=%.0f..%.0f y=%.0f..%.0f 仍在可见区 x=%.0f..%.0f y=%.0f..%.0f 内"
                            % (sid, rng[0], rng[0] + rng[2], rng[1], rng[1] + rng[3],
                               box[0], box[2], box[1], box[3]))
    if problems:
        return dict(gate="F3", status="fail", detail="；".join(problems[:3]),
                    values={"problems": problems, "visible_box": last_box})
    # 声明本身非法/自相矛盾与可见区是否能算无关：先判 fail（与 F2 同序）。放在 last_box is None
    # 之后会被 skipped 掩盖，坏声明悄悄放行。
    if bad_decl:
        return dict(gate="F3", status="fail",
                    detail="这些源的 watermark 声明无法用于几何判定：%s"
                           "（需要 {x,y,w,h} 且 w,h>0，或 [x,y]）"
                           % "、".join(bad_decl[:4]),
                    values={"bad_declaration": bad_decl, "visible_box": last_box})
    if contradict:
        return dict(gate="F3", status="fail",
                    detail="这些源同时声明了 clean.watermark=true 与 watermark 框（%s）："
                           "契约自相矛盾，挑一个信都是假绿" % "、".join(contradict[:4]),
                    values={"contradiction": contradict, "visible_box": last_box})
    if last_box is None:
        return dict(gate="F3", status="skipped",
                    detail="可见区未知（没有 treatment.crop，work/sources.json 里也没有源显示宽高）："
                           "判定不了水印是否被裁掉。先跑 --stage probe，或补 treatment.crop",
                    values={"visible_box": None})
    if not checked and not clean_ok:
        return dict(gate="F3", status="skipped",
                    detail="没有源声明 watermark（水印框），也没有源声明 clean.watermark=true；"
                           "无法判定水印是否去掉。用 --stage probe 的建议值填进 "
                           "sources[].watermark，或对确认无水的源写 sources[].clean（需带 why）",
                    values={"visible_box": last_box})
    if unverified:
        # 同 F2：部分声明 = 部分素材根本没查，不能记 pass（skipped ≠ 通过）。
        return dict(gate="F3", status="skipped",
                    detail="有 %d 个源既没声明 watermark 也没声明 clean（%s），等于没查；"
                           "其余 %d 个已声明。补齐后重跑（--stage probe 会给建议值）"
                           % (len(unverified), "、".join(sorted(unverified)[:4]),
                              checked + len(clean_ok)),
                    values={"visible_box": last_box, "declared": checked,
                            "declared_clean": sorted(clean_ok),
                            "sources": len(srcs), "unverified": sorted(unverified)})
    parts = []
    if checked:
        parts.append("%d 个源声明了水印框，且都在 crop 之外" % checked)
    if clean_ok:
        parts.append("%d 个源声明 clean（无水印）" % len(clean_ok))
    # 可见区取最后处理的那个源（last_box）：逐源可以用不同 crop，
    # 写全片唯一矩形只会给出一个"哪个源都不一定对"的数。
    return dict(gate="F3", status="pass",
                detail="%s（可见区 x=%.0f..%.0f y=%.0f..%.0f）"
                       % ("；".join(parts), last_box[0], last_box[2], last_box[1], last_box[3]),
                values={"visible_box": last_box, "declared": checked,
                        "declared_clean": sorted(clean_ok),
                        "clean_why": {sid: _clean_why(srcs[sid]) for sid in clean_ok},
                        "sources": len(srcs)})


# ---------------------------------------------------------------- F4
def f4_av_equal(foot, work, out, tl, edl, ctx):
    # "成片不存在"不是"没执行"，是**执行了但没有可交付物**：直接调 run_all
    # （自检 / 第三方脚本 / 上一阶段失败后重跑 qa）时若记 skipped，报告会看起来
    # "这条门禁没查"而不是"成片没有"，正是本仓库反复强调的假绿形态。
    if not out or not Path(str(out)).is_file():
        return dict(gate="F4", status="fail",
                    detail="成片不存在：%s（先跑 --stage assemble；成片没产出时音画等长无从谈起）"
                           % (out,),
                    values={"out": str(out)})
    raw = filmkit.probe(str(out)) or {}
    streams = raw.get("streams") or []
    if not streams:
        return dict(gate="F4", status="fail",
                    detail="成片探测不到任何流（ffprobe 无输出）：%s（文件损坏 / 0 字节？）" % out,
                    values={"out": str(out), "streams": 0})
    # 流"少了一路"和流"读不出时长"是两件事：素材线的成片必须有画面+音轨，
    # 少一路的成片不能交付。原来用 format.duration 给缺失的那一路兜底，
    # 于是"只有视频流"的成片被算成 video==audio==fmt_dur 直接 pass（实测）。
    has_v = any(s.get("codec_type") == "video" for s in streams)
    has_a = any(s.get("codec_type") == "audio" for s in streams)
    if not has_v or not has_a:
        lacking = "、".join([n for n, ok in (("视频流", has_v), ("音频流", has_a)) if not ok])
        return dict(gate="F4", status="fail",
                    detail="成片缺%s：%s（音画等长无从谈起；只有一路流的成片不能交付）"
                           % (lacking, out),
                    values={"out": str(out), "has_video": has_v, "has_audio": has_a})
    vdur = adur = None
    for s in streams:
        if s.get("codec_type") == "video" and s.get("duration"):
            vdur = float(s["duration"])
        elif s.get("codec_type") == "audio" and s.get("duration"):
            adur = float(s["duration"])
    # 流都在但某一路的 duration 字段缺失时，才用容器时长兜底（既不是"缺流"，也不是"读不出"）。
    fmt_dur = float((raw.get("format") or {}).get("duration") or 0.0)
    if vdur is None:
        vdur = fmt_dur or None
    if adur is None:
        adur = fmt_dur or None
    if not vdur or not adur:
        # 流在但时长读不出（容器缺 duration / 流被截断）：音画等长判不了，
        # 和"没有成片"一样不可交付，记 fail 并点名缺的是哪一路。
        lacking = "、".join([n for n, v in (("视频流", vdur), ("音频流", adur)) if not v])
        return dict(gate="F4", status="fail",
                    detail="成片读不到%s时长：%s（容器缺 duration 或流被截断）" % (lacking, out),
                    values={"out": str(out), "video": vdur, "audio": adur})
    diff = abs(vdur - adur)
    ok = diff <= 0.05
    return dict(gate="F4", status="pass" if ok else "fail",
                detail="video %.3fs / audio %.3fs（差 %.3fs）" % (vdur, adur, diff),
                values={"video": round(vdur, 3), "audio": round(adur, 3),
                        "diff": round(diff, 3), "threshold": 0.05})


# ---------------------------------------------------------------- F5
def f5_provenance(foot, work, out, tl, edl, ctx):
    missing = []
    for s in foot.get("sources") or []:
        if not str(s.get("license_note") or "").strip():
            missing.append(str(s.get("id")))
    credit = (foot.get("credit") or {}).get("text")
    if not str(credit or "").strip():
        missing.append("credit.text（片尾出处卡）")
    if missing:
        return dict(gate="F5", status="fail",
                    detail="缺出处：%s" % "、".join(missing[:4]),
                    values={"missing": missing})
    # 口径说明：这里数的是 footage.json 的 sources 记录数（可能包含没被 EDL 用到的备选源）；
    # 成片真正用了几个源看 F8 的 distinct。两个数不相等是正常的，但不能都笼统叫"源"。
    n_decl = len(foot.get("sources") or [])
    used = None
    try:
        used = len(footagekit.source_usage(edl if isinstance(edl, dict) else {})["per_source"])
    except Exception:            # noqa: BLE001 —— 没有 EDL 时只报声明数
        used = None
    return dict(gate="F5", status="pass",
                detail="%d 条 sources 记录都有 license_note（成片实际用到 %s 个，见 F8），且有片尾出处卡"
                       % (n_decl, used if used is not None else "?"),
                values={"credit": credit})


# ---------------------------------------------------------------- F6
def _rms(x):
    import numpy as np
    if x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def f6_voice_dominance(foot, work, out, tl, edl, ctx):
    """台词活跃区 vs 旁白间隙区的能量差（dB）。

    素材线最常见的失败是"原片自带解说 + 我们的旁白 = 两条人声互相盖"。
    在成片上量：旁白窗口内 RMS / 间隙内 RMS，差 12 dB 以上才算旁白稳压背景
    （与零素材线 voice_duck 同一口径）。
    """
    import numpy as np
    # 必须看返回码：只取 stdout 时 ffmpeg 解码失败会得到空数组，于是这条判据被记成
    # skipped（"没执行"）——而 skipped 在 F6 这类门禁里等于静默放行。解码失败是**判据
    # 无法执行的原因**，要么 fail（明确错），要么在 detail 里说清；这里按 fail 处理，
    # 因为成片音轨解不出来本身就该拦（与 preflight.py 探测 ffmpeg 的口径一致）。
    proc = subprocess.run([filmkit.FFMPEG, "-v", "error", "-i", str(out), "-vn",
                           "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                          capture_output=True)
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return dict(gate="F6", status="fail",
                    detail="音轨解码失败（ffmpeg rc=%d）：%s"
                           % (proc.returncode, (tail[-1] if tail else "无 stderr")[:160]),
                    values={"ffmpeg_rc": proc.returncode})
    a = np.frombuffer(proc.stdout, dtype=np.float32)
    if a.size < 16000:
        return dict(gate="F6", status="skipped",
                    detail="音轨短于 1 秒（%.2fs），量不出旁白/背景比" % (a.size / 16000.0),
                    values={"samples": int(a.size)})
    sr = 16000
    total = a.size / float(sr)
    chans, gaps = [], []
    prev = 0.0
    for r in tl.get("lines") or []:
        s0, s1 = int(float(r["start"]) * sr), int(float(r["end"]) * sr)
        if s1 > s0:
            chans.append(a[s0:min(s1, a.size)])
        # 间隙 = 本镜窗口里**没有旁白**的部分（lead / hold / tail），不是"相邻两句之间"：
        # 时间轴按定义首尾相接（next.shot_start == prev.shot_end），那种间隙恒为 0 秒，
        # 于是 F6 在任何正常片子上都只会 skipped——门禁等于没执行（实测全链路跑完永远 skipped）。
        for g0, g1 in ((prev, float(r.get("shot_start") or 0.0)),
                       (float(r.get("end") or 0.0), float(r.get("shot_end") or 0.0))):
            a0, a1 = int(round(max(0.0, g0) * sr)), int(round(min(total, g1) * sr))
            # 0.25s 起算：默认 lead=0.35 / tail=0.55、模板 pacing 也一样，但项目里
            # 常把 tail 调到 0.4（自检就是这样），门槛写 0.5s 会让正常的尾巴全被丢掉。
            if a1 - a0 > sr // 4:
                gaps.append(a[a0:a1])
        prev = float(r.get("shot_end") or 0.0)
    if not chans or not gaps:
        return dict(gate="F6", status="skipped",
                    detail="没有足够的旁白/间隙窗口（旁白首尾相接）", values={})
    v = _rms(np.concatenate(chans))
    g = _rms(np.concatenate(gaps))
    if v <= 1e-6:
        # 间隙静音只看分母不够：旁白与间隙全零时 g<=0 会把整轨静音误判成"背景没盖旁白"。
        return dict(gate="F6", status="fail", detail="旁白轨几乎全静音（voice_rms≈0）：没有可听旁白，谈不上旁白主导",
                    values={"voice_rms": round(v, 6), "gap_rms": round(g, 5)})
    if g <= 0:
        return dict(gate="F6", status="pass", detail="间隙区静音（背景没有盖旁白）",
                    values={"voice_rms": round(v, 5), "gap_rms": 0.0})
    db = float(20.0 * np.log10(max(v, 1e-9) / max(g, 1e-9)))
    ok = db >= VOICE_OVER_MIN_DB
    # 余量：env_gain 默认 0.12 时实测 12.1 dB（只比阈值高 0.1 dB）——这种"刚好过"的片子
    # 换个素材就翻红。默认 env_gain 已降到 0.05，这里再把余量情况写进 detail：
    # 判据不变（宁可不放宽标准），但让人看见自己离红线有多近。
    margin = db - VOICE_OVER_MIN_DB
    detail = "旁白比背景高 %.1f dB（阈值 %.0f dB）" % (db, VOICE_OVER_MIN_DB)
    if ok and margin < VOICE_OVER_MARGIN_DB:
        detail += "；余量仅 %.1f dB，建议把 audio.env_gain 再调低" % margin
    return dict(gate="F6", status="pass" if ok else "fail", detail=detail,
                values={"ratio_db": round(db, 2), "threshold": VOICE_OVER_MIN_DB,
                        "margin_db": round(margin, 2),
                        "voice_rms": round(v, 5), "gap_rms": round(g, 5)})


# ---------------------------------------------------------------- F8
def f8_source_variety(foot, work, out, tl, edl, ctx):
    """素材量够不够：按片长反算独立来源数，防止"一张图平移到底"。

    三档：
      * distinct < budget.minimum        -> fail（明显偷懒：2 张图撑 6 分钟）
      * distinct < budget.recommended    -> pass + warning（画面重复度偏高）
      * 单源连续 >= 3 镜 / 重复取景窗 > 0 -> 附在 warning 里，指出是哪一段
    逃生口：footage.json 写 licensing.allow_sparse_sources=true 才记 skipped，
    并在 detail 里写明理由——**不许默认静默放过**（这正是本次要堵的口子）。
    """
    total = float((tl or {}).get("total") or 0.0)
    if total <= 0:
        return dict(gate="F8", status="skipped", detail="没有时间轴，量不出素材密度",
                    values={})
    usage = footagekit.source_usage(edl)
    budget = footagekit.source_budget(total)
    values = {"total_sec": budget["total_sec"], "distinct": usage["distinct"],
              "shots": usage["shots"], "budget": budget,
              "max_consecutive": usage["max_consecutive"],
              "duplicate_windows": usage["duplicate_windows"],
              "per_source": usage["per_source"]}
    lic = (foot or {}).get("licensing") or {}
    if lic.get("allow_sparse_sources"):
        return dict(gate="F8", status="skipped",
                    detail="已声明允许多次复用素材（why: %s）；%d 个来源 / %.1fs（推荐 %d、下限 %d）"
                           % (str(lic.get("why") or "未写 reason")[:80], usage["distinct"],
                              budget["total_sec"], budget["recommended"], budget["minimum"]),
                    values=values)
    if usage["distinct"] < budget["minimum"]:
        return dict(gate="F8", status="fail",
                    detail="素材太少：%d 个独立来源 / %.1fs（硬下限 %d、推荐 %d）。"
                           "画面会全程是同一张图在平移——补素材，或写 licensing.allow_sparse_sources 显式豁免"
                           % (usage["distinct"], budget["total_sec"],
                              budget["minimum"], budget["recommended"]),
                    values=values)
    notes = []
    if usage["distinct"] < budget["recommended"]:
        notes.append("低于推荐密度 %d（建议再补 %d 个来源）"
                     % (budget["recommended"], budget["recommended"] - usage["distinct"]))
    if usage["max_consecutive"] >= 3:
        notes.append("有素材连续用了 %d 镜（同一段画面停留过久）" % usage["max_consecutive"])
    if usage["duplicate_windows"] > 0:
        notes.append("%d 处取景窗重复（同源 at 相差 <0.5s）" % usage["duplicate_windows"])
    if notes:
        return dict(gate="F8", status="pass",
                    detail="%d 个来源 / %.1fs（推荐 %d、下限 %d）；%s"
                           % (usage["distinct"], budget["total_sec"],
                              budget["recommended"], budget["minimum"], "；".join(notes)),
                    values=values)
    return dict(gate="F8", status="pass",
                detail="%d 个来源 / %.1fs（推荐 %d、下限 %d）"
                       % (usage["distinct"], budget["total_sec"],
                          budget["recommended"], budget["minimum"]),
                values=values)

# ---------------------------------------------------------------- F7
def f7_signoff(foot, work, out, tl, edl, ctx):
    # 抽帧失败 = 联系表少了镜 = "人看过"这件事没覆盖全片。这是 fail，不是 skipped：
    # skipped 会被 --strict-qa 之外的路径当成"没执行"，而这里明明是**执行了但证据不全**。
    snap_fails = list(ctx.get("snap_fails") or [])
    if snap_fails:
        return dict(gate="F7", status="fail",
                    detail="联系表有 %d 镜抽帧失败（签核证据不全）：%s"
                           % (len(snap_fails), "；".join(snap_fails[:3])),
                    values={"snap_fails": snap_fails[:10]})
    sheet = ctx.get("contact_sheet")
    if not sheet or not Path(sheet).exists():
        if ctx.get("shots_expected"):
            return dict(gate="F7", status="fail",
                        detail="联系表没有生成（%d 镜全部抽帧失败），签核证据缺失"
                               % int(ctx["shots_expected"]), values={})
        return dict(gate="F7", status="skipped", detail="联系表还没生成", values={})
    fp = _fingerprint(foot, edl)
    so = Path(work) / "footage-signoff.json"
    if not so.exists():
        return dict(gate="F7", status="skipped",
                    detail="未签核（看过 %s 后写 work/footage-signoff.json）"
                           % Path(sheet).name,
                    values={"fingerprint": fp, "contact_sheet": str(sheet),
                            "contact_sheet_pages": _sheet_pages(sheet)})
    try:
        d = json.loads(so.read_text(encoding="utf-8"))
    except ValueError:
        return dict(gate="F7", status="fail", detail="签核文件不是合法 JSON", values={})
    if str(d.get("fingerprint") or "") != fp:
        return dict(gate="F7", status="skipped",
                    detail="内容已变（指纹 %s != 签核时 %s），旧签核失效，需重新看片"
                           % (fp, d.get("fingerprint")), values={"fingerprint": fp})
    if d.get("verdict") != "approved":
        return dict(gate="F7", status="fail", detail="签核结论是 %r" % d.get("verdict"),
                    values={"fingerprint": fp})
    return dict(gate="F7", status="pass",
                detail="已签核（%s，%s）" % (d.get("by") or "user", d.get("note") or ""),
                values={"fingerprint": fp})


# ---------------------------------------------------------------- F9
def f9_subtitle_fit(foot, work, out, tl, edl, ctx):
    """字幕排版门禁：每行像素宽不超安全宽、行数按 Style 卡上限、不越底边。

    为什么要它：素材线的字幕走 ASS 烧录（libass），**不是** PIL 的 draw_subtitle，
    所以 filmkit.qa_text_safe 管不到它；而 ASS 头是 WrapStyle:2（不自动折行），
    一句长旁白会直接横穿画面。实测 DEMO 二/三 29 句里有一半超宽，撞上叠加层，
    而当时 F1..F8 全部 pass（F9 就是为了补上这个渲染分支才加的）。
    """
    try:
        ass_path = Path(work) / "sub.ass"
    except Exception:                                          # noqa: BLE001
        ass_path = None
    if ass_path is None or not ass_path.exists():
        return dict(gate="F9", status="skipped",
                    detail="没有 work/sub.ass（字幕还没烧或不是 ASS 路线），本片没查")
    video = foot.get("video") or {}
    w = int(video.get("width") or 1920)
    h = int(video.get("height") or 1080)
    subcfg = foot.get("subtitle") or {}
    size = int(subcfg.get("size", 46))
    ml = int(subcfg.get("margin_l", 110))
    mr = int(subcfg.get("margin_r", 110))
    # 与写入端（write_ass）同一把尺子：那边 max_w = max(240, w - ml - mr)。
    # 只写 w-ml-mr 的话，边距很大时写入端按 240 折行、门禁按更小宽度量，会把每条都判超宽。
    max_w = max(240, w - ml - mr)
    try:
        import filmkit as _K
        tw = _K.text_w
        _fam = (subcfg.get("family") or "sans")
        # 字号必须从 **ASS 文件里的 Style 段**读，不能从 footage.json 的 subtitle.size 读。
        # 写端为了放下长句会**降字号**（实测 Main 从 44 降到 40），Style 里写的是降后的字号；
        # 若门禁按 44 量，就会把每一行都判成超宽（实测连报 18 行）。
        _styles, _margins = {}, {}
        # 列号从 Format 行读，不写死下标：Fontname 里带逗号、或写入端调整列序时，
        # 死下标会把 MarginV 读成别的字段（门禁按错的值判"越底边"）。
        _cols = {"Name": 0, "Fontsize": 2, "MarginV": 21}
        for _ln in ass_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if _ln.startswith("Format:") and "," in _ln:
                _fmt = [x.strip() for x in _ln[len("Format:"):].split(",")]
                _cols = {name: i for i, name in enumerate(_fmt)}
                continue
            if _ln.startswith("Style:") and "," in _ln:
                _p = _ln.split(",")
                try:
                    _col_name, _col_size = _cols["Name"], _cols["Fontsize"]
                    _col_mv = _cols.get("MarginV", 21)
                    _name = _p[_col_name].split()[-1]
                    _styles[_name] = int(_p[_col_size])
                    _margins[_name] = int(_p[_col_mv]) if len(_p) > _col_mv else 0
                except (IndexError, ValueError, KeyError):
                    pass
        if not _styles:
            _styles = {"Main": size, "Note": int(subcfg.get("note_size", max(24, int(size * 0.62))))}
            _mv = int(subcfg.get("margin_v", 38))
            _margins = {"Main": _mv, "Note": _mv}
        fonts = {k: _K.font(v, "reg", _fam) for k, v in _styles.items()}
        max_w = max(240, int(w) - ml - mr)
    except Exception:                                          # noqa: BLE001
        return dict(gate="F9", status="skipped",
                    detail="没有 filmkit（量不了像素宽），本片没查")
    bad_w, bad_rows, bad_bottom = [], [], []
    rows = 0
    for line in ass_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line.split(",", 9)
        if len(parts) < 10:
            continue
        txt = parts[9].replace("\\N", "\n").replace("\\n", "\n")
        rows += 1
        segs = [x for x in txt.split("\n") if x.strip()]
        _style = (parts[3] or "Main").strip()
        # 行数上限按 Style 分：Main 2 行、Note（出处卡）3 行。写入端 write_ass 就是
        # 这么折的（多来源版权说明 ≥164 字必然 3 行），门禁一律按 2 行会把**合法**
        # 的出处卡判 fail —— 两处共用 footageedit.MAX_LINES_BY_STYLE 这一个常量。
        _max_lines = footageedit.MAX_LINES_BY_STYLE.get(
            _style, footageedit.MAX_LINES_BY_STYLE["Main"])
        if len(segs) > _max_lines:
            bad_rows.append((parts[1], len(segs), _max_lines, txt[:18]))
        _font = fonts.get(_style) or fonts["Main"]
        for seg in segs:
            wpx = tw(seg, _font)
            if wpx > max_w:
                bad_w.append((parts[1], int(wpx), max_w, seg[:18]))
        # 竖直方向：Alignment=2（底部居中）+ MarginV，行数一多就往上长；长到画布外就是出画。
        # Style 里没有行距字段，按 ASS 实践用 1.2*字号 估每行高度，只拦明显越界的情况。
        _size = _styles.get(_style) or _styles.get("Main") or size
        _mv = int(_margins.get(_style, 0))
        if segs and _mv + len(segs) * _size * 1.2 > h:
            bad_bottom.append((parts[1], _mv, len(segs), _size))
    if not rows:
        return dict(gate="F9", status="skipped", detail="sub.ass 里没有字幕行")
    if bad_w or bad_rows or bad_bottom:
        det = []
        if bad_w:
            det.append("%d 行超宽（最宽 %dpx > %dpx）：%s"
                       % (len(bad_w), max(b[1] for b in bad_w), max_w,
                          "；".join("%s %r" % (b[0], b[3]) for b in bad_w[:3])))
        if bad_rows:
            det.append("%d 条超过上限行数（Main≤%d / Note≤%d）：%s"
                       % (len(bad_rows), footageedit.MAX_LINES_BY_STYLE["Main"],
                          footageedit.MAX_LINES_BY_STYLE["Note"],
                          "；".join("%s=%d行>上限%d" % (b[0], b[1], b[2]) for b in bad_rows[:3])))
        if bad_bottom:
            det.append("%d 条越出底边（MarginV %d + %d 行 x %dpx > 画布 %dpx）：%s"
                       % (len(bad_bottom), bad_bottom[0][1], bad_bottom[0][2],
                          bad_bottom[0][3], h,
                          "；".join(b[0] for b in bad_bottom[:3])))
        return dict(gate="F9", status="fail", detail="；".join(det),
                    values={"too_wide": len(bad_w), "too_many_rows": len(bad_rows),
                            "too_low": len(bad_bottom), "max_w_px": max_w,
                            "canvas_h": h})
    return dict(gate="F9", status="pass",
                detail="%d 条字幕：每行 <= %dpx、行数 <= Main %d / Note %d、未越底边"
                       "（写入端 write_ass 全局选字号后折行）"
                       % (rows, max_w, footageedit.MAX_LINES_BY_STYLE["Main"],
                          footageedit.MAX_LINES_BY_STYLE["Note"]),
                values={"rows": rows, "max_w_px": max_w, "canvas_h": h,
                        "max_lines_by_style": dict(footageedit.MAX_LINES_BY_STYLE)})


GATES = [f1_edl, f2_subtitle_bleed, f3_watermark, f4_av_equal,
         f5_provenance, f6_voice_dominance, f7_signoff, f8_source_variety,
         f9_subtitle_fit]


# ---------------------------------------------------------------- 联系表（F7 证据）
_LAST_SHEET_ROWS_PER_PAGE = 0


def make_contact_sheet(out, edl, tl, path, cols=4, thumb=480, fails=None):
    """逐镜抽一帧拼联系表。这是 F7 的唯一证据，也是"人看过"的凭据。

    单镜抽帧失败**不能静默跳过**：联系表少一张图，F7 的"人看过"就少了一镜，
    而报告里看不出任何痕迹。抽帧失败记进 fails 列表（由调用方写进 F7 detail），
    全部失败时返回 None（调用方按 fail 处理）。
    """
    from PIL import Image, ImageDraw
    rows_by_id = {r["id"]: r for r in (tl or {}).get("lines") or []}
    path = Path(path)
    tiles = []
    for i, s in enumerate((edl or {}).get("shots") or []):
        r = rows_by_id.get(s["id"]) or {}
        t = float(r.get("shot_start") or 0.0) + min(1.2, max(0.0, float(s["len"]) * 0.35))
        png = path.with_name("_frame_%02d.png" % i)
        png.parent.mkdir(parents=True, exist_ok=True)
        try:
            filmkit.snap(str(out), t, str(png))
        except Exception as e:                                  # noqa: BLE001
            # 抽帧失败是「证据缺失」，不是「本镜没问题」：记下来，F7 会把它报成 fail。
            if fails is not None:
                fails.append("%s@%.2fs: %s" % (s.get("id"), t, e))
            continue
        tiles.append((png, "%s  %.1fs" % (s["id"], float(s["at"]))))
    if not tiles:
        return None
    im0 = Image.open(tiles[0][0])
    tw = int(thumb)
    th = max(2, int(round(tw * im0.height / float(im0.width))))
    rows = (len(tiles) + cols - 1) // cols
    bar = 26
    sheet = Image.new("RGB", (cols * tw, rows * (th + bar)), (10, 11, 13))
    dr = ImageDraw.Draw(sheet)
    for i, (png, label) in enumerate(tiles):
        im = Image.open(png).convert("RGB").resize((tw, th), Image.LANCZOS)
        x, y = (i % cols) * tw, (i // cols) * (th + bar)
        sheet.paste(im, (x, y))
        dr.text((x + 8, y + th + 5), label, fill=(230, 230, 230))
    path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(str(path))
    for png, _ in tiles:
        try:
            png.unlink()
        except OSError:
            pass
    # 超高分页：178 镜 / 4 列 / 480px = 1920x13320，单张图人眼和看图工具都读不动
    # （看图工具会自动降采样成 1555 宽，字幕彻底看不清；2026-11 实测只能手工用 PIL 切条）。
    # 超过 MAX_SHEET_H 就另存 footage-sheet-0.png / -1.png …，原图保留（兼容既有流程）。
    MAX_SHEET_H = 5000
    global _LAST_SHEET_ROWS_PER_PAGE
    _LAST_SHEET_ROWS_PER_PAGE = 0
    if sheet.height > MAX_SHEET_H and rows > 1:
        per = max(1, MAX_SHEET_H // (th + bar))
        _LAST_SHEET_ROWS_PER_PAGE = per
        for i in range(0, rows, per):
            r0 = i
            r1 = min(rows, i + per)
            page = sheet.crop((0, r0 * (th + bar), sheet.width, r1 * (th + bar)))
            page.save(str(path.with_name("footage-sheet-%d.png" % (i // per))))
    return str(path)


def _sheet_pages(path):
    """列出联系表分页（没有分页就返回空列表）。"""
    p = Path(str(path))
    if not p.exists():
        return []
    return sorted(str(x) for x in p.parent.glob("footage-sheet-*.png"))


# ---------------------------------------------------------------- 报告
def write_report(out, results, extra, ctx):
    """写人读的 QC 报告（每次完整重写：报告是快照，不做增量）。"""
    tick = chr(96)
    md = ["# 素材剪辑交付报告（footage 线）", ""]
    md.append("- 运行编号：%s" % ctx.get("run_id"))
    md.append("- 成片：%s" % out)
    md.append("- 契约指纹：%s" % ctx.get("fingerprint"))
    md.append("- 生成时间：%s" % footagekit._now())
    md.append("")
    md.append("## 门禁")
    md.append("")
    md.append("| 门禁 | 结论 | 实测值 |")
    md.append("|---|---|---|")
    for r in results:
        md.append("| %s | **%s** | %s |" % (r["gate"], r["status"], r["detail"]))
    md.append("")
    n_pass = sum(1 for r in results if r["status"] == "pass")
    n_fail = sum(1 for r in results if r["status"] == "fail")
    n_skip = sum(1 for r in results if r["status"] == "skipped")
    md.append("**PASS %d / FAIL %d / SKIPPED %d**（skipped 不等于通过）"
              % (n_pass, n_fail, n_skip))
    md.append("")
    deep = (ctx or {}).get("deep")
    if isinstance(deep, dict):
        # 深检结论写进报告：它不参与 F1..F9 的判定（那是内容级硬判据），
        # 但"闪烁/空窗/同步查了什么、结论如何"必须在交付证据里。
        md.append("## 帧级深检（qa_frames）")
        md.append("")
        md.append("- 结论：**%s**" % ("PASS" if deep.get("ok") else "FAIL"))
        if deep.get("summary"):
            md.append("- 摘要：%s" % deep["summary"])
        if deep.get("error"):
            md.append("- 错误：%s" % deep["error"])
        if deep.get("report"):
            md.append("- 原始报告：%s" % deep["report"])
        for err in (deep.get("errors") or [])[:5]:
            md.append("  - %s" % err)
        md.append("")
    if extra:
        md.append("## 通用质检")
        md.append("")
        for k in ("duration", "bitrate", "loudness", "errors", "warnings",
                  "qa_report_error"):
            if k in extra:
                md.append("- %s：%s" % (k, extra[k]))
        md.append("")
    md.append("## 人工签核")
    md.append("")
    md.append("联系表：%s" % ctx.get("contact_sheet"))
    pages = _sheet_pages(ctx.get("contact_sheet"))
    if pages:
        md.append("")
        md.append("联系表分页（原图过高，按 %d 镜/页切开，逐页看更容易；本次 %d 页）："
                  % (ctx.get("sheet_rows_per_page") or 0, len(pages)))
        for pg in pages:
            md.append("- %s" % Path(pg).name)
    md.append("")
    md.append("看过联系表（逐镜画面 + 台词）后，写 " + tick + "work/footage-signoff.json"
              + tick + "：")
    md.append("")
    md.append(tick * 3 + "json")
    md.append('{"fingerprint": "%s", "verdict": "approved", "by": "user", "note": "看过了"}'
              % ctx.get("fingerprint"))
    md.append(tick * 3)
    md.append("")
    p = Path(out).parent / "QC-REPORT-footage.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(md), encoding="utf-8")
    return str(p)


def run_all(foot, work, out, tl, edl, strict=False, deep=None):
    """跑 F1..F9 + 通用质检，写 work/footage-gates.json 与 out/QC-REPORT-footage.md。

    deep：帧级深检（qa_frames 的 {ok, summary, errors, report}）。以前 st_qa 是先
    run_all 落盘、再把 deep 塞进 stderr 的返回值里 —— gates 与报告里永远没有它，
    --strict-qa 也不判它（深检报 error 仍然 exit 0）。现在深检先算、再随 run_all 一起
    落盘：报告有结论、gates 有原始数据、strict 有判据。
    """
    work = Path(work)
    out = Path(out)
    run_id = "f%s" % footagekit._now().replace("-", "").replace(":", "")
    fp = _fingerprint(foot, edl)
    times = []
    rows = {r["id"]: r for r in (tl or {}).get("lines") or []}
    for s in (edl or {}).get("shots") or []:
        r = rows.get(s["id"]) or {}
        base = float(r.get("shot_start") or 0.0)
        times.append(round(base + float(s["len"]) * 0.6, 2))
    snap_fails = []
    sheet = make_contact_sheet(out, edl, tl, work / "qa" / "footage-sheet.png",
                               fails=snap_fails)
    ctx = {"run_id": run_id, "fingerprint": fp, "sample_times": times,
           "contact_sheet": sheet, "snap_fails": snap_fails,
           "sheet_rows_per_page": _LAST_SHEET_ROWS_PER_PAGE,
           "shots_expected": len((edl or {}).get("shots") or []),
           "deep": deep}
    results = []
    for fn in GATES:
        gate_id = fn.__name__.split("_")[0].upper()
        try:
            r = fn(foot, work, out, tl, edl, ctx)
        except (Exception, SystemExit) as e:   # noqa: BLE001 —— 门禁自己崩了也算 fail，
            # 不许静默跳过。这里必须连 SystemExit 一起接：门禁内部调 probe_file 之类
            # 的辅助函数时会 raise SystemExit，它不继承 Exception，漏接就等于整个 qa
            # 进程直接退出、gates.json 与 QC 报告一个字都写不出来（实测）。
            r = dict(gate=gate_id, status="fail",
                     detail="门禁执行异常：%s" % e, values={})
        results.append(r)
        log("  [%s] %-8s %s" % (r["gate"], r["status"], r["detail"]))
    extra = {}
    try:
        q = filmkit.qa_report(str(out), expected_subtitles=None,
                              notes={"srt": str(work / "sub.srt")})
        extra["errors"] = q.get("errors") or []
        extra["warnings"] = q.get("warnings") or []
        extra["loudness"] = q.get("loudness") or {}
        pr = (q.get("probe") or {}).get("format") or {}
        extra["duration"] = pr.get("duration")
        extra["bitrate"] = pr.get("bit_rate")
    except Exception as e:          # noqa: BLE001
        extra["qa_report_error"] = str(e)
    payload = {"schema": 1, "run_id": run_id, "out": str(out), "fingerprint": fp,
               "gates": results, "general": extra, "contact_sheet": sheet,
               # deep 一定要进机器可读的 gates：只打 stderr 的结论无法被交付审计引用。
               "deep": deep}
    (work / "footage-gates.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    rep = write_report(out, results, extra, ctx)
    n_fail = sum(1 for r in results if r["status"] == "fail")
    n_skip = sum(1 for r in results if r["status"] == "skipped")
    log("  QC 报告 -> %s（FAIL %d / SKIPPED %d）" % (rep, n_fail, n_skip))
    # 深检的 ok=False 也要进 strict：深检"跑了但有 error"和"没跑"是两件事，
    # 以前只把结论打到 stderr，--strict-qa 对深检完全不设防（闪烁/空窗能随成片交付）。
    deep_bad = isinstance(deep, dict) and not deep.get("ok", True)
    # 通用质检（filmkit.qa_report）的 errors：错尺寸/错帧率/响度超限等不是 F1..F9 的附加信息，
    # 以前只抄进报告，--strict-qa 完全不看它们，坏成片照样返回 0。qa_report 自身抛错同理。
    general_errors = [str(x) for x in (extra.get("errors") or [])]
    qa_report_error = str(extra.get("qa_report_error") or "").strip()
    if strict and (n_fail or n_skip or deep_bad or general_errors or qa_report_error):
        parts = []
        if n_fail:
            parts.append("fail %d 项" % n_fail)
        if n_skip:
            parts.append("skipped %d 项" % n_skip)
        if deep_bad:
            parts.append("帧级深检未通过（%s）"
                         % (deep.get("error") or deep.get("summary") or "ok=False")[:120])
        if general_errors:
            parts.append("通用质检 error %d 项（%s）" % (len(general_errors), "；".join(general_errors[:3])[:160]))
        if qa_report_error:
            parts.append("通用质检执行失败（%s）" % qa_report_error[:120])
        raise SystemExit("素材线门禁 %s（--strict-qa：skipped、深检与通用质检失败也算失败）"
                         % " / ".join(parts))
    return payload
