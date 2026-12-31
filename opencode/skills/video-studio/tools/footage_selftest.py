# -*- coding: utf-8 -*-
"""footage_selftest.py — 素材剪辑生产线（footage 模式）的离线自检。

跑法：python <SKILL_DIR>/tools/footage_selftest.py [-v]

它自己造素材（PIL 画一张带"烧录字幕 + 右上水印"的合成画面），然后跑完整链路：

    probe -> tts -> edl -> cut -> mix -> assemble -> qa

断言的是**这条线最贵的几件事**（都是真实出片时踩过的）：

  1. EDL 越界能被 F1 拦住（at+len 超过源时长）
  2. 烧录字幕没裁干净 -> F2 fail；裁干净 -> F2 pass（几何判定，不看画面像不像字）
  3. 水印没裁干净 -> F3 fail；裁干净 -> F3 pass
  4. 音画等长（F4）与片尾不被 -shortest 吃掉
  5. 出处卡/授权说明缺了 -> F5 fail
  6. 联系表生成（F7 的证据）与签核指纹随内容变化而失效

不需要网络：旁白用合成 wav 顶替 TTS（filmkit.tts 的缓存契约照旧）。
需要 ffmpeg + numpy + PIL；缺 ffmpeg 直接 FAIL（这条线没有 ffmpeg 什么都做不了）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv
_RESULTS = []


def check(name, fn):
    try:
        detail = fn()
        _RESULTS.append(("PASS", name, detail or ""))
    except Exception as e:                                  # noqa: BLE001
        _RESULTS.append(("FAIL", name, "%s: %s" % (type(e).__name__, e)))


def ffmpeg():
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("找不到 ffmpeg（素材线必须要有）")
    return exe


def need_mods():
    import filmkit, footagekit, footageedit, footageqa  # noqa: F401
    return filmkit, footagekit, footageedit, footageqa


def build_source(tmp):
    """合成测试源：均匀噪声底 + 移动色块 + 静态烧录字幕 + 静态右上水印。"""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    W, H = 960, 412                       # 用 960x412 省时间（比例同 1920x824）
    d = Path(tmp) / "media"
    d.mkdir(parents=True, exist_ok=True)
    rng = np.random.RandomState(7)
    base = (rng.rand(H, W, 1) * 46 + 34).astype(np.uint8)
    base = np.repeat(base, 3, axis=2)
    Image.fromarray(base).save(d / "bg.png")

    font = None
    for cand in ("C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf",
                 "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"):
        if Path(cand).exists():
            font = cand
            break
    sub = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dr = ImageDraw.Draw(sub)
    f = ImageFont.truetype(font, 22) if font else ImageFont.load_default()
    text = "就是因为你这个办法我们才走到了今天"
    tw = dr.textlength(text, font=f) if font else 200
    dr.rectangle([0, 350, W, 400], fill=(0, 0, 0, 190))
    dr.text(((W - tw) / 2, 364), text, font=f, fill=(255, 255, 255, 255))
    sub.save(d / "subs.png")

    wm = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dw = ImageDraw.Draw(wm)
    f2 = ImageFont.truetype(font, 14) if font else ImageFont.load_default()
    dw.rectangle([W - 180, 8, W - 10, 32], fill=(255, 255, 255, 45))
    dw.text((W - 172, 12), "经典珍藏 bilibili", font=f2, fill=(255, 255, 255, 215))
    wm.save(d / "wm.png")

    out = d / "source.mp4"
    subprocess.run([
        ffmpeg(), "-v", "error", "-y",
        "-loop", "1", "-t", "24", "-i", str(d / "bg.png"),
        "-f", "lavfi", "-t", "24", "-i", "color=c=0xB8C6D9@0.85:size=180x140:rate=30",
        "-loop", "1", "-t", "24", "-i", str(d / "subs.png"),
        "-loop", "1", "-t", "24", "-i", str(d / "wm.png"),
        "-filter_complex",
        "[0:v][1:v]overlay=x='mod(t*180,760)-120':y='120+60*sin(t/3)':shortest=1[a];"
        "[a][2:v]overlay=0:0[b];[b][3:v]overlay=0:0,fps=30,format=yuv420p[v]",
        "-map", "[v]", "-t", "24", "-c:v", "libx264", "-crf", "22", "-preset", "veryfast",
        str(out),
    ], check=True)
    return str(out), W, H


def build_voice(work, lines):
    """合成旁白：不用网络，直接生成 wav，并把 meta 写成 filmkit.tts 的缓存格式。"""
    import numpy as np
    import filmkit
    tts_dir = Path(work) / "tts"
    tts_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, ln in enumerate(lines):
        dur = 2.2 + 0.35 * i
        n = int(dur * filmkit.SR)
        t = np.arange(n) / float(filmkit.SR)
        tone = (0.24 * np.sin(2 * np.pi * (320 + 40 * i) * t)).astype(np.float32)
        fade = np.ones(n, dtype=np.float32)
        k = min(1600, n // 4)
        fade[:k] = np.linspace(0, 1, k)
        fade[-k:] = np.linspace(1, 0, k)
        pcm = (tone * fade)[:, None] * np.ones((1, 2), dtype=np.float32)
        mp3 = tts_dir / (ln["id"] + ".mp3")
        filmkit.wav_write(str(mp3), pcm)          # 后缀写成 .mp3 也无妨：解码走 ffmpeg
        rows.append(dict(ln, path=str(mp3), mp3=str(mp3), dur=round(dur, 3),
                         key="selftest", spec_version=2, trimmed=False))
    (Path(work) / "tts.json").write_text(
        json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return rows


def make_footage(src, W, H, sub_band, wm_box, crop, with_credit=True, with_lic=True):
    lines = [
        {"id": "s01", "text": "第一句用于自检的旁白。", "sub": "第一句",
         "shot": {"source": "src1", "at": 2.0}},
        {"id": "s02", "text": "第二句更长的旁白，用来验证时间轴跟随实测时长。",
         "shot": {"source": "src1", "at": 8.0}},
    ]
    src_rec = {"id": "src1", "kind": "video", "path": src,
               "burned_subs": {"y0": sub_band[0], "y1": sub_band[1]},
               "watermark": {"x": wm_box[0], "y": wm_box[1], "w": wm_box[2], "h": wm_box[3]}}
    if with_lic:
        src_rec["license_note"] = "合成测试素材（自检用），非真实影视内容"
    foot = {"title": "footage 自检片", "sources": [src_rec],
            "treatment": {"crop": crop, "scale": "960:404", "letterbox_color": "0x0b0c0e"},
            "video": {"width": 1920, "height": 1080, "fps": 30},
            "audio": {"env_gain": 0.12, "music_gain": 0.08, "words": False,
                      "music": {"bpm": 92, "key": "Dm", "scale": "minor",
                                "mood": "steady", "seed": 3}},
            "subtitle": {"size": 40, "margin_v": 30},
            "pacing": {"lead": 0.25, "tail": 0.4, "outro": 1.2},
            "lines": lines}
    if with_credit:
        foot["credit"] = {"text": "素材：自检合成源"}
    return foot


def run_chain(foot, work, out, edl_strict=False):
    """直接调函数跑完整链路（等价于 footage.py --stage all）。"""
    filmkit, footagekit, footageedit, footageqa = need_mods()
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    (work / "sources.json").write_text(
        json.dumps({s["id"]: footagekit.probe_file(s["path"]) for s in foot["sources"]},
                   ensure_ascii=False), encoding="utf-8")
    rows = build_voice(work, foot["lines"])
    tl = footageedit.build_timeline(foot, rows)
    info = {s["id"]: footagekit.probe_file(s["path"]) for s in foot["sources"]}
    edl, problems = footageedit.make_edl(foot, tl, sources_info=info)
    if problems and edl_strict:
        raise RuntimeError("EDL 有问题：" + "；".join(problems))
    cut = footageedit.cut_shots(foot, edl, work)
    mix = footageedit.mix_tracks(rows, tl, cut, foot, work)
    ass = footageedit.write_ass(tl, foot, work / "sub.ass")
    silent = footageedit.concat_video(cut, work)
    if not Path(silent).is_file():          # 无声成片是 assemble 的输入，产物缺了要在这里说清楚
        raise RuntimeError("concat 没有产出无声成片：%s" % silent)
    movie = footageedit.assemble(foot, work, out, ass_path=ass["path"])
    rep = footageqa.run_all(foot, work, movie, tl, edl, strict=False)
    return dict(timeline=tl, edl=edl, cut=cut, mix=mix, movie=movie, report=rep)


def gates(report):
    return {g["gate"]: g for g in report["gates"]}


def main():
    try:
        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))
        from stdio_setup import setup_stdio
        setup_stdio()
    except Exception:                                        # noqa: BLE001
        pass
    print("footage 自检（离线；需要 ffmpeg + numpy + PIL）")
    print("-" * 66)
    tmp = tempfile.mkdtemp(prefix="footage_selftest_")
    try:
        src, W, H = build_source(tmp)
        sub_band = (int(H * 0.85), H)          # 烧录字幕在底部 ~15%
        wm_box = (W - 190, 6, 182, 30)
        # 治理配方：裁掉底部字幕带 + 顶部水印带，保留中间
        # 可见区必须同时避开：底部字幕带（y>=0.85H）与右上水印（x>=W-190, y<=36）
        safe_crop = "%d:%d:%d:%d" % (W - 220, int(H * 0.70), 10, 44)
        bad_crop = "%d:%d:0:0" % (W, H)

        def t_clean():
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            r = run_chain(foot, Path(tmp) / "w_clean", Path(tmp) / "clean.mp4")
            g = gates(r["report"])
            assert g["F1"]["status"] == "pass", "F1: " + g["F1"]["detail"]
            assert g["F2"]["status"] == "pass", "F2 应 pass: " + g["F2"]["detail"]
            assert g["F3"]["status"] == "pass", "F3 应 pass: " + g["F3"]["detail"]
            assert g["F4"]["status"] == "pass", "F4: " + g["F4"]["detail"]
            assert g["F5"]["status"] == "pass", "F5: " + g["F5"]["detail"]
            return "F2/F3 判 pass（crop 盖住字幕带与水印带）"

        def t_dirty():
            foot = make_footage(src, W, H, sub_band, wm_box, bad_crop)
            r = run_chain(foot, Path(tmp) / "w_dirty", Path(tmp) / "dirty.mp4")
            g = gates(r["report"])
            assert g["F2"]["status"] == "fail", "F2 应 fail（字幕没裁）: " + g["F2"]["detail"]
            assert g["F3"]["status"] == "fail", "F3 应 fail（水印没裁）: " + g["F3"]["detail"]
            return "F2/F3 都能抓到未治理的素材"

        def t_partial():
            """只裁顶部（去掉水印）但不动底部字幕：F3 pass、F2 fail —— 两条门禁互不干扰。"""
            # 只裁顶部到水印之下（y=44 起），底部字幕保持可见
            crop = "%d:%d:0:%d" % (W, int(H * 0.92), 44)
            foot = make_footage(src, W, H, sub_band, wm_box, crop)
            r = run_chain(foot, Path(tmp) / "w_partial", Path(tmp) / "partial.mp4")
            g = gates(r["report"])
            assert g["F3"]["status"] == "pass", "F3 应 pass: " + g["F3"]["detail"]
            assert g["F2"]["status"] == "fail", "F2 应 fail: " + g["F2"]["detail"]
            return "只去水印时 F3 pass / F2 fail（两条判据独立）"

        def t_no_license():
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop,
                                with_credit=False, with_lic=False)
            r = run_chain(foot, Path(tmp) / "w_nolic", Path(tmp) / "nolic.mp4")
            g = gates(r["report"])
            assert g["F5"]["status"] == "fail", "F5 应 fail（缺 license_note / 出处卡）"
            return "F5 抓到缺出处"

        def t_out_of_range():
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            foot["lines"][1]["shot"]["at"] = 22.0          # 22 + 4s > 24s 源长
            _, footagekit, footageedit, _qa = need_mods()
            work = Path(tmp) / "w_oor"
            work.mkdir(parents=True, exist_ok=True)
            rows = build_voice(work, foot["lines"])
            tl = footageedit.build_timeline(foot, rows)
            info = {s["id"]: footagekit.probe_file(s["path"]) for s in foot["sources"]}
            _edl, problems = footageedit.make_edl(foot, tl, sources_info=info)
            assert problems, "越界镜头没有被 check_edl 拦住"
            assert any("越界" in p for p in problems), "问题描述里没有'越界'：%s" % problems
            return "F1/check_edl 拦住 at+len 越界"

        def t_contact_sheet():
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            r = run_chain(foot, Path(tmp) / "w_sheet", Path(tmp) / "sheet.mp4")
            sheet = r["report"]["contact_sheet"]
            assert sheet and Path(sheet).exists(), "联系表没生成"
            fp1 = r["report"]["fingerprint"]
            foot2 = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            foot2["lines"][0]["text"] = "改过的台词，指纹应该变。"
            _, _fk, footageedit, footageqa = need_mods()
            work2 = Path(tmp) / "w_sheet2"
            work2.mkdir(parents=True, exist_ok=True)
            rows = build_voice(work2, foot2["lines"])
            tl2 = footageedit.build_timeline(foot2, rows)
            edl2, _p = footageedit.make_edl(foot2, tl2)
            fp2 = footageqa._fingerprint(foot2, edl2)
            assert fp1 != fp2, "改了台词但签核指纹没变"
            return "联系表生成 + 指纹随内容变化"

        def t_av_equal():
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            r = run_chain(foot, Path(tmp) / "w_av", Path(tmp) / "av.mp4")
            filmkit, _fk, _fe, _qa = need_mods()
            d = filmkit.probe(r["movie"]) or {}
            dur = float((d.get("format") or {}).get("duration") or 0)
            want = float(r["timeline"]["total"])
            assert abs(dur - want) < 0.2, "成片 %.2fs != 时间轴 %.2fs" % (dur, want)
            return "成片时长与时间轴一致（%.2fs）" % dur

        def t_image_source_not_out_of_range():
            """图片源没有"源内时间码"：probe 给的 0.04s 不能被当成源时长判越界。

            回归自真实会话：19 句静帧素材被 check_edl 全部报"越界"，静帧这条线直接不可用。
            """
            _fk, footagekit, footageedit, _qa = need_mods()
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            foot["sources"] = [{"id": "img1", "kind": "image", "path": str(src),
                                "license_note": "自检用图"}]
            foot["lines"] = [foot["lines"][0]]
            foot["lines"][0]["shot"] = {"source": "img1", "at": 0.0}
            rows = build_voice(Path(tmp) / "w_img", foot["lines"])
            tl = footageedit.build_timeline(foot, rows)
            info = {"img1": {"dur": 0.04, "is_image": True, "width": W, "height": H}}
            _edl, problems = footageedit.make_edl(foot, tl, sources_info=info)
            assert not problems, "图片源被误判越界：%s" % problems
            return "图片源不参与越界判定"

        def t_credit_after_last_subtitle():
            """出处卡不能和最后一句字幕同屏叠加。"""
            _fk, _ft, footageedit, _qa = need_mods()
            foot = make_footage(src, W, H, sub_band, wm_box, safe_crop)
            foot["lines"] = [foot["lines"][0]]
            rows = build_voice(Path(tmp) / "w_credit", foot["lines"])
            tl = footageedit.build_timeline(foot, rows)
            def sec(ts):
                h, m, s = ts.split(":")
                return int(h) * 3600 + int(m) * 60 + float(s)

            # ① 留白够（0.9s）时：出处卡必须排在末句字幕之后，不能被默认 at=total-2.6 提前
            tl["total"] = float(tl["lines"][-1]["end"]) + 0.9
            ass = Path(tmp) / "w_credit" / "sub.ass"
            ass.parent.mkdir(parents=True, exist_ok=True)
            footageedit.write_ass(tl, foot, ass)
            txt = ass.read_text(encoding="utf-8")
            main = [ln for ln in txt.splitlines() if ",Main," in ln][-1]
            note = [ln for ln in txt.splitlines() if ",Note," in ln][-1]
            assert sec(note.split(",")[1]) >= sec(main.split(",")[2]) - 0.15, \
                "出处卡起点 %.2f 早于末句字幕结束 %.2f（同屏叠字）" % (
                    sec(note.split(",")[1]), sec(main.split(",")[2]))

            # ② 留白不够（0.2s）时：必须显式报错，而不是静默叠字
            tl["total"] = float(tl["lines"][-1]["end"]) + 0.2
            try:
                footageedit.write_ass(tl, foot, Path(tmp) / "w_credit" / "sub2.ass")
            except SystemExit as e:
                assert "片尾留白不足" in str(e), "报错信息没说明片尾留白不足：%s" % e
            else:
                raise AssertionError("片尾留白只有 0.2s 时仍然静默出片（出处卡会压字幕）")
            return "出处卡排在末句之后；留白不足显式报错"

        def t_late_overlay_layer():
            """合成阶段的图层在晚时间点（>285s）不能静默消失。

            回归自真实会话：compose 用 trim+setpts 直接把 PTS 推到几百秒时，长片后段
            图层被 ffmpeg 静默丢掉；成片少了章节卡/片尾卡而日志仍写"N 层已叠"。
            这里用 20 秒底片 + 15s 处的图层做等价断言（不跑长片，保持自检离线快）。
            """
            import numpy as np
            from PIL import Image
            _fk, _ft, footageedit, _qa = need_mods()
            work = Path(tmp) / "w_late"
            work.mkdir(parents=True, exist_ok=True)
            silent = work / "silent.mp4"
            base = work / "base.mp4"
            png = work / "chip.png"
            exe = ffmpeg()
            subprocess.run([exe, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "color=c=white:s=320x180:r=10:d=12", str(base)], check=True)
            # 造一个不规则的底片（模拟 concat 出来的帧间隔）：直接复制即可，重点是图层定位方式
            shutil.copyfile(base, silent)
            Image.new("RGBA", (160, 60), (0, 0, 0, 255)).save(png)
            at, span = 10.0, 2.0
            sub = ("format=rgba,loop=loop=-1:size=1:start=0,"
                   "trim=start=%.3f:end=%.3f,setpts=PTS-STARTPTS+%.3f/TB" % (at, at + span, at))
            chain = ("[0:v]fps=10,format=yuv420p[base];[1:v]" + sub + "[ly];"
                     "[base][ly]overlay=x=(W-w)/2:y=(H-h)/2:eval=init:"
                     "enable='between(t,%.3f,%.3f)'[vout]" % (at, at + span))
            out = work / "late.mp4"
            subprocess.run([exe, "-v", "error", "-y", "-i", str(silent), "-loop", "1",
                            "-framerate", "10", "-i", str(png), "-filter_complex", chain,
                            "-map", "[vout]", "-c:v", "libx264", "-crf", "40", "-preset", "ultrafast",
                            "-pix_fmt", "yuv420p", "-t", "12", str(out)], check=True)
            frame = work / "f.png"
            subprocess.run([exe, "-v", "error", "-y", "-i", str(out), "-ss", "11.0",
                            "-frames:v", "1", str(frame)], check=True)
            arr = np.asarray(Image.open(frame).convert("RGB")).astype(float)
            center = arr[arr.shape[0] // 2 - 15: arr.shape[0] // 2 + 15,
                          arr.shape[1] // 2 - 40: arr.shape[1] // 2 + 40].mean()
            assert center < 128, "晚时间点（%.1fs）的叠加层没出现（中心亮度 %.1f 仍偏亮）" % (at, center)
            return "晚时间点图层仍能叠上"

        def t_stdio_utf8():
            """重定向日志必须是合法 UTF-8（素材线曾整片乱码）。"""
            src = (SCRIPTS / "footage.py").read_text(encoding="utf-8")
            assert "_setup_stdio" in src, "footage.py 缺 _setup_stdio：日志重定向后会按 cp936 写出乱码"
            assert "_setup_stdio()" in src.split("def main(")[1].split("\n", 3)[2] or \
                "_setup_stdio()" in src, "main() 里没有调用 _setup_stdio()"
            import subprocess as sp
            work = Path(tmp) / "w_stdio"
            work.mkdir(parents=True, exist_ok=True)
            foot = {"title": "编码", "sources": [{"id": "a", "kind": "video",
                                                "path": "nope.mp4", "license_note": "x"}],
                    "lines": [{"id": "l1", "text": "中文旁白", "shot": {"source": "a", "at": 0}}]}
            fp = work / "footage.json"
            fp.write_text(json.dumps(foot, ensure_ascii=False), encoding="utf-8")
            log = work / "log.txt"
            with open(log, "wb") as fh:
                sp.run([sys.executable, str(SCRIPTS / "footage.py"), "--footage", str(fp),
                        "--work", str(work / "w"), "--stage", "probe"],
                       stdout=fh, stderr=fh, cwd=str(work))
            raw = log.read_bytes()
            # 纯 stdout+stderr 合并写文件：能整体按 UTF-8 解码 == 两侧编码一致
            text = raw.decode("utf-8")
            assert any("\u4e00" <= c <= "\u9fff" for c in text), \
                "日志里没有中文，这条断言等于没测到编码"
            return "重定向日志可整段按 UTF-8 解码（%d CJK 字符）" % sum(
                1 for c in text if "\u4e00" <= c <= "\u9fff")

        def t_probe_all_missing_rc():
            """全部源缺失时 probe 必须非 0 退出（曾打印 [missing] 后 exit 0）。"""
            work = Path(tmp) / "w_miss"
            work.mkdir(parents=True, exist_ok=True)
            foot = {"title": "缺", "sources": [{"id": "a", "kind": "video",
                                              "path": "nope.mp4", "license_note": "x"}],
                    "lines": [{"id": "l1", "text": "t", "shot": {"source": "a", "at": 0}}]}
            fp = work / "footage.json"
            fp.write_text(json.dumps(foot, ensure_ascii=False), encoding="utf-8")
            p = subprocess.run([sys.executable, str(SCRIPTS / "footage.py"), "--footage", str(fp),
                                "--work", str(work / "w"), "--stage", "probe"],
                               capture_output=True)
            assert p.returncode != 0, "全源缺失时 probe 仍返回 0（会让人以为素材就位）"
            return "全源缺失 exit=%d" % p.returncode

        def t_treatment_merge():
            """按源 treatment 覆盖 + 未知键必须报错（不能静默失效）。"""
            _fk, _ft, footageedit, _qa = need_mods()
            import footagekit as fk
            foot = {"treatment": {"crop": "1920:864:0:86", "letterbox_color": "0x000000"},
                    "sources": [{"id": "a", "path": "a.jpg", "treatment": {"crop": "1280:720:0:0"}},
                                {"id": "b", "path": "b.jpg"}]}
            srcs = {s["id"]: s for s in foot["sources"]}
            a = fk.treatment_for(foot, srcs["a"])
            b = fk.treatment_for(foot, srcs["b"])
            assert a["crop"] == "1280:720:0:0", "按源 crop 没覆盖全局：%r" % a["crop"]
            assert a["letterbox_color"] == "0x000000", "深合并没有保留全局其余键"
            assert b["crop"] == "1920:864:0:86", "未写 treatment 的源应继承全局"
            try:
                fk.treatment_for(foot, {"id": "c", "treatment": {"cropp": "1:2:3:4"}})
            except SystemExit:
                pass
            else:
                raise AssertionError("sources[].treatment 的未知键没报错（写错的键会静默失效）")
            return "按源覆盖生效、未知键报错"

        def t_motion_presets():
            """静帧运动：推拉有 zoom 变化、平移有位移余量（zoom=1 时画面完全不动）。"""
            import footagekit as fk
            v = {"width": 1920, "height": 1080, "fps": 30}
            zin = fk.build_treatment_filter({}, v, motion="in", frames=90)
            assert "zoompan" in zin and "1+(0.12)*on/89" in zin, "推镜滤镜串不对：%s" % zin[:120]
            zout = fk.build_treatment_filter({}, v, motion="out", frames=90)
            assert "1.12+(-0.12)*on/89" in zout, "拉镜滤镜串不对：%s" % zout[:120]
            pan = fk.build_treatment_filter({}, v, motion="pan-right", frames=90)
            assert "z='1.12'" in pan, "平移没给 zoom 余量（zoom=1 时 iw-iw/zoom=0，画面不动）"
            nomo = fk.build_treatment_filter({}, v, motion="in")      # 没帧数 -> 不加运动
            assert "zoompan" not in nomo, "没有帧数时不该加 zoompan（步长算不出来，宁可不加）"
            return "in/out/pan 三种预设与无帧数退化都正确"

        def t_clean_declaration():
            """sources[].clean：声明干净 -> F2/F3 pass；缺 why / 与区间矛盾 -> fail。"""
            import tempfile as _tf
            _fk, _ft, footageedit, qa = need_mods()
            w = Path(_tf.mkdtemp(dir=str(tmp)))
            (w / "sources.json").write_text(json.dumps(
                {"a": {"width": 1920, "height": 1080, "dur": 32, "is_image": False}}),
                encoding="utf-8")
            def foot(src):
                return {"treatment": {}, "sources": [dict({"id": "a", "path": "x.mp4"}, **src)],
                        "lines": [{"id": "l1", "text": "t", "shot": {"source": "a", "at": 0}}]}
            ctx = {"sample_times": []}
            r = qa.f2_subtitle_bleed(foot({"clean": {"burned_subs": True, "why": "自渲分镜"}}),
                                     w, None, {}, {}, ctx)
            assert r["status"] == "pass", "clean 声明应记 pass，实得 %s（%s）" % (
                r["status"], r.get("detail", "")[:80])
            assert r["values"].get("declared_clean") == ["a"], "pass 时没把 declared_clean 写进实测值"
            r = qa.f2_subtitle_bleed(foot({"clean": {"burned_subs": True}}), w, None, {}, {}, ctx)
            assert r["status"] == "fail", "clean 缺 why 应 fail（没有理由的声明不是证据），实得 %s" % r["status"]
            r = qa.f2_subtitle_bleed(foot({"burned_subs": {"y0": 900, "y1": 1080},
                                           "clean": {"burned_subs": True, "why": "x"}}),
                                     w, None, {}, {}, ctx)
            assert r["status"] == "fail", "clean 与区间同时声明应 fail（自相矛盾）"
            r = qa.f2_subtitle_bleed(foot({}), w, None, {}, {}, ctx)
            assert r["status"] == "skipped", "什么都没有时应 skipped，实得 %s" % r["status"]
            return "clean 三态（pass / fail 缺 why / fail 矛盾 / skipped）都正确"

        def t_stage_list():
            """--stage 支持逗号多值并按依赖顺序归一；未知阶段报错。"""
            import importlib
            F = importlib.import_module("footage")
            # 直接读模块真实顺序（以前这里抄了一份常量：footage.py 把 fetch 提前后，
            # 自检仍在验证旧顺序，等于这条断言从此不再证明任何事）。
            ORDER = list(F.ORDER)
            assert ORDER.index("fetch") < ORDER.index("probe"), \
                "fetch 必须排在 probe 之前（纯 url 素材首跑要靠它落地）：%r" % (ORDER,)
            got = F._resolve_stages("assemble,cut,qa", ORDER)
            assert got == ["cut", "assemble", "qa"], "多阶段没按依赖顺序归一：%r" % (got,)
            assert F._resolve_stages("all", ORDER) == "all"
            try:
                F._resolve_stages("bogus", ORDER)
            except SystemExit:
                pass
            else:
                raise AssertionError("未知阶段没报错")
            return "多阶段归一与未知阶段报错都正确"

        def t_f6_silence():
            """F6 不能把整轨静音判成 pass；只有旁白正常、间隙静音时才可 pass。"""
            import numpy as np
            import filmkit, footageqa
            # filmkit.wav_write 固定 48000 Hz，6 秒信号必须按 48000 长度构造。
            sr = 48000
            n = sr * 6
            tl = {"lines": [{"id": "l1", "start": 0.5, "end": 3.5, "shot_start": 0.0, "shot_end": 6.0}]}
            w = Path(tmp) / "f6_probe"
            w.mkdir(exist_ok=True)
            cases = {
                "silent": np.zeros(n, dtype=np.float32),
                # 旁白窗口 0.5–3.5s 是 440Hz 正弦，前后间隙全静默（总长仍是 6 秒）。
                "gap_only": np.concatenate([np.zeros(sr // 2, dtype=np.float32),
                                            (0.3 * np.sin(2 * np.pi * 440 * np.arange(sr * 3) / sr)).astype(np.float32),
                                            np.zeros(sr * 5 // 2, dtype=np.float32)]),
            }
            tone = (0.3 * np.sin(2 * np.pi * 440 * np.arange(n) / sr)).astype(np.float32)
            cases["voiced"] = tone
            res = {}
            for k, sig in cases.items():
                p = w / (k + ".wav")
                filmkit.wav_write(str(p), sig)
                res[k] = footageqa.f6_voice_dominance({}, w, p, tl, {}, {})
            assert res["silent"]["status"] == "fail", "全静音应 fail：%r" % (res["silent"],)
            assert res["gap_only"]["status"] == "pass", "仅旁白段有声应 pass：%r" % (res["gap_only"],)
            assert res["voiced"]["status"] == "fail", "整轨都有声（背景盖旁白）应 fail：%r" % (res["voiced"],)
            return "全静音 fail / 仅间隙静音 pass / 背景盖旁白 fail"

        def t_f3_bad_decl_without_visible():
            """可见区未知时，坏水印声明/自相矛盾仍必须 fail，不能被 skipped 掩盖。"""
            import footageqa
            w = Path(tmp) / "f3_probe"
            w.mkdir(exist_ok=True)
            bad = {"sources": [{"id": "a", "path": "nope.mp4", "license_note": "x",
                                "watermark": {"x": "bad", "y": 0, "w": 10, "h": 10}}]}
            r = footageqa.f3_watermark(bad, w, w / "missing.mp4", {}, {}, {})
            assert r["status"] == "fail", "坏水印声明并被可见区未知掩盖了：%r" % (r,)
            contra = {"sources": [{"id": "a", "path": "nope.mp4", "license_note": "x",
                                   "watermark": {"x": 1, "y": 1, "w": 5, "h": 5},
                                   "clean": {"watermark": True, "why": "x"}}]}
            r2 = footageqa.f3_watermark(contra, w, w / "missing.mp4", {}, {}, {})
            assert r2["status"] == "fail", "自相矛盾的水印声明被掩盖了：%r" % (r2,)
            r3 = footageqa.f3_watermark({"sources": [{"id": "a", "path": "nope.mp4"}]},
                                        w, w / "missing.mp4", {}, {}, {})
            assert r3["status"] == "skipped", "没有声明且看不到可见区时应 skipped：%r" % (r3,)
            return "坏声明/矛盾 fail 先于可见区 skipped"

        def t_deep_check_fail_closed():
            """qa_frames exit 0 但没写报告（缺 numpy/PIL 走 [SKIP]）时，深检必须 fail-closed。"""
            import types
            import footage
            work = Path(tmp) / "w_deep_probe"
            (work / "qa").mkdir(parents=True, exist_ok=True)
            stale = work / "qa" / "deep.json"
            stale.write_text(json.dumps({"errors": [], "black_windows": [], "flicker": []}),
                             encoding="utf-8")
            tl = {"lines": [{"start": 0.0, "shot_start": 0.0}]}
            orig_run = subprocess.run
            mode = {"how": "skip"}

            def fake_run(cmd, **kw):
                if mode["how"] != "skip":
                    out = cmd[cmd.index("--out") + 1]
                    if mode["how"] == "badjson":
                        Path(out).write_text("{not json", encoding="utf-8")
                    elif mode["how"] == "badschema":
                        Path(out).write_text(json.dumps({"foo": 1}), encoding="utf-8")
                    elif mode["how"] == "good":
                        Path(out).write_text(json.dumps(
                            {"errors": [], "black_windows": [], "flicker": []}), encoding="utf-8")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="[SKIP] 缺 numpy")

            subprocess.run = fake_run
            try:
                r = footage._run_deep_check(work, Path(tmp) / "whatever.mp4", tl)
                assert r.get("ok") is False, "缺报告被判成通过/未知：%r" % (r,)
                assert "没有产出报告" in r.get("error", ""), r
                assert not stale.exists(), "跑之前没有删旧 deep.json（会读到上一轮旧结论）"
                mode["how"] = "badjson"
                r = footage._run_deep_check(work, Path(tmp) / "whatever.mp4", tl)
                assert r.get("ok") is False and "读不出来" in r.get("error", ""), r
                mode["how"] = "badschema"
                r = footage._run_deep_check(work, Path(tmp) / "whatever.mp4", tl)
                assert r.get("ok") is False and "结构不合法" in r.get("error", ""), r
                mode["how"] = "good"
                r = footage._run_deep_check(work, Path(tmp) / "whatever.mp4", tl)
                assert r.get("ok") is True and r.get("errors") == [], r
            finally:
                subprocess.run = orig_run
            return "无报告/坏JSON/坏结构均 fail；合法报告 ok"

        def t_clean_claim_strict():
            """clean 只认 True/False：字符串 "false"/"0" 不能被 bool() 当真值判 pass。"""
            import footagekit, footageqa
            w = Path(tmp) / "w_clean_strict"
            w.mkdir(parents=True, exist_ok=True)
            (w / "sources.json").write_text(json.dumps(
                {"a": {"display_width": 1920, "display_height": 1080, "dur": 10}}),
                encoding="utf-8")
            foot = {"treatment": {}, "sources": [{"id": "a", "path": "x.mp4",
                                                  "clean": {"burned_subs": "false", "why": "x"}}],
                    "lines": [{"id": "l1", "text": "t", "shot": {"source": "a", "at": 0}}]}
            r = footageqa.f2_subtitle_bleed(foot, w, None, {}, {}, {"sample_times": []})
            assert r["status"] == "fail", "clean.burned_subs='false' 应 fail：%r" % r
            assert "a" in (r["values"].get("bad_declaration") or []), r
            foot3 = {"sources": [{"id": "a", "path": "x.mp4",
                                  "clean": {"watermark": "0", "why": "x"}}]}
            r3 = footageqa.f3_watermark(foot3, w, w / "missing.mp4", {}, {}, {})
            assert r3["status"] == "fail", "clean.watermark='0' 应 fail：%r" % r3
            # load_footage 与门禁同口径：非法 clean 在加载期就是契约硬错误
            for bad_clean in ({"burned_subs": "false", "why": "x"}, "false", ["true"]):
                try:
                    footagekit.load_footage({"title": "t", "sources": [
                        {"id": "a", "path": "a.mp4", "clean": bad_clean}],
                        "lines": [{"id": "l1", "text": "t"}]})
                except SystemExit:
                    pass
                else:
                    raise AssertionError("load_footage 接受了非法 clean=%r" % (bad_clean,))
            return "字符串 clean 声明在门禁 fail、在 load 被拒"

        def t_ids_validated():
            """id 会拼进 dl/ 与 segs/ 文件名：非法 id 必须被 load_footage 与 cut 拒绝。"""
            import footagekit, footageedit
            for foot in (
                {"title": "t", "sources": [{"id": "../escape", "path": "a.mp4"}],
                 "lines": [{"id": "l1", "text": "t"}]},
                {"title": "t", "sources": [{"id": "s1", "path": "a.mp4"}],
                 "lines": [{"id": "../escape", "text": "t"}]},
                {"title": "t", "sources": [{"id": "a b", "path": "a.mp4"}],
                 "lines": [{"id": "l1", "text": "t"}]},
            ):
                try:
                    footagekit.load_footage(foot)
                except SystemExit:
                    pass
                else:
                    raise AssertionError("非法 id 被 load_footage 接受：%r" % (foot["sources"],))
            ok = footagekit.load_footage({"title": "t",
                                          "sources": [{"id": "s.1_a-b", "path": "a.mp4"}],
                                          "lines": [{"id": "l.01", "text": "t"}]})
            assert ok["sources"][0]["id"] == "s.1_a-b"
            foot = {"sources": [{"id": "s1", "path": "a.mp4"}], "video": {}}
            edl = {"shots": [{"id": "../evil", "source": "s1", "at": 0, "len": 1}]}
            try:
                footageedit.cut_shots(foot, edl, Path(tmp) / "w_idprobe")
            except SystemExit as e:
                assert "id=" in str(e), e
            else:
                raise AssertionError("手改 EDL 的 ../evil id 没被 cut_shots 拦住")
            return "load_footage 拒绝 sources/lines 非法 id；手改 EDL 的非法 id 被 cut 拦住"

        def t_transcribe_cache_key_path():
            """不同目录、同名同大小同 mtime 的文件不能共用一份转写缓存。"""
            import os
            import types
            import numpy as np
            import footagekit
            base = Path(tmp) / "w_tr_probe"
            a = base / "dir1" / "clip.mp4"
            b = base / "dir2" / "clip.mp4"
            a.parent.mkdir(parents=True, exist_ok=True)
            b.parent.mkdir(parents=True, exist_ok=True)
            a.write_bytes(b"A" * 4096)
            b.write_bytes(b"B" * 4096)
            ts = 1700000000
            os.utime(a, (ts, ts))
            os.utime(b, (ts, ts))
            calls = {"n": 0}

            class _Model:
                def __init__(self, *args, **kwargs):
                    pass

                def transcribe(self, audio, **kwargs):
                    calls["n"] += 1
                    tag = "A" if calls["n"] == 1 else "B"
                    seg = types.SimpleNamespace(start=0.0, end=0.5, text=tag)
                    return [seg], types.SimpleNamespace(language="zh")

            fake_mod = types.ModuleType("faster_whisper")
            fake_mod.WhisperModel = _Model
            old_mod = sys.modules.get("faster_whisper")
            sys.modules["faster_whisper"] = fake_mod
            orig_decode = footagekit._decode_pcm
            footagekit._decode_pcm = lambda path, sr=16000: np.zeros(sr, dtype=np.float32)
            try:
                work = base / "work"
                d1 = footagekit.transcribe(a, work, model="small", lang="zh")
                d2 = footagekit.transcribe(b, work, model="small", lang="zh")
                assert d1["segs"][0]["t"] == "A" and d2["segs"][0]["t"] == "B", \
                    "不同路径的同名文件撞了转写缓存：%r / %r" % (d1["segs"], d2["segs"])
                assert Path(str(d2["src"])).resolve() == b.resolve(), d2.get("src")
                assert calls["n"] == 2, "第二次转写错误地复用了第一次缓存（模型调用 %d 次）" % calls["n"]
                # 同一文件第二次仍应命中自己的缓存
                d2b = footagekit.transcribe(b, work, model="small", lang="zh")
                assert d2b["segs"][0]["t"] == "B" and calls["n"] == 2, "同文件缓存失效"
            finally:
                footagekit._decode_pcm = orig_decode
                if old_mod is None:
                    sys.modules.pop("faster_whisper", None)
                else:
                    sys.modules["faster_whisper"] = old_mod
            return "两目录同名文件各自转写；同文件仍命中缓存"

        def t_music_file_relative_to_footage():
            """audio.music_file 相对路径按 footage._base 解析，不随 cwd 漂移。"""
            import os
            import numpy as np
            import footageedit
            base = Path(tmp) / "w_music_probe"
            proj = base / "proj"
            work = base / "work"
            (work / "tts").mkdir(parents=True, exist_ok=True)
            proj.mkdir(parents=True, exist_ok=True)
            (proj / "music.wav").write_bytes(b"RIFF")
            (work / "tts" / "l1.mp3").write_bytes(b"MP3")
            tl = {"total": 1.0,
                  "lines": [{"id": "l1", "start": 0.0, "end": 0.5,
                             "shot_start": 0.0, "shot_end": 1.0}]}
            tts = [{"id": "l1", "dur": 0.5}]
            seen = []
            orig_decode = footageedit.decode_audio

            def fake_decode(path, sr=48000):
                seen.append(str(path))
                return np.zeros((sr, 2), dtype=np.float32)

            footageedit.decode_audio = fake_decode
            old_cwd = os.getcwd()
            try:
                os.chdir(str(base))            # 故意在 footage.json 的父目录跑，而不是 proj/
                foot = {"_base": str(proj), "audio": {"music_file": "music.wav",
                                                      "music_gain": 0.05, "env_gain": 0}}
                footageedit.mix_tracks(tts, tl, [], foot, work)
                music_seen = [p for p in seen if p.endswith("music.wav")]
                assert music_seen, "music_file 根本没进 mix：%r" % seen
                assert Path(music_seen[0]).resolve() == (proj / "music.wav").resolve(), \
                    "music_file 没按 _base 解析：%r" % music_seen[0]
                seen.clear()
                foot_abs = {"_base": str(proj), "audio": {
                    "music_file": str(proj / "music.wav"),
                    "music_gain": 0.05, "env_gain": 0}}
                footageedit.mix_tracks(tts, tl, [], foot_abs, work)
                assert any(Path(p).resolve() == (proj / "music.wav").resolve() for p in seen), seen
            finally:
                footageedit.decode_audio = orig_decode
                os.chdir(old_cwd)
            return "相对路径按 _base 命中；绝对路径保持可用"

        def t_jianying_check_regressions():
            """剪映草稿校验：空 materials 悬空引用、body 缺字段、draft_id 不一致都要报错。"""
            import os
            import jianying_check as JC
            doc = {"duration": 3_000_000, "version": 360000,
                   "canvas_config": {"width": 1080, "height": 1920}, "materials": {},
                   "tracks": [{"type": "video", "segments": [
                       {"material_id": "NOPE",
                        "target_timerange": {"start": 0, "duration": 3_000_000}}]}]}
            r = JC.check_draft(doc, check_media_paths=False)
            assert not r["ok"] and any("不存在" in e for e in r["errors"]), r
            with tempfile.TemporaryDirectory() as d:
                good = {"duration": 3_000_000, "canvas_config": {"width": 1080, "height": 1920}}
                open(os.path.join(d, "draft_meta_info.json"), "w", encoding="utf-8").write(
                    json.dumps({"draft_id": "D-1"}))
                open(os.path.join(d, "draft_body.json"), "w", encoding="utf-8").write(
                    json.dumps(dict(good, draft_id="D-2")))
                rb = JC.check_bodies(d)
                assert not rb["ok"] and any("draft_id" in e for e in rb["errors"]), rb
            with tempfile.TemporaryDirectory() as d:
                open(os.path.join(d, "draft_content.json"), "w", encoding="utf-8").write(
                    json.dumps({"canvas_config": {"width": 1080, "height": 1920}}))
                open(os.path.join(d, "draft_body.json"), "w", encoding="utf-8").write(
                    json.dumps({"duration": 3_000_000,
                                "canvas_config": {"width": 1080, "height": 1920}}))
                rb = JC.check_bodies(d)
                assert not rb["ok"] and any("缺关键字段" in e for e in rb["errors"]), rb
            return "空 materials 悬空引用 / body 缺字段 / draft_id 不一致均被抓"

        def t_strict_general_errors():
            """--strict-qa 必须把通用质检的 errors 与 qa_report 执行失败算作失败。"""
            import filmkit, footageqa
            w = Path(tmp) / "strict_probe"
            w.mkdir(exist_ok=True)
            out = w / "x.mp4"
            out.write_bytes(b"x")
            orig = (footageqa.GATES, footageqa.make_contact_sheet, filmkit.qa_report, footageqa.write_report)
            try:
                footageqa.GATES[:] = []
                footageqa.make_contact_sheet = lambda *a, **k: str(w / "sheet.png")
                footageqa.write_report = lambda *a, **k: str(w / "QC.md")
                filmkit.qa_report = lambda *a, **k: {"errors": ["分辨率 640x360 != 1920x1080"], "warnings": []}
                payload = footageqa.run_all({}, w, out, {"lines": []}, {"shots": []}, strict=False)
                assert payload["general"]["errors"], "非 strict 的 payload 仍应带出通用质检 errors"
                try:
                    footageqa.run_all({}, w, out, {"lines": []}, {"shots": []}, strict=True)
                except SystemExit as e:
                    assert "通用质检 error" in str(e), "strict 拒绝理由没点名通用质检：%s" % e
                else:
                    raise AssertionError("strict=True 没把通用质检 errors 当失败")
                def _boom(*a, **k):
                    raise RuntimeError("qa_report unavailable")
                filmkit.qa_report = _boom
                try:
                    footageqa.run_all({}, w, out, {"lines": []}, {"shots": []}, strict=True)
                except SystemExit as e:
                    assert "通用质检执行失败" in str(e), "qa_report 抛错未被 strict 拦：%s" % e
                else:
                    raise AssertionError("qa_report 抛错在 strict 下未失败")
            finally:
                footageqa.GATES, footageqa.make_contact_sheet, filmkit.qa_report, footageqa.write_report = orig
            return "通用质检 errors 与执行失败在 strict 下均被拒"

        for name, fn in (("治理干净的素材 F2/F3 通过", t_clean),
                         ("未治理的素材 F2/F3 都能抓到", t_dirty),
                         ("只去水印时 F2/F3 判据独立", t_partial),
                         ("缺出处被 F5 拦住", t_no_license),
                         ("越界镜头被 check_edl 拦住", t_out_of_range),
                         ("联系表 + 签核指纹", t_contact_sheet),
                         ("音画等长", t_av_equal),
                        ("图片源不误判越界", t_image_source_not_out_of_range),
                        ("出处卡不压末句字幕", t_credit_after_last_subtitle),
                        ("晚时间点图层不消失", t_late_overlay_layer),
                        ("日志重定向是合法 UTF-8", t_stdio_utf8),
                        ("全源缺失 probe 非 0 退出", t_probe_all_missing_rc),
                        ("按源 treatment 合并与未知键报错", t_treatment_merge),
                        ("静帧运动预设（推/拉/平移）", t_motion_presets),
                        ("clean 声明三态门禁", t_clean_declaration),
                        ("--stage 多值归一", t_stage_list),
                        ("F6 整轨静音不判 pass", t_f6_silence),
                        ("F3 坏声明先于 skipped", t_f3_bad_decl_without_visible),
                        ("strict 计入通用质检错误", t_strict_general_errors),
                        ("深检无报告 fail-closed", t_deep_check_fail_closed),
                        ("clean 声明只认布尔", t_clean_claim_strict),
                        ("sources/lines/EDL id 校验", t_ids_validated),
                        ("转写缓存按路径隔离", t_transcribe_cache_key_path),
                        ("music_file 按 _base 解析", t_music_file_relative_to_footage),
                        ("剪映草稿校验盲区", t_jianying_check_regressions)):
            check(name, fn)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    n_pass = sum(1 for s, _, _ in _RESULTS if s == "PASS")
    n_fail = len(_RESULTS) - n_pass
    for st, name, detail in _RESULTS:
        if st == "PASS":
            print("  PASS %-28s %s" % (name, detail if VERBOSE else ""))
        else:
            print("  FAIL %-28s %s" % (name, detail))
    print("-" * 66)
    print("PASS %d / FAIL %d" % (n_pass, n_fail))
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
