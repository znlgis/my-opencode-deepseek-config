# -*- coding: utf-8 -*-
"""audio_offset.py — 实测成片音轨相对混音母带的偏移（给 mux.audio_offset_ms 用）。

为什么需要实测：mux 之后 mp4 里的音轨是 AAC 编码过的，编码器会在音轨头留 priming 帧，
不同 ffmpeg 版本/采样率/编码器设置下长度还不一样。这个偏移不大（常见 ~20–45 ms，
48 kHz @30fps 约 0.6–1.4 帧），但"音画同步"门禁量的是毫秒级：不补，整片会稳定地偏一个方向，
然后被误判成 cues 打错——修 cues 永远修不好。

做法：不去猜编码器参数，直接**拿交付的 mp4 跟混音母带比**。两边各算一条短时能量包络
（20 ms 步长），在 ±200 ms 内做归一化互相关，取峰值位置的时延。能量包络对 AAC 的
相位/频谱改动不敏感，但对"声音在哪一毫秒"很敏感，正好是我们要的东西。

用法：
    python <SKILL_DIR>/tools/audio_offset.py --video out/film.mp4 --audio work/audio.wav --fps 30
    python <SKILL_DIR>/tools/audio_offset.py --video out/film.mp4 --audio work/audio.wav --json

退出码：0 = 测得（即使偏移是 0）；2 = 测不了（缺 ffmpeg / 音轨为空 / 两边太不像），
此时**不要**瞎填偏移，0 就是对的（默认不补偿）。

符号约定：**正值 = mp4 里的音频比母带晚**（听起来晚了），要把它整体提前，就写这个正值。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys

import numpy as np

SR = 48000          # 与 filmkit.SR 同口径：母带就是 48 kHz
HOP_MS = 20         # 包络步长：20 ms 足够分辨一帧 @30fps 的偏移，又不会被单采样噪声带偏
MAX_LAG_MS = 200    # 搜索上限：超过 200 ms 就不是编码偏移而是别的问题（cue 打错/音轨换了）
MIN_SIM = 0.30      # 归一化互相关峰值低于它 -> 两边根本不是同一条声音，拒绝给结论
# 解码窗口：偏移是常数，取开头一段就够判；整段 PCM 进内存对 10 分钟的片子是数十 MB
# 的无谓开销。60 s × 48 kHz 单声道 float32 ≈ 11.5 MB。
ANALYSIS_SEC = 60.0
# 解码超时：坏文件/网络盘会让 ffmpeg 无限等，主链就挂在这里。口径同 voicekit._CALIB_TIMEOUT
# （单条合成 30 s）：超时属于测不了，不是偏移不合格，走退出码 2。
DECODE_TIMEOUT = 60.0


# 退出码 2 = "测不了"（环境/媒资不满足），与 main() 的 0=测得/2=测不了 同口径。
# 用整数而不是字符串：SystemExit("字符串") 的进程码是 1，会被当成"偏移不合格"。
_UNMEASURABLE = 2


def _ffmpeg() -> str:
    """复用技能里的 ffmpeg 解析逻辑（FILMKIT_FFMPEG 环境变量也认）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cand = os.path.join(here, "..", "scripts")
    cand = os.path.normpath(cand)
    if os.path.isdir(cand):
        sys.path.insert(0, cand)
        try:
            import filmkit as K
            return str(K.FFMPEG)
        except Exception:                                   # noqa: BLE001
            pass
    return "ffmpeg"


def decode_mono(path: str, ffmpeg: str, sr: int = SR, max_sec: float = ANALYSIS_SEC) -> np.ndarray:
    """把任意音频/视频文件的音轨解成单声道 float32（f32le 直读，不经临时文件）。

    只解前 max_sec 秒（-t）：偏移是常数，整片 PCM 进内存没有意义，10 分钟的片子
    会平白多读上百 MB。超时照 voicekit._CALIB_TIMEOUT 的口径处理——挂死比测不出更糟。
    """
    cmd = [ffmpeg, "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1",
           "-ar", str(sr), "-t", "%.3f" % float(max_sec), "-f", "f32le", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT)
    except subprocess.TimeoutExpired:
        print("[测不了] 解码超时（上限 %.0f s）：%s" % (DECODE_TIMEOUT, path), file=sys.stderr)
        raise SystemExit(_UNMEASURABLE) from None
    except OSError as exc:
        # 缺 ffmpeg / 不可执行：测不了（2），不是“偏移不合格”（1）。入口也预检一次。
        print("[测不了] 无法启动 ffmpeg（%r）：%s" % (ffmpeg, exc), file=sys.stderr)
        raise SystemExit(_UNMEASURABLE) from None
    if p.returncode != 0:
        # 退出码 2 = "测不了"（与 main() 的 0/1/2 口径一致）。裸 SystemExit("字符串")
        # 的进程码是 1，会被 CI 当成"偏移不合格"而不是"环境/媒资不可测"。
        err = (p.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        print("[测不了] 解不出音轨（%s）：%s"
              % (path, err[-1] if err else "ffmpeg 失败"), file=sys.stderr)
        raise SystemExit(_UNMEASURABLE)
    if not p.stdout:
        raise SystemExit(_UNMEASURABLE)
    return np.frombuffer(p.stdout, dtype=np.float32).copy()


def envelope(x: np.ndarray, sr: int = SR, hop_ms: float = HOP_MS) -> np.ndarray:
    """短时 RMS 包络。用**差分**再用会更好？不用：静音段在差分里会放大底噪。"""
    hop = max(1, int(round(sr * hop_ms / 1000.0)))
    n = len(x) // hop
    if n <= 0:
        return np.zeros(0, dtype=np.float64)
    blk = x[: n * hop].reshape(n, hop).astype(np.float64)
    return np.sqrt((blk ** 2).mean(axis=1))


def _norm(a: np.ndarray) -> np.ndarray:
    a = a - a.mean()
    s = a.std()
    return a / s if s > 1e-9 else np.zeros_like(a)


def measure(video: str, audio: str, ffmpeg: str, fps: float = 30.0,
            max_lag_ms: float = MAX_LAG_MS, hop_ms: float = HOP_MS) -> dict:
    """-> {offset_ms, offset_frames, offset_samples, sim, ok}

    符号约定与 render.py 一致：**正值 = mp4 里的音频比母带晚**（听起来晚了），
    要把它整体提前，就写 mux.audio_offset_ms = 这个正值。
    """
    try:
        fps = float(fps)
        max_lag_ms = float(max_lag_ms)
        hop_ms = float(hop_ms)
    except (TypeError, ValueError):
        raise ValueError("fps / max_lag_ms / hop_ms 必须是数字") from None
    if not math.isfinite(fps) or fps <= 0.0:
        raise ValueError("fps 必须是有限正数（收到 %r）" % (fps,))
    if not math.isfinite(max_lag_ms) or max_lag_ms < 0.0:
        raise ValueError("max_lag_ms 必须是有限非负数（收到 %r）" % (max_lag_ms,))
    if not math.isfinite(hop_ms) or hop_ms <= 0.0:
        raise ValueError("hop_ms 必须是有限正数（收到 %r）" % (hop_ms,))
    a = envelope(decode_mono(video, ffmpeg), hop_ms=hop_ms)
    b = envelope(decode_mono(audio, ffmpeg), hop_ms=hop_ms)
    m = min(len(a), len(b))
    if m < 8:
        return {"ok": False, "why": "两边有效包络太短（%d / %d 帧）" % (len(a), len(b))}
    a, b = _norm(a[:m]), _norm(b[:m])
    max_lag = int(round(max_lag_ms / hop_ms))
    # 至少保留 8 个重叠采样点才可比较：|lag| <= m - 8。超过窗口的 lag 会让
    # `a[:m + lag]` 与 `b[-lag:]` 长度不匹配（np.dot 报 shapes not aligned）。
    eff_max_lag = min(max_lag, m - 8)
    if eff_max_lag < 0:
        return {"ok": False,
                "why": "有效包络只有 %d 帧，不足以做 ±%d ms 的互相关（最大可用 lag 为 %d 帧）"
                       % (m, max_lag, m - 8)}
    # 逐 lag 算归一化互相关：a[t] 对 b[t-lag]。lag>0 = mp4 的声音晚出现。
    best_lag, best = 0, -1.0
    sims = {}
    for lag in range(-eff_max_lag, eff_max_lag + 1):
        if lag >= 0:
            x, y = a[lag:], b[: m - lag]
        else:
            x, y = a[: m + lag], b[-lag:]
        if x.size < 8 or x.size != y.size:
            continue
        sim = float(np.dot(x, y) / max(1e-9, x.size))
        sims[lag] = sim
        if sim > best:
            best_lag, best = lag, sim
    # 亚步长插值：20 ms 的步长只给出 ±10 ms 的分辨率，但一帧 @30fps 是 33 ms，
    # 「差半帧」和「差一帧」在门禁里是两种结论。用峰值左右两个点做抛物线拟合，
    # 把精度拉到毫秒级（不增加任何解码成本）。
    frac = 0.0
    l0, l1, l2 = sims.get(best_lag - 1), sims.get(best_lag), sims.get(best_lag + 1)
    if l0 is not None and l1 is not None and l2 is not None:
        denom = (l0 - 2.0 * l1 + l2)
        if abs(denom) > 1e-12:
            frac = 0.5 * (l0 - l2) / denom
            frac = max(-0.5, min(0.5, frac))
    offset_ms = (best_lag + frac) * hop_ms
    # 峰落在搜索边界 = 真实偏移可能超出 ±max_lag：此时 offset_ms 是被夹住的假值。
    # 以前照样报 ok=True，下游会照抄一个 -200 ms 的补偿；必须先在边界上判失败。
    # 只有搜索半径未被包络长度截短时，峰落在 ±max_lag 才是「真实偏移可能更大」；
    # eff_max_lag==0（仅够 lag 0）时不能把唯一的 0 也误判成边界。
    at_edge = (int(max_lag) > 0 and int(eff_max_lag) >= int(max_lag)
               and abs(int(best_lag)) >= int(max_lag))
    ok = bool(best >= MIN_SIM) and not at_edge
    why = None
    if at_edge:
        why = ("互相关峰值落在搜索边界 ±%d ms：真实偏移可能更大，这不是编码 priming 偏移"
               "（先确认 --video / --audio 是同一版声音）" % (max_lag_ms,))
    # 没测出来时**不能**给一个具体毫秒值：两段全静音时每个 lag 的 sim 都是 0.0，
    # 第一轮就满足 `sim > best`，于是 best_lag 停在 -max_lag，回报 -200 ms 这种
    # 看起来完全正常的结论，"ok=false + 一个具体偏移量"同时出现，下游很容易只读偏移。
    return {
        "ok": ok,
        "why": why,
        "offset_ms": round(offset_ms, 2) if ok else None,
        "offset_frames": round(offset_ms / 1000.0 * float(fps), 3) if ok else None,
        "offset_samples": int(round(offset_ms / 1000.0 * SR)) if ok else None,
        "similarity": round(best, 3),
        "minSimilarity": MIN_SIM,
        "hopMs": hop_ms,
        "maxLagMs": max_lag_ms,
        "video": os.path.abspath(video),
        "audio": os.path.abspath(audio),
        "fps": float(fps),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="实测成片音轨偏移（给 film.json 的 mux.audio_offset_ms）")
    ap.add_argument("--video", default="", help="成片或任意含音轨的文件（通常 out/film.mp4）")
    ap.add_argument("--audio", default="", help="混音母带（通常 work/audio.wav）")
    ap.add_argument("--fps", type=float, default=30.0, help="帧率（只用于换算成帧，默认 30）")
    ap.add_argument("--max-lag-ms", type=float, default=MAX_LAG_MS,
                    help="搜索半径（默认 %d ms；超过这个值多半不是编码偏移）" % MAX_LAG_MS)
    ap.add_argument("--json", action="store_true", help="只输出 JSON（机读）")
    ap.add_argument("--write", default="", help="把结果写进这个 JSON 文件（例如 work/audio_offset.json）")
    ap.add_argument("--selftest", action="store_true", help="离线回归（不读真实媒资，不联网）")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.video:
        ap.error("--video 必填")
    if not a.audio:
        ap.error("--audio 必填")
    for p in (a.video, a.audio):
        if not os.path.exists(p):
            raise SystemExit("找不到文件：%s" % p)
    ffmpeg = _ffmpeg()
    located = ffmpeg if (os.path.dirname(ffmpeg) and os.path.isfile(ffmpeg)) else shutil.which(ffmpeg)
    if not located:
        # 缺 ffmpeg 是“测不了”（退出码 2），不能抛 FileNotFoundError 让调用方当“偏移不合格”（1）。
        print("[测不了] 找不到 ffmpeg（FILMKIT_FFMPEG / PATH 都没有）；请安装或设置 FILMKIT_FFMPEG",
              file=sys.stderr)
        return _UNMEASURABLE
    try:
        res = measure(a.video, a.audio, ffmpeg, fps=a.fps, max_lag_ms=a.max_lag_ms)
    except ValueError as exc:
        print("[错误] %s" % exc, file=sys.stderr)
        return _UNMEASURABLE
    if a.write:
        d = os.path.dirname(os.path.abspath(a.write))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.write, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=1)
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        if not res.get("ok"):
            print("[测不出] %s" % (res.get("why") or
                                   "两段声音相关度 %.3f 低于 %.2f：它们很可能不是同一条声音"
                                   % (res.get("similarity", 0.0), MIN_SIM)))
            print("  结论：不要填偏移（缺省 0 就是对的）；先确认 --video 与 --audio 是同一版。")
            return 2
        sign = "晚" if res["offset_ms"] > 0 else ("早" if res["offset_ms"] < 0 else "对得上")
        print("== 音轨偏移实测")
        print("   mp4 音轨相对母带：%+.2f ms（%+.3f 帧 @%.0ffps）-> %s"
              % (res["offset_ms"], res["offset_frames"], a.fps, sign))
        print("   相关度 %.3f（阈值 %.2f），步长 %d ms，搜索半径 %d ms"
              % (res["similarity"], MIN_SIM, res["hopMs"], res["maxLagMs"]))
        print("")
        if res["offset_ms"] > 0:
            print("   想让交付成片对上，把这个写进 film.json（正值 = 音频提前）：")
        elif res["offset_ms"] < 0:
            print("   想让交付成片对上，把这个写进 film.json（负值 = 音频推迟）：")
        else:
            print("   已经是 0，不需要补偿。要显式固定这个结论也可以写：")
        print("     \"mux\": {\"audio_offset_ms\": %.2f}" % res["offset_ms"])
        print("   然后重跑 --stage audio mux qa。")
    return 0 if res.get("ok") else 2


def selftest() -> int:
    """离线回归：lag 上界不越界 + 缺 ffmpeg 退 2。"""
    import contextlib
    import io as _io
    import tempfile

    rows = []

    def check(name, fn):
        try:
            detail = fn()
            ok = True
        except Exception as exc:                       # noqa: BLE001
            ok = False
            detail = "%s: %s" % (type(exc).__name__, exc)
        rows.append(ok)
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                              ("  -> " + str(detail)) if detail else ""))

    def c1():
        sr = SR
        x = np.random.default_rng(0).standard_normal(int(0.4 * sr)).astype(np.float32)
        old = globals()["decode_mono"]
        globals()["decode_mono"] = lambda path, ffmpeg, sr=sr, max_sec=ANALYSIS_SEC: x.copy()
        try:
            for ml in (200.0, 500.0, 1000.0):
                r = measure("v.mp4", "a.wav", "ffmpeg", fps=30.0, max_lag_ms=ml)
                if r.get("ok") is not True or r.get("offset_ms") is None:
                    raise AssertionError("max_lag_ms=%s 应正常测得：%r" % (ml, r))
            # 极短包络：必须返回 ok=False，不能越界崩溃
            y = np.ones(int(0.12 * sr), dtype=np.float32)
            globals()["decode_mono"] = lambda path, ffmpeg, sr=sr, max_sec=ANALYSIS_SEC: y.copy()
            r = measure("v.mp4", "a.wav", "ffmpeg", fps=30.0, max_lag_ms=500.0)
            if r.get("ok") is not False or not r.get("why"):
                raise AssertionError("极短包络应 ok=False 且有 why：%r" % (r,))
            # 恰好 8 帧（eff_max_lag=0）：只在 lag 0 可测，不能把 0 误判成搜索边界
            z = np.random.default_rng(5).standard_normal(int(0.16 * sr)).astype(np.float32)
            globals()["decode_mono"] = lambda path, ffmpeg, sr=sr, max_sec=ANALYSIS_SEC: z.copy()
            r0 = measure("v.mp4", "a.wav", "ffmpeg", fps=30.0, max_lag_ms=200.0)
            if r0.get("ok") is not True or r0.get("offset_ms") != 0.0:
                raise AssertionError("8 帧包络（仅 lag 0）应 ok=True/0ms：%r" % (r0,))
        finally:
            globals()["decode_mono"] = old
        return "大 max-lag 不越界；极短包络给出 ok=False + why"

    def c2():
        sr = SR
        x = np.zeros(int(0.4 * sr), dtype=np.float32)
        old = globals()["decode_mono"]
        globals()["decode_mono"] = lambda path, ffmpeg, sr=sr, max_sec=ANALYSIS_SEC: x.copy()
        try:
            for kw in ({"max_lag_ms": -1.0}, {"max_lag_ms": float("nan")},
                       {"hop_ms": 0.0}, {"hop_ms": float("inf")}, {"fps": 0.0}):
                try:
                    measure("v.mp4", "a.wav", "ffmpeg", **kw)
                except ValueError:
                    pass
                else:
                    raise AssertionError("非法参数未被拒绝：%r" % (kw,))
        finally:
            globals()["decode_mono"] = old
        return "max_lag_ms/hop_ms/fps 非法值直接 ValueError"

    def c3():
        try:
            with contextlib.redirect_stderr(_io.StringIO()):
                decode_mono("none", os.path.join(tempfile.gettempdir(), "__no_such_ffmpeg__"))
        except SystemExit as exc:
            if exc.code != _UNMEASURABLE:
                raise AssertionError("缺 ffmpeg 应为 SystemExit(2)，收到 %r" % (exc.code,)) from None
        else:
            raise AssertionError("缺 ffmpeg 未抛 SystemExit(2)")
        # main：缺 ffmpeg 返回 2 且无 traceback（仅 stderr 一行）
        td = tempfile.mkdtemp(prefix="audio-offset-selftest-")
        va = os.path.join(td, "v.bin"); au = os.path.join(td, "a.bin")
        open(va, "wb").write(b"x"); open(au, "wb").write(b"x")
        old_ff = globals()["_ffmpeg"]
        globals()["_ffmpeg"] = lambda: os.path.join(td, "__no_such_ffmpeg__")
        err = _io.StringIO()
        try:
            with contextlib.redirect_stdout(_io.StringIO()), contextlib.redirect_stderr(err):
                rc = main(["--video", va, "--audio", au])
        finally:
            globals()["_ffmpeg"] = old_ff
            for p in (va, au):
                try: os.remove(p)
                except OSError: pass
            try: os.rmdir(td)
            except OSError: pass
        if rc != _UNMEASURABLE or "Traceback" in err.getvalue():
            raise AssertionError("main 缺 ffmpeg 应 rc=2 且无 traceback（rc=%r err=%r）"
                                 % (rc, err.getvalue()[:120]))
        return "缺 ffmpeg：decode_mono 与 main 均报 2、无 traceback"

    print("audio_offset 自检")
    check("1 大 max-lag 不越界 + 极短包络 ok=False", c1)
    check("2 非法参数 ValueError", c2)
    check("3 缺 ffmpeg 退出 2 且无 traceback", c3)
    print("结果：%d/%d PASS" % (sum(1 for x in rows if x), len(rows)))
    return 0 if all(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
