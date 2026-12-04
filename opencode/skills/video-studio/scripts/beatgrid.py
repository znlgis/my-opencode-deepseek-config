# -*- coding: utf-8 -*-
"""beatgrid.py — 音乐节拍网格分析（纯 numpy，不依赖 librosa）。

为什么不用 librosa：本技能的口径是"装得上就能跑"。librosa 会拖进 numba/llvmlite
（上百 MB、Python 版本还挑），为了一件事装它不值。这里用 FFT + 自相关 + **等距最小
二乘拟合**把 BPM 与相位解出来，精度足够做卡点（实测残差 <15ms，远小于一帧 33ms）。

三件事：
  1. **求真 BPM 与相位**：自相关只给候选周期；真正定稿靠"用候选 T 生成等距网格，
     再拿命中的瞬态做最小二乘回归"——自相关峰值受倍频/半频干扰，回归不会。
  2. **瞬时分类**：40–160Hz / 150–500Hz / 6–14kHz 三段能量分别对应 kick / snare /
     hihat。分类只是给分镜挑"重音位"用，不追求音乐学意义上的准确。
  3. **能量结构**：0.5s RMS 曲线切段落（body / breakdown / climax），给镜头长短做参考。

产物 schema（work/beat_data.json，v1）：
    {version, source, sr, fps, bpm, t0, T, residualMs, confidence,
     hint, family, familyScores, beats[], bars[],
     hits[{t,s,k}], rms[{t,v}], sections[{start,end,kind}]}
hint/family/familyScores 是倍频候选族的比赛结果（half/base/double 各报 bpm+confidence），
用来解释"这一次为什么是这个 BPM"，不参与下游时间计算。

**命中表是候选池，不是触发器**：强鼓点曲几乎每拍都有 kick，逐拍打画面就是"镜头随节奏抖"
（真实用户投诉，见 references/aesthetic-rules.md R4）。这里只负责"哪一拍最强"。
"""
from __future__ import annotations

import math
import os
import sys

import numpy as np

SR = 48000
HOP = 512              # 约 10.7ms（48k）：够细到能定位瞬态，又不至于帧数爆炸
BPM_MIN, BPM_MAX = 50.0, 200.0
# 弱拍池的 onset 强度门槛：主池 _onsets 默认 0.18 是"明确的重音"，交替重音的弱拍
# 实测只有 0.15（120 BPM 交替 -> 半速锁定）。0.05 在噪声里会多出一批瞬态，但那些
# 落在网格外的点只会拉低覆盖率、不会被当成拍点，所以只用于评分。
ONSET_WEAK = 0.05

# 三个频段：(名字, 下限 Hz, 上限 Hz)。上限只用于分类，不参与网格拟合。
BANDS = (("kick", 40.0, 160.0), ("snare", 150.0, 500.0), ("hihat", 6000.0, 14000.0))


def _mono(x):
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 2:
        x = x.mean(axis=1)
    return x


def _resample(x, sr_in, sr_out=SR):
    """线性插值重采样。节拍分析不需要抗镜像，够用且零依赖。"""
    if int(sr_in) == int(sr_out) or len(x) < 2:
        return x
    n_out = int(round(len(x) * float(sr_out) / float(sr_in)))
    idx = np.linspace(0.0, len(x) - 1.0, n_out)
    return np.interp(idx, np.arange(len(x), dtype=np.float64), x)


def _stft_mag(x, hop=HOP):
    """返回 (mag[nframes, nbins], freqs[nbins])。加 Hann 窗降低旁瓣泄漏。

    帧化用**只读视图 + 分块 RFFT**，不要写回 pad[idx]：idx 是整帧下标矩阵，
    高级索引会复制成一个 (nframes, win) 的新数组——实测 10 分钟音乐约 0.9 GB，
    而长音频本身还没有内存问题。sliding_window_view 是零拷贝视图，按块做 RFFT 后
    峰值内存只有块大小 + 一块复数（约 16 MB），结果与整矩阵版本逐位相同。
    """
    n = len(x)
    if n < hop * 4:
        return np.zeros((0, 0)), np.zeros(0)
    win = 2 * HOP
    pad = np.zeros(n + win, dtype=np.float64)
    pad[:n] = x
    nframes = (n - win) // hop + 1
    if nframes <= 0:
        return np.zeros((0, 0)), np.zeros(0)
    frames = np.lib.stride_tricks.sliding_window_view(pad, win)[::hop][:nframes]
    hann = np.hanning(win)[None, :]
    chunk = max(1, (1 << 20) // win)        # 每块约 2^20 采样（float64 约 8 MB）
    mag = np.empty((nframes, win // 2 + 1), dtype=np.float64)
    for s in range(0, nframes, chunk):
        e = min(nframes, s + chunk)
        mag[s:e] = np.abs(np.fft.rfft(frames[s:e] * hann, axis=1))
    freqs = np.fft.rfftfreq(win, d=1.0 / float(SR))
    return mag, freqs


def band_energy(mag, freqs, lo, hi):
    """频段能量包络：该频段内幅值平方和再开方。"""
    if mag.size == 0:
        return np.zeros(0)
    m = (freqs >= lo) & (freqs < hi)
    if not m.any():
        return np.zeros(mag.shape[0])
    return np.sqrt((mag[:, m] ** 2).sum(axis=1))


def onset_strength(env):
    """正差分（半波整流）+ 归一化。这就是"瞬态在哪"。"""
    if env.size < 2:
        return np.zeros(env.size)
    d = np.diff(env, prepend=env[:1])
    d[d < 0] = 0.0
    peak = float(d.max())
    return d / peak if peak > 0 else d


def _autocorr_bpm(ons, hop=HOP):
    """自相关给候选 BPM。只作为搜索起点，定稿交给等距回归。"""
    if ons.size < 16 or not np.any(ons > 0):
        return None
    a = ons - ons.mean()
    ac = np.correlate(a, a, mode="full")[len(a) - 1:]
    if ac[0] <= 0:
        return None
    ac = ac / ac[0]
    fps = float(SR) / float(hop)
    lo = max(1, int(math.floor(fps * 60.0 / BPM_MAX)))
    hi = min(len(ac) - 1, int(math.ceil(fps * 60.0 / BPM_MIN)))
    if hi <= lo:
        return None
    lag = lo + int(np.argmax(ac[lo:hi + 1]))
    return 60.0 * fps / float(lag)


def _onsets(ons, hop=HOP, thresh=0.18, min_gap_s=0.06):
    """挑瞬态峰（局部极大 + 阈值 + 最小间隔）。"""
    if ons.size < 3:
        return np.zeros(0)
    t = np.arange(ons.size) * (float(hop) / float(SR))
    peaks = []
    last = -1e9
    for i in range(1, ons.size - 1):
        v = float(ons[i])
        if v < thresh:
            continue
        if v < ons[i - 1] or v < ons[i + 1]:
            continue
        if t[i] - last < min_gap_s:
            continue
        peaks.append(t[i])
        last = t[i]
    return np.asarray(peaks, dtype=np.float64)


BPM_SWEEP = 30          # 候选细扫：hint ± 30 步
BPM_STEP = 0.001        # 每步 0.1%，合计 ±3%
# 三个倍频候选族：(周期倍数, 族名)。hint 来自自相关，强拍/半拍交替的音乐里自相关峰值
# 常落在 2T（重音隔一拍才出现），只在 hint±3% 内细扫就会静默锁成半速（实测 120 BPM
# 交替重音 -> bpm=60、confidence 0.976）。所以 hint/2、hint、hint*2 三族都要评估。
OCTAVE_FACTORS = ((0.5, "half"), (1.0, "base"), (2.0, "double"))


def _candidate_families(hint):
    """hint -> {族名: [候选 BPM]}。hint 非法时退回全区间粗扫（族名 sweep）。"""
    if not (hint > 0.0):
        return {"sweep": list(np.arange(BPM_MIN, BPM_MAX, 0.5))}
    fams = {}
    for factor, name in OCTAVE_FACTORS:
        center = float(hint) * float(factor)
        fams[name] = [center * (1.0 + k * BPM_STEP) for k in range(-BPM_SWEEP, BPM_SWEEP + 1)]
    return fams


def _eval_bpm(on, bpm, weak=None):
    """单个候选 BPM -> 评分 dict；不可用（命中太少/退化成不是网格）返回 None。

    on 是强瞬态池（定相位与命中率），weak 是弱瞬态池（算召回）。为什么不用命中率单量：
    半速网格的命中率恒为 1.0（每拍都有重音），完全看不出它漏掉了拍间的弱拍。这里改用
    网格 vs 弱池的 F1（precision = 命中拍数/拍数，recall = 被解释的弱瞬态/弱瞬态总数）：
    120 BPM 交替重音下 60 的网格 recall 只有 ~0.47，F1 掉到 0.64，120 则接近 1.0。
    """
    if bpm < BPM_MIN or bpm > BPM_MAX:
        return None
    T = 60.0 / bpm
    best = None
    # 相位：以第一个瞬态为锚，向前后各让一个周期，步长 T/40
    base = on[0] % T
    for j in range(40):
        phi = base + j * (T / 40.0)
        dur = float(on[-1]) + T
        n = int(math.floor((dur - phi) / T)) + 1
        if n < 4:
            continue
        grid = phi + T * np.arange(n)
        # 每个网格点上是否有瞬态（±25ms）
        k = np.searchsorted(on, grid)
        hit = 0
        err = []
        for gi, g in enumerate(grid):
            lo = max(0, k[gi] - 2)
            hi = min(len(on), k[gi] + 2)
            if lo >= hi:
                continue
            near = on[lo:hi]
            d = np.abs(near - g)
            m = int(np.argmin(d))
            if d[m] <= 0.025:
                hit += 1
                err.append(float(near[m]))
        rate = hit / float(n)
        if hit < 4:
            continue
        # 召回：弱池里**有多少个不同的瞬态**被这张网格解释掉了（逐点找最近弱瞬态）。
        # 分母是弱池总数而不是拍数：半速网格每拍都能命中，但拍间那半个弱拍它解释不了，
        # 于是 60 的召回 = 10/19 ≈ 0.53、120 的召回 = 19/19 = 1.0，倍频才分得开。
        cover = rate
        if weak is not None and len(weak) > 0:
            kw = np.searchsorted(weak, grid)
            explained = 0
            seen = set()
            for gi, g in enumerate(grid):
                lo = max(0, kw[gi] - 2)
                hi = min(len(weak), kw[gi] + 2)
                if lo >= hi:
                    continue
                d = np.abs(weak[lo:hi] - g)
                m = int(np.argmin(d))
                if float(d[m]) <= 0.025:
                    seen.add(lo + m)
            explained = len(seen)
            cover = explained / float(len(weak))
        # 回归：命中瞬态 -> 最近的网格序号，拟合 t = n*T + t0
        ns, ts = [], []
        for tt in err:
            nn = int(round((tt - phi) / T))
            ns.append(nn)
            ts.append(tt)
        ns_a = np.asarray(ns, dtype=np.float64)
        ts_a = np.asarray(ts, dtype=np.float64)
        if ns_a.size < 4 or np.ptp(ns_a) < 1:
            continue
        A = np.vstack([ns_a, np.ones_like(ns_a)]).T
        sol, _res, _rk, _sv = np.linalg.lstsq(A, ts_a, rcond=None)
        T_fit, t0_fit = float(sol[0]), float(sol[1])
        if T_fit <= 0:
            continue
        pred = ns_a * T_fit + t0_fit
        resid_ms = float(np.sqrt(np.mean((ts_a - pred) ** 2)) * 1000.0)
        # 综合分：网格 vs 弱池的 F1 - 残差惩罚（残差大说明"等距"这件事不成立）。
        # F1 = 2·(precision·recall)/(precision+recall)，precision 用命中率（拍上有没有重音），
        # recall 用弱池覆盖率（这张网格解释掉了多少个瞬态）。只在命中率上比，半速网格永远 1.0。
        prec = rate
        rec = cover
        f1 = 0.0 if prec + rec <= 0.0 else 2.0 * prec * rec / (prec + rec)
        score = f1 - min(0.5, resid_ms / 100.0) * 0.3
        cand = dict(score=score, hit_rate=rate, coverage=cover, f1=f1,
                    hit=hit, n=n, bpm_center=bpm, T=T_fit, t0=t0_fit, resid_ms=resid_ms)
        if best is None or cand["score"] > best["score"]:
            best = cand
    return best


def _pick_family(per_family):
    """三族比赛选优：先比「F1−残差」，打平再比召回（解释了多少弱瞬态）。

    召回这半句是半速锁定的解药：120 BPM 交替重音下，60 的网格每拍都命中但只解释
    一半瞬态（拍间那些弱拍被当成"额外噪声"），120 的网格全部解释。F1 已经把这个
    差异折进主分（实测 0.64 vs 0.97），这里的召回只作为同分兜底。
    """
    best = None
    for name, cand in per_family.items():
        if cand is None:
            continue
        if best is None:
            best = (name, cand)
            continue
        bname, bcand = best
        if cand["score"] > bcand["score"] + 0.05:
            best = (name, cand)
        elif cand["score"] < bcand["score"] - 0.05:
            continue
        elif cand["coverage"] > bcand["coverage"] + 1e-9:
            best = (name, cand)
        elif abs(cand["coverage"] - bcand["coverage"]) <= 1e-9 and (
                cand["hit"], cand["n"], cand["score"]) > (bcand["hit"], bcand["n"], bcand["score"]):
            best = (name, cand)
    return best


def _blend_scores(per_family):
    """每族的自报结果（bpm/confidence/残差/覆盖率），用来解释"为什么选了这个倍频"。"""
    out = {}
    for name, cand in sorted(per_family.items()):
        if cand is None:
            out[name] = None
            continue
        out[name] = dict(bpm=round(60.0 / cand["T"], 3),
                         confidence=round(cand["hit_rate"], 3),
                         f1=round(cand["f1"], 3),
                         residualMs=round(cand["resid_ms"], 2),
                         coverage=round(cand["coverage"], 3))
    return out


def fit_grid(onsets, bpm_hint=None, hop=HOP, weak_onsets=None):
    """等距网格最小二乘拟合 -> dict(bpm, T, t0, residual_ms, confidence, ...)。

    做法：候选周期分 hint/2、hint、hint*2 三个族，每族在 ±3% 内细扫（0.1% 步长），
    每个 T 再扫相位 phi；评分 = 网格与瞬态的 F1 - 残差惩罚（F1 的 precision 是命中率，
    recall 是弱池覆盖率）。三族按评分比赛，打平再用召回破同分，取最高分后，用命中
    瞬态做 t = n*T + t0 的线性回归得到精确 T 与 t0。

    weak_onsets 是低阈值瞬态池（analyze_samples 传入）：召回以它为准，好让"半速网格
    解释不了拍间弱拍"这件事真正参与比较。传 None 时退化为旧行为（召回用强池 = 命中率）。
    """
    if onsets.size < 4:
        return None
    on = onsets
    weak = weak_onsets if weak_onsets is not None else onsets
    hint = float(bpm_hint or 0.0)
    fams = _candidate_families(hint)
    per_family = {}
    for name, cands in fams.items():
        best = None
        for bpm in cands:
            cand = _eval_bpm(on, bpm, weak=weak)
            if cand is None:
                continue
            if best is None or cand["score"] > best["score"]:
                best = cand
        per_family[name] = best
    top = _pick_family(per_family)
    if top is None:
        return None
    family, cand = top
    bpm_fit = 60.0 / cand["T"]
    return dict(bpm=round(bpm_fit, 3), T=round(cand["T"], 5),
                t0=round(cand["t0"], 4), residualMs=round(cand["resid_ms"], 2),
                confidence=round(float(cand["hit"]) / float(max(1, cand["n"])), 3),
                matched=int(cand["hit"]), beats=int(cand["n"]),
                hint=round(hint, 3), family=family,
                familyScores=_blend_scores(per_family))


def classify_hits(mag, freqs, beats, hop=HOP):
    """每个节拍点附近找三频段最强的那一段 -> {t, s, k}。"""
    if mag.size == 0 or not len(beats):
        return []
    envs = [(name, band_energy(mag, freqs, lo, hi)) for name, lo, hi in BANDS]
    hop_s = float(hop) / float(SR)
    out = []
    for b in beats:
        i0 = max(0, int(round((b - 0.06) / hop_s)))
        i1 = min(max(len(e) for _n, e in envs), int(round((b + 0.06) / hop_s)) + 1)
        if i1 <= i0:
            continue
        peak = 0.0
        peak_name = "kick"
        for name, env in envs:
            seg = env[i0:i1]
            if seg.size == 0:
                continue
            v = float(seg.max())
            if v > peak:
                peak, peak_name = v, name
        out.append(dict(t=round(float(b), 3), s=round(peak, 4), k=peak_name))
    return out


def rms_curve(x, sr=SR, win_s=0.5):
    """0.5s RMS 曲线（给段落切分与"哪段能量最高"用）。"""
    n = max(1, int(round(win_s * sr)))
    if len(x) < n:
        return []
    k = len(x) // n
    blk = x[:k * n].reshape(k, n)
    env = np.sqrt((blk ** 2).mean(axis=1))
    return [dict(t=round(i * win_s, 2), v=round(float(v), 5)) for i, v in enumerate(env)]


def sections_from_rms(rms, floor=0.35, high=0.8):
    """按能量分位切段落：低 < high*中位数 为 breakdown，高 > high 分位为 climax。"""
    if not rms:
        return []
    vs = np.asarray([r["v"] for r in rms], dtype=np.float64)
    med = float(np.median(vs)) or 1e-9
    kinds = []
    for v in vs:
        r = float(v) / med
        if r < floor:
            kinds.append("breakdown")
        elif r > 1.0 + high:
            kinds.append("climax")
        else:
            kinds.append("body")
    out = []
    start = rms[0]["t"]
    cur = kinds[0]
    for i in range(1, len(rms)):
        if kinds[i] != cur:
            out.append(dict(start=start, end=rms[i - 1]["t"] + 0.5, kind=cur))
            start, cur = rms[i]["t"], kinds[i]
    out.append(dict(start=start, end=rms[-1]["t"] + 0.5, kind=cur))
    return out


def analyze_samples(x, sr=SR, *, fps=30, hop=HOP, bpm_hint=None, source=""):
    """核心：一段单声道/立体声信号 -> beat_data 字典（不碰文件、不碰 ffmpeg）。

    纯函数（除了 numpy），selfcheck 可以直接喂合成 click track 断言精度。
    """
    # 采样率非法时不要抛裸异常：sr=0 是 ZeroDivisionError、sr=-1 是 numpy 的
    # "must be non-negative"。本函数是文档声明的公开纯函数（selfcheck 直接喂合成信号），
    # 与已有的 ok/why 失败路径保持同口径——给出可读原因，而不是栈回溯。
    try:
        sr_f = float(sr)
    except (TypeError, ValueError):
        sr_f = 0.0
    if not (sr_f > 0) or not np.isfinite(sr_f):
        return dict(version=1, source=source, sr=SR, fps=int(fps), bpm=0.0,
                    t0=0.0, T=0.0, residualMs=0.0, confidence=0.0,
                    beats=[], bars=[], hits=[], rms=np.zeros(0), sections=[], ok=False,
                    why="采样率非法（sr=%r）：必须是正有限数" % (sr,))
    x = _mono(x)
    x = _resample(x, sr_f, SR)
    mag, freqs = _stft_mag(x, hop=hop)
    # 能量曲线与段落切分**不依赖节拍**：氛围乐/纯人声没有鼓点，但"哪里起来了"
    # 恰恰是这类片子唯一能拿到的结构信息。所以先算，两条失败路径都带上它。
    rms = rms_curve(x)
    sections = sections_from_rms(rms)
    if mag.shape[0] < 8:
        return dict(version=1, source=source, sr=SR, fps=int(fps), bpm=0.0,
                    t0=0.0, T=0.0, residualMs=0.0, confidence=0.0,
                    beats=[], bars=[], hits=[], rms=rms, sections=sections, ok=False,
                    why="音频太短（不足 8 帧 STFT），无法估节拍")
    # 三频段瞬态之和作为总 onset（低频给 kick，中频给 snare，高频给 hihat）
    bands = {name: band_energy(mag, freqs, lo, hi) for name, lo, hi in BANDS}
    env = sum(bands.values())
    ons = onset_strength(env)
    onsets = _onsets(ons, hop=hop)
    # 网格候选只认强瞬态（契约不变），但评分要能看到**弱拍**：强拍/半拍交替时弱拍
    # 的 onset 强度常低于 0.18（实测 120 BPM 交替重音弱拍峰值 0.15），只进强池就会
    # 让半速网格"每拍都有重音"。弱池只用于评分/覆盖，不改变 beats 的相位锚点。
    weak_onsets = _onsets(ons, hop=hop, thresh=ONSET_WEAK)
    hint = bpm_hint if bpm_hint else _autocorr_bpm(ons, hop=hop)
    fit = fit_grid(onsets, bpm_hint=hint, hop=hop, weak_onsets=weak_onsets)
    if fit is None:
        return dict(version=1, source=source, sr=SR, fps=int(fps), bpm=0.0,
                    t0=0.0, T=0.0, residualMs=0.0, confidence=0.0,
                    beats=[], bars=[], hits=[],
                    rms=rms, sections=sections, ok=False,
                    why="找不到稳定的等距网格（可能没有明确鼓点）")
    T = float(fit["T"])
    t0 = float(fit["t0"])
    dur = float(len(x)) / float(SR)
    nbeats = int(math.floor((dur - t0) / T)) + 1 if T > 0 else 0
    beats = [round(t0 + i * T, 3) for i in range(max(0, nbeats))]
    # 小节：4/4 默认；bar 的相位与拍相位一致（小节线落在第 0 拍）
    bars = [round(t0 + i * 4 * T, 3) for i in range(max(0, nbeats // 4))]
    return dict(version=1, source=source, sr=SR, fps=int(fps),
                bpm=float(fit["bpm"]), t0=round(t0, 4), T=round(T, 5),
                residualMs=float(fit["residualMs"]),
                confidence=float(fit["confidence"]),
                # 倍频候选族的比赛结果：选中的族 + 每族自报 bpm/confidence/残差/覆盖率。
                # 报告出来才能一眼看出"这次是不是从半速族救回来的"（旧版只有 confidence，
                # 半速锁定时它照样 0.976，看不出问题）。
                hint=float(fit.get("hint") or 0.0), family=str(fit.get("family") or ""),
                familyScores=fit.get("familyScores") or {},
                beats=beats, bars=bars,
                hits=classify_hits(mag, freqs, beats, hop=hop),
                rms=rms, sections=sections, ok=True)


def analyze_file(path, *, fps=30, bpm_hint=None):
    """文件入口。统一走 filmkit.decode_pcm（它自己处理 wav 与 ffmpeg 两条路）。"""
    import filmkit as K
    pcm = K.decode_pcm(str(path), sr=SR, channels=1)
    data = analyze_samples(pcm, SR, fps=fps, bpm_hint=bpm_hint,
                           source=os.path.abspath(str(path)))
    return data


# ============================================================================
# 自测：交替重音的倍频陷阱回归（不查文件、不碰 ffmpeg）
# ============================================================================
def _click_track(bpm, dur=10.0, sr=SR, accent_every=2):
    """合成 click track：每拍一个 click，accent_every 拍一个更响的低频重音。

    为什么单独造这个信号：真实音乐里"强拍/半拍交替"很常见，自相关会把周期锁到 2T 上；
    这是 fit_grid 半速锁定的最小复现（120 BPM 交替重音曾被判成 60 BPM）。
    """
    n = int(sr * dur)
    x = np.zeros(n)
    T = 60.0 / float(bpm)
    step = max(1, int(accent_every))
    t, k = 0.0, 0
    while t < dur - 0.05:
        i = int(t * sr)
        ln = int(0.02 * sr)
        if i + ln < n:
            tt = np.arange(ln) / float(sr)
            env = np.exp(-tt / 0.004)
            strong = (k % step == 0)
            freq = 120.0 if strong else 800.0
            amp = 1.0 if strong else 0.55
            x[i:i + ln] += amp * env * np.sin(2 * np.pi * freq * tt)
        t += T
        k += 1
    return x


def selftest() -> int:
    """beatgrid 自带自检：倍频陷阱回归 + 失败路径可读。"""
    checks = []

    def ck(name, cond, detail=""):
        checks.append((str(name), bool(cond), str(detail)))

    x120 = _click_track(120.0, dur=10.0, accent_every=2)
    d120 = analyze_samples(x120, SR, fps=30)
    ck("120 BPM 交替重音不被锁成半速", d120.get("ok") is True
       and abs(float(d120.get("bpm") or 0.0) - 120.0) < 1.0,
       "bpm=%r family=%r familyScores=%r" % (d120.get("bpm"), d120.get("family"),
                                             d120.get("familyScores")))
    ck("网格残差 < 20 ms", float(d120.get("residualMs") or 999.0) < 20.0,
       "resid=%.2f ms" % float(d120.get("residualMs") or 0.0))
    x90 = _click_track(90.0, dur=10.0, accent_every=2)
    d90 = analyze_samples(x90, SR, fps=30)
    ck("90 BPM 交替重音不被锁成半速", d90.get("ok") is True
       and abs(float(d90.get("bpm") or 0.0) - 90.0) < 1.0, "bpm=%r" % (d90.get("bpm"),))
    clean = _click_track(120.0, dur=10.0, accent_every=1)
    dc = analyze_samples(clean, SR, fps=30)
    ck("匀速重音仍是 120 BPM（倍频族不误判）", dc.get("ok") is True
       and abs(float(dc.get("bpm") or 0.0) - 120.0) < 1.0, "bpm=%r family=%r"
       % (dc.get("bpm"), dc.get("family")))
    dz = analyze_samples(np.zeros(SR * 6), SR, fps=30)
    ck("静音必须 ok=false 且给原因", dz.get("ok") is False and bool(dz.get("why")),
       str(dz.get("why")))
    bad = analyze_samples(np.zeros(1000), 0, fps=30)
    ck("非法采样率必须 ok=false 且给原因", bad.get("ok") is False and bool(bad.get("why")),
       str(bad.get("why")))

    ok = 0
    for name, cond, detail in checks:
        print("%s  %-38s %s" % ("PASS" if cond else "FAIL", name, detail))
        ok += 1 if cond else 0
    print("-" * 60)
    print("beatgrid selftest: %d/%d PASS" % (ok, len(checks)))
    return 0 if ok == len(checks) else 1


def main(argv=None):
    """CLI 只提供 --selftest：正式入口是 analyze_file（render.py --stage beats 调用）。"""
    import argparse
    ap = argparse.ArgumentParser(prog="beatgrid.py", description="音乐节拍网格分析（纯 numpy）")
    ap.add_argument("--selftest", action="store_true", help="跑自检（合成交替重音信号回归）")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
