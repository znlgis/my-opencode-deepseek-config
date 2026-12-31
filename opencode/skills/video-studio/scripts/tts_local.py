# -*- coding: utf-8 -*-
"""tts_local.py — 可选本地 TTS 后端（不默认启用；edge 仍是默认）与配音时长适配。

为什么要有它
------------
整条旁白链路目前默认只挂 edge-tts（非官方在线端点）。离线/内网/对隐私敏感的
项目需要一个"完全在本机"的可选后端；但本项目坚持零重型依赖，所以这里**不引入
任何 Python 第三方 TTS 库**，只提供一个通用命令模板后端 + 对 piper / kokoro CLI
的尽力探测：

  * 默认后端仍是 edge，本模块只是注册到 filmkit.TTS_BACKENDS 的可选项；
  * 任何命令都不在本机存在时，报清晰错误（KnownCallError），不静默降级、不联网；
  * 本地引擎没有词级时间戳：words 返回空表且 words_ok=False（诚实标注，不伪造）。

怎么启用（任选其一，按优先级）
------------------------------
1. 环境变量命令模板（最直接）::

       # Windows PowerShell 例：piper 自行下载模型后
       $env:VS_TTS_LOCAL_CMD = 'C:\\tools\\piper.exe --model C:\\models\\zh_CN-huayan-medium.onnx --output_file {out}'
       python render.py --script film.json --stage tts      # film.json: "tts": {"backend": "local"}

   Linux/macOS 同理：export VS_TTS_LOCAL_CMD='piper --model ... --output_file {out}'。
2. 每项目配置文件 <work>/tts_local.json（随项目走，不污染环境变量）::

       {"cmd": ["piper", "--model", "models/zh_CN-huayan-medium.onnx", "--output_file", "{out}"],
        "engine": "piper", "timeout": 300, "voices": {"zh_CN-huayan-medium": "models/zh_CN-huayan-medium.onnx"}}

   写完文件后 film.json 里 "tts": {"backend": "local"} 即可；若用 "local:piper" /
   "local:kokoro"，则只尝试对应引擎（优先级：显式 cmd > 该引擎环境变量命令 >
   work/tts_local.json 的 cmd > 自动探测）。

命令模板占位符（字符串模板按 shell 词法拆成 argv，列表模板逐项替换；**不经过 shell**）::

    {out}     输出音频路径（自动提供；WAV 容器最稳，推荐命令写 WAV）
    {text}    朗读文本（文本里含空格/引号时用列表模板或让文本走 stdin）
    {voice}   声线 id（film.json 的 voice / voice_plan 里那一把）
    {rate}    {pitch}    {volume}   原始参数串（如 +0% / +0Hz / +0%）
    {wav}     同 {out}
    {stdin}   不占位：模板里没有 {text} 时，文本以 UTF-8 写入子进程 stdin

自动探测（尽力而为，模板可按你的 CLI 版本用环境变量覆盖）：
  * piper：找到 piper 可执行文件，且模型来自 VS_PIPER_MODEL / work 配置 voices[voice] /
    voice 本身是 .onnx 路径 / 配置 piper.model。命令：piper --model <model> --output_file {out}
  * kokoro：找到 kokoro 可执行文件，命令：kokoro --voice {voice} --output {out}
    （不同 kokoro CLI 参数不一致；探测不适用时请显式配 VS_KOKORO_CMD / VS_TTS_LOCAL_CMD）

时长适配（为未来配音线准备；纯函数，不调用任何引擎）
--------------------------------------------------
fit_tts_to_slot(actual_s, target_s, ...) 给"一句 TTS 实测时长 vs 字幕/镜头目标槽位"
算出该接受、变速还是重新合成：
  * 定义 ratio = target / actual（目标/实际）；变速播放因子 = actual / target = 1 / ratio
  * |actual - target| <= tolerance_s 或比值在 [1/1.02, 1.02] 内 -> accept
  * ratio 在 [min_stretch, max_stretch] 内 -> stretch：按 ratio 缩放时间轴，
    word_time_scale = ratio（词级时间戳同乘）
  * 超出范围 -> regen：给 TTS 的 rate 建议 = (actual/target - 1) * 100%（约等于变速
    所需百分比），单次步长受 max_step_pct 限制，最多 max_regens 次；rate 总上限
    [rate_min_pct, rate_max_pct]
  * target_s / actual_s 非正或非有限 -> ValueError（不静默返回）
公式与示例见 references/audio.md「本地 TTS 后端与配音时长适配」。

许可说明：原创实现（净室重写）；"可选本地 TTS 后端 + 时长适配"的机制思路参考了
VideoLingo（Apache-2.0）、YouDub-Desktop（Apache-2.0）与 huashu-motion（MIT）的
公开文档，未复制其代码。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shlex
import shutil
import subprocess
import wave

SCHEMA = 1
BACKEND_NAMES = ("local", "local:piper", "local:kokoro")
CONFIG_FILE = "tts_local.json"
ENV_CMD = "VS_TTS_LOCAL_CMD"
ENV_PIPER_CMD = "VS_PIPER_CMD"
ENV_KOKORO_CMD = "VS_KOKORO_CMD"
ENV_PIPER_MODEL = "VS_PIPER_MODEL"
ENV_TIMEOUT = "VS_TTS_LOCAL_TIMEOUT"
DEFAULT_TIMEOUT = 300.0
_PLACEHOLDERS = ("out", "wav", "text", "voice", "rate", "pitch", "volume")


def _known_error(msg):
    """抛确定性失败（缺配置/缺可执行文件/命令失败等）：filmkit 只释放 claim，不写 unknown。"""
    try:
        import callledger as _CL                            # noqa: PLC0415
        raise _CL.KnownCallError(msg)
    except ImportError:
        raise RuntimeError(msg) from None


def _work_dir_for(out_mp3):
    """TTS 输出 <work>/tts/<id>.mp3 -> <work>；其它路径 -> 输出所在目录。"""
    d = os.path.dirname(os.path.abspath(str(out_mp3 or "x")))
    if os.path.basename(d) == "tts":
        return os.path.dirname(d)
    return d


def load_work_config(out_path):
    """读 <work>/tts_local.json（不存在/坏 JSON 返回 {}；坏 JSON 由调用方报清楚）。"""
    work = _work_dir_for(out_path)
    p = os.path.join(work, CONFIG_FILE)
    if not os.path.isfile(p):
        return {}, p
    try:
        with open(p, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as exc:                                # noqa: BLE001
        _known_error("本地 TTS 配置读不了：%s（%s）" % (p, exc))
    if not isinstance(doc, dict):
        _known_error("本地 TTS 配置必须是 JSON 对象：%s" % p)
    return doc, p


def config_fingerprint(out_path):
    """本地后端配置指纹（进请求键/回执）：命令模板/引擎/模型配置变了，请求键就变。

    只看"会改变合成结果"的部分：cmd/engine/voices，时间戳与 timeout 不进指纹。
    """
    cfg, _p = load_work_config(out_path)
    parts = {
        "env_cmd": (os.environ.get(ENV_CMD) or "").strip(),
        "env_piper": (os.environ.get(ENV_PIPER_CMD) or "").strip(),
        "env_kokoro": (os.environ.get(ENV_KOKORO_CMD) or "").strip(),
        "env_piper_model": (os.environ.get(ENV_PIPER_MODEL) or "").strip(),
        "cfg": {k: cfg.get(k) for k in ("cmd", "engine", "voices", "piper", "kokoro")
                if cfg.get(k) not in (None, "")},
    }
    body = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _as_template(value):
    """命令模板：list/tuple -> [str]；JSON 数组字符串 -> [str]；普通字符串 -> 拆词后的 [str]。

    为什么不用 shell=True：项目/环境变量里的命令模板若经 shell 解释，路径空格、引号、
    元字符都会变成注入/行为漂移面。这里只做词法拆分 -> argv 直传。
    Windows 上 posix=False 会保留引号，拆完再剥掉成对的外层引号（"C:\\Program Files\\x.exe"）。
    """
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    if isinstance(value, str) and value.strip():
        s = value.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                arr = json.loads(s)
                if isinstance(arr, list) and all(isinstance(x, (str, int, float)) for x in arr):
                    return [str(x) for x in arr]
            except ValueError:
                pass
        try:
            if os.name == "nt":
                toks = shlex.split(s, posix=False)
                out = []
                for tok in toks:
                    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                        tok = tok[1:-1]
                    out.append(tok)
                return out
            return shlex.split(s, posix=True)
        except ValueError as exc:
            _known_error("本地 TTS 命令模板引号不配对：%s（%s）" % (value, exc))
    return []


def _resolve_piper_model(voice, cfg):
    """piper 模型路径：voice 是 .onnx / 配置 voices[voice] / piper.model / 环境变量。"""
    v = str(voice or "").strip()
    cands = []
    if v.lower().endswith(".onnx"):
        cands.append(v)
    voices = cfg.get("voices") if isinstance(cfg.get("voices"), dict) else {}
    if v and isinstance(voices.get(v), str):
        cands.append(voices[v])
    piper_cfg = cfg.get("piper") if isinstance(cfg.get("piper"), dict) else {}
    if piper_cfg.get("model"):
        cands.append(str(piper_cfg["model"]))
    if voices.get("default"):
        cands.append(str(voices["default"]))
    if (os.environ.get(ENV_PIPER_MODEL) or "").strip():
        cands.append(os.environ[ENV_PIPER_MODEL].strip())
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ""


def _auto_piper(voice, cfg):
    exe = shutil.which("piper")
    if not exe:
        return None, "PATH 里没有 piper"
    model = _resolve_piper_model(voice, cfg)
    if not model:
        return None, ("找到 piper 但没有模型：请设置 %s、在 work/%s 的 piper.model / "
                      "voices[voice] 指定 .onnx 模型，或直接用 %s 配完整命令"
                      % (ENV_PIPER_MODEL, CONFIG_FILE, ENV_CMD))
    return [exe, "--model", model, "--output_file", "{out}"], "auto:piper"


def _auto_kokoro(voice, cfg):
    exe = shutil.which("kokoro") or shutil.which("kokoro-tts")
    if not exe:
        return None, "PATH 里没有 kokoro / kokoro-tts"
    return [exe, "--voice", "{voice}", "--output", "{out}"], "auto:kokoro"


def resolve_command(out_path, voice="", engine_hint=""):
    """解析本次要执行的本地命令：返回 {argv, engine, source, timeout, stdin_text}。

    优先级：显式 env 命令（VS_TTS_LOCAL_CMD，引擎专属 VS_PIPER_CMD/VS_KOKORO_CMD）
    -> work/tts_local.json 的 cmd -> 自动探测。全部不可用 -> KnownCallError（带指引）。
    """
    hint = str(engine_hint or "").strip().lower()
    cfg, cfg_path = load_work_config(out_path)
    try:
        timeout = float(cfg.get("timeout") or os.environ.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    if not math.isfinite(timeout) or timeout <= 0:
        timeout = DEFAULT_TIMEOUT
    template, engine, source = [], "", ""
    env_cmd = (os.environ.get(ENV_CMD) or "").strip()
    if env_cmd:
        template, engine, source = _as_template(env_cmd), (hint or "generic"), "env:" + ENV_CMD
    if not template and hint in ("piper", "kokoro"):
        env_specific = (os.environ.get(ENV_PIPER_CMD if hint == "piper" else ENV_KOKORO_CMD)
                        or "").strip()
        if env_specific:
            template, engine, source = _as_template(env_specific), hint, "env:" + (
                ENV_PIPER_CMD if hint == "piper" else ENV_KOKORO_CMD)
    if not template and cfg.get("cmd"):
        cfg_engine = str(cfg.get("engine") or hint or "generic").strip().lower()
        if not hint or cfg_engine == hint or cfg_engine == "generic":
            template = _as_template(cfg["cmd"])
            engine, source = cfg_engine, "work:%s" % CONFIG_FILE
    if not template:
        # 自动探测：hint 指定只试那一个；否则 piper 优先、kokoro 次之
        tries = [hint] if hint in ("piper", "kokoro") else ["piper", "kokoro"]
        reasons = []
        for name in tries:
            got, why = _auto_piper(voice, cfg) if name == "piper" else _auto_kokoro(voice, cfg)
            if got:
                template, engine, source = got, name, why
                break
            reasons.append(why)
        if not template:
            _known_error(
                "没有可用的本地 TTS 后端（%s）。可选做法：\n"
                "  1) 设置环境变量 %s 为命令模板，例如：piper --model <model.onnx> --output_file {out}\n"
                "  2) 在 work/%s 写 {\"cmd\": [...], \"engine\": \"piper\"}（%s）\n"
                "  3) 安装 piper（%s=模型路径）或 kokoro CLI 让自动探测生效\n"
                "  4) 或改回 edge：tts.backend 不写 / 写 \"edge\""
                % ("；".join(reasons) or "无原因", ENV_CMD, CONFIG_FILE, cfg_path, ENV_PIPER_MODEL))
    return {"argv": list(template), "engine": engine, "source": source,
            "timeout": timeout, "config_path": cfg_path}


def _build_argv(template, values):
    """替换模板占位符；返回 (argv, uses_text_placeholder)。不经过 shell，避免注入。"""
    def sub(s):
        out = str(s)
        for k in _PLACEHOLDERS:
            if "{" + k + "}" in out:
                out = out.replace("{" + k + "}", str(values.get(k, "")))
        return out
    argv = [sub(x) for x in template]
    uses_text = any(("{" + k + "}") in str(x) for x in template for k in ("text",))
    return argv, uses_text


def _wav_info(path):
    """标准库读 WAV：返回 (采样率, 帧数, 声道, 位宽) 或 None。"""
    try:
        with wave.open(path, "rb") as w:
            return (int(w.getframerate()), int(w.getnframes()), int(w.getnchannels()),
                    int(w.getsampwidth()))
    except Exception:                                       # noqa: BLE001
        return None


def _wav_trim_and_write(src, dst, trim_db=-42.0, keep_ms=80):
    """纯 stdlib+numpy 的 WAV 去首尾静音（不依赖 ffmpeg），返回 (dst, dur_s, trimmed)。"""
    import numpy as np                                        # noqa: PLC0415
    with wave.open(src, "rb") as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        return None
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    th = 10 ** (float(trim_db) / 20.0)
    idx = np.where(np.abs(pcm) > th)[0]
    if idx.size == 0:
        a, b = 0, len(pcm)
    else:
        keep = int(sr * float(keep_ms) / 1000.0)
        a = max(0, int(idx[0]) - keep)
        b = min(len(pcm), int(idx[-1]) + keep)
    keep_pcm = pcm[a:b] if b > a else pcm
    out = np.clip(keep_pcm * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(dst, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(out.tobytes())
    return dst, len(keep_pcm) / float(sr), True


def synthesize(text, out_mp3, *, voice="", rate="+0%", pitch="+0Hz", volume="+0%",
               trim=True, trim_db=-42.0, words=False, backend="local", out_hint=""):
    """命令模板执行 + 输出核验 + 可选 WAV 裁剪；返回协议行（不含 filmkit 的元数据字段）。

    本地引擎不提供词级时间戳：words 恒为空表，words_ok=False（诚实标注）。
    """
    engine_hint = ""
    if str(backend or "").startswith("local:"):
        engine_hint = str(backend).split(":", 1)[1].strip().lower()
    info = resolve_command(out_mp3, voice=voice, engine_hint=engine_hint)
    wav_out = out_hint or (os.path.splitext(str(out_mp3))[0] + ".local.wav")
    mp3_out = str(out_mp3)
    values = {"out": wav_out, "wav": wav_out, "text": str(text), "voice": str(voice or ""),
              "rate": str(rate or ""), "pitch": str(pitch or ""),
              "volume": str(volume or "")}
    argv, uses_text = _build_argv(info["argv"], values)
    exe = argv[0] if argv else ""
    if exe and not (os.path.isabs(exe) or os.sep in exe or (os.altsep and os.altsep in exe)):
        found = shutil.which(exe)
        if not found:
            _known_error("本地 TTS 命令不存在：%r（检查 %s / work/%s 的 cmd）"
                         % (exe, ENV_CMD, CONFIG_FILE))
        argv[0] = found
    elif exe and not os.path.exists(exe):
        _known_error("本地 TTS 命令不存在：%s（检查 %s / work/%s 的 cmd）"
                     % (exe, ENV_CMD, CONFIG_FILE))
    d = os.path.dirname(os.path.abspath(wav_out))
    if d:
        os.makedirs(d, exist_ok=True)
    part = wav_out + ".part"
    # 模板写了 {out}，替换时已经指向 wav_out；但 part 隔离无法通过占位符表达：
    # 为了"失败不留半截可用产物被后续误判"，执行前删旧 part，执行后校验大小再发布。
    for stale in (part, wav_out, mp3_out):
        try:
            if os.path.exists(stale):
                os.remove(stale)
        except OSError:
            pass
    try:
        proc = subprocess.run(
            argv,
            input=(None if uses_text else str(text).encode("utf-8")),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=float(info["timeout"]))
    except FileNotFoundError as exc:
        _known_error("本地 TTS 命令无法启动（%s）：%s" % (type(exc).__name__, exc))
    except subprocess.TimeoutExpired:
        _known_error("本地 TTS 命令超时（%ss）：%s（可调 %s 或 work/%s 的 timeout）"
                     % (info["timeout"], " ".join(argv[:3]), ENV_TIMEOUT, CONFIG_FILE))
    except OSError as exc:
        _known_error("本地 TTS 命令启动失败（%s）：%s" % (type(exc).__name__, exc))
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        _known_error("本地 TTS 命令退出码 %d：%s（stderr: %s）"
                     % (proc.returncode, " ".join(argv[:4]), err[-300:] or "-"))
    produced = ""
    for cand in (wav_out, mp3_out):
        if os.path.isfile(cand) and os.path.getsize(cand) > 64:
            produced = cand
            break
    if not produced:
        _known_error("本地 TTS 命令没有产出有效音频（期望 %s 或 %s；检查模板里的 {out} 占位符）"
                     % (wav_out, mp3_out))
    # WAV：标准库可测时长/裁剪，不需要 ffmpeg；其它容器回退到 filmkit（ffmpeg）
    winfo = _wav_info(produced)
    row = {"path": produced, "trimmed": False, "words": [], "words_ok": False,
           "backend": str(backend or "local"), "local_engine": info["engine"],
           "local_cmd_source": info["source"]}
    if winfo is not None:
        sr, n, ch, _sw = winfo
        dur = n / float(sr) if sr else 0.0
        if trim:
            try:
                trimmed_path, t_dur, _t = _wav_trim_and_write(
                    produced, os.path.splitext(str(out_mp3))[0] + ".trim.wav",
                    trim_db=trim_db)
            except Exception:                               # noqa: BLE001 —— numpy 缺失等：不裁剪，如实标 False
                trimmed_path, t_dur = None, None
            if trimmed_path:
                row["path"] = trimmed_path
                row["dur"] = round(float(t_dur), 4)
                row["dur_raw"] = round(float(dur), 4)
                row["trimmed"] = True
                row["mp3"] = out_mp3
            else:
                row["dur"] = round(float(dur), 4)
        else:
            row["dur"] = round(float(dur), 4)
        return row
    try:
        import filmkit as _K                                # noqa: PLC0415
        pcm = _K.decode_pcm(produced)
        raw_dur = len(pcm) / float(_K.SR)
        if trim:
            a, b = _K.trim_silence_bounds(pcm, thresh_db=trim_db)
            keep = pcm[a:b] if b > a else pcm
            wpath = os.path.splitext(str(out_mp3))[0] + ".trim.wav"
            _K.wav_write(wpath, keep)
            row.update(path=wpath, mp3=out_mp3, dur=round(len(keep) / float(_K.SR), 4),
                       dur_raw=round(raw_dur, 4), trimmed=True)
        else:
            row["dur"] = round(raw_dur, 4)
        return row
    except Exception as exc:                                # noqa: BLE001
        _known_error("本地 TTS 输出了非 WAV 音频（%s），但无法用 ffmpeg 解码测时长：%s"
                     % (os.path.basename(produced), exc))


def tts(text, out_mp3, *, voice="", rate="+0%", pitch="+0Hz", volume="+0%",
        trim=True, trim_db=-42.0, words=False, backend="local", **kw):
    """filmkit.TTS_BACKENDS 协议实现：fn(text, out_mp3, *, voice, rate, pitch, volume,
    trim, trim_db, words) -> dict。缺配置/缺命令/命令失败抛 KnownCallError（可安全重试）。"""
    return synthesize(text, out_mp3, voice=voice, rate=rate, pitch=pitch, volume=volume,
                      trim=trim, trim_db=trim_db, words=words, backend=backend)


def ensure_registered(filmkit_module=None):
    """把 local / local:piper / local:kokoro 注册到 filmkit.TTS_BACKENDS（幂等）。

    filmkit 在本模块首次被选中时才调用它（懒注册），因此 edge 默认路径完全不受影响；
    重复调用不会覆盖已有实现。
    """
    if filmkit_module is None:
        import filmkit as filmkit_module                       # noqa: PLC0415
    if not hasattr(filmkit_module, "TTS_BACKENDS"):
        return []
    reg = getattr(filmkit_module, "register_tts_backend", None)
    added = []
    for name in BACKEND_NAMES:
        if name in filmkit_module.TTS_BACKENDS:
            continue
        if callable(reg):
            reg(name, tts, note="tts_local:%s" % name)
            added.append(name)
    return added


def backend_available(backend="local", voice=""):
    """探测某本地后端当前是否可用（不执行合成）：{ok, engine, source, reason}。"""
    hint = ""
    if str(backend or "").startswith("local:"):
        hint = str(backend).split(":", 1)[1].strip().lower()
    try:
        info = resolve_command("tts_local_probe.mp3", voice=voice, engine_hint=hint)
        return {"ok": True, "engine": info["engine"], "source": info["source"], "reason": ""}
    except Exception as exc:                                # noqa: BLE001
        return {"ok": False, "engine": hint or "local", "source": "", "reason": str(exc)}


# ---------------------------------------------------------------- 配音时长适配（纯函数）
RATE_MIN_PCT = -30.0
RATE_MAX_PCT = 50.0
MAX_STEP_PCT = 25.0


def _finite_pos(v, name):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字，收到 %r" % (name, v)) from None
    if not math.isfinite(f) or f <= 0:
        raise ValueError("%s 必须是正的有限秒数，收到 %r" % (name, v))
    return f


def fit_tts_to_slot(actual_s, target_s, *, tolerance_s=0.08, ratio_tolerance=1.02,
                    min_stretch=0.80, max_stretch=1.25, max_step_pct=MAX_STEP_PCT,
                    rate_min_pct=RATE_MIN_PCT, rate_max_pct=RATE_MAX_PCT,
                    max_regens=3, words=None):
    """一句 TTS 实测时长 -> 对目标槽位（字幕/镜头/配音窗口）的适配计划（纯函数）。

    公式（全部可复算）::

        ratio          = target_s / actual_s        # 目标/实际；时间轴缩放因子
        speed_factor   = actual_s / target_s        # 播放速度因子（= 1/ratio）
        rate_pct       = (speed_factor - 1) * 100   # 给 TTS 的语速调整建议（近似线性）
        word_time_scale= ratio                       # 变速后词级时间戳同乘

    决策：
      1. |actual - target| <= tolerance_s 或 1/ratio_tol <= ratio <= ratio_tol  -> accept
      2. min_stretch <= ratio <= max_stretch 且不在容差内 -> stretch：
         stretch_ratio 取夹紧后的 ratio，时间轴直接按它缩放（不重新合成）
      3. 其余 -> regen：按 rate_pct 夹到 [rate_min_pct, rate_max_pct]，再按
         max_step_pct 拆成最多 max_regens 步的累计目标（如 +40% 建议分两步 +25%/+40%），
         每步重新合成后用实测时长再调 fit_tts_to_slot。
    边界：actual_s / target_s 必须为正有限数；参数非法抛 ValueError。

    返回 dict（含公式字段与 human 说明）；words 给定时附带缩放后的词表
    scaled_words（不修改入参）。
    """
    actual = _finite_pos(actual_s, "actual_s")
    target = _finite_pos(target_s, "target_s")
    tol = max(0.0, float(tolerance_s))
    rtol = max(1.0, float(ratio_tolerance))
    lo = min(1.0, float(min_stretch))
    hi = max(1.0, float(max_stretch))
    if not (lo > 0 and hi >= lo):
        raise ValueError("min_stretch/max_stretch 非法：%r/%r" % (min_stretch, max_stretch))
    rmin, rmax = float(rate_min_pct), float(rate_max_pct)
    if rmin > 0 or rmax < 0:
        raise ValueError("rate 区间必须覆盖 0：%r..%r" % (rate_min_pct, rate_max_pct))
    n_reg = max(1, int(max_regens))
    step = max(0.0, float(max_step_pct))
    diff = target - actual
    ratio = target / actual
    speed_factor = actual / target
    rate_raw = (speed_factor - 1.0) * 100.0
    out = {"actual_s": round(actual, 4), "target_s": round(target, 4),
           "diff_s": round(diff, 4), "ratio": round(ratio, 6),
           "speed_factor": round(speed_factor, 6),
           "rate_pct": round(rate_raw, 2), "tolerance_s": round(tol, 4),
           "ratio_tolerance": round(rtol, 4),
           "within_tolerance": bool(abs(diff) <= tol or (1.0 / rtol) <= ratio <= rtol),
           "min_stretch": round(lo, 4), "max_stretch": round(hi, 4),
           "word_time_scale": round(ratio, 6), "max_regens": n_reg,
           "action": "accept", "reason": "", "stretch_ratio": 1.0,
           "regen_target_s": None, "regen_rate_pct": None, "rate_steps": [],
           "formula": "ratio=target/actual; speed_factor=actual/target; "
                      "rate_pct=(speed_factor-1)*100; word_time_scale=ratio"}
    if out["within_tolerance"]:
        out["reason"] = ("|actual-target|=%.3fs <= %.3fs（或比值在 ±%.0f%% 容差内）"
                         % (abs(diff), tol, (rtol - 1.0) * 100.0))
        out["action"] = "accept"
    elif lo <= ratio <= hi:
        out["action"] = "stretch"
        out["stretch_ratio"] = round(ratio, 6)
        out["reason"] = ("比值 %.3f 在 [%.2f, %.2f] 内：时间轴/词级时间戳按 %.4f 缩放"
                         % (ratio, lo, hi, ratio))
    else:
        out["action"] = "regen"
        want = max(rmin, min(rmax, rate_raw))
        out["regen_rate_pct"] = round(want, 2)
        out["regen_target_s"] = round(target, 4)
        steps, prev = [], 0.0
        for _i in range(n_reg):
            if abs(want - prev) < 0.01:
                break
            nxt = prev + max(-step, min(step, want - prev))
            if step <= 0:
                nxt = want
            steps.append(round(nxt, 2))
            prev = nxt
            if abs(prev - want) < 0.01:
                break
        out["rate_steps"] = steps
        if want != rate_raw:
            out["reason"] = ("所需语速 %.1f%% 超出 [%.0f%%, %.0f%%]，夹到 %.1f%% 后重合成；"
                             "单步上限 %.0f%%，计划 %d 步：%s"
                             % (rate_raw, rmin, rmax, want, step, len(steps), steps))
        else:
            out["reason"] = ("比值 %.3f 超出 [%.2f, %.2f]：按 rate %+.1f%% 重新合成（最多 %d 步：%s）"
                             % (ratio, lo, hi, rate_raw, n_reg, steps))
        out["word_time_scale"] = 0.0
    if words is not None:
        try:
            sc = []
            for w in words or []:
                r = dict(w)
                if out["action"] in ("accept", "stretch"):
                    sc_r = ratio if out["action"] == "stretch" else 1.0
                    for k in ("start", "dur", "end"):
                        if isinstance(r.get(k), (int, float)):
                            r[k] = round(float(r[k]) * sc_r, 4)
                sc.append(r)
            out["scaled_words"] = sc
        except Exception:                                   # noqa: BLE001
            out["scaled_words"] = []
    return out
