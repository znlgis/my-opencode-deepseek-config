# 音频：采样级混音、配乐与音效

> 读法：§1–§9.5 是底层原理与手写示例；§10–§12 是推荐做法——
> §10 提示点系统（声音跟着画面走）、§11 程序化配乐（musicgen 参数化编排）、§12 程序化音效（sfxkit）。
> 先读 §10，它决定了另外两节怎么用。

## 1. 为什么不用 ffmpeg 混音

一条 ffmpeg 命令喂 100+ 个输入做混流，在 Windows 上会产生**非确定性静音**：输入线程池竞争导致某个输入未就绪就被读取，断媒体收到空流，后续输出静音。同一条命令连跑三次：正常 / 静音 / 正常。

**正确做法**：全部解码成 float32 PCM，在 numpy 总线上按采样点精确叠加，写 WAV，再一次性喂给 ffmpeg。

```python
bus = K.AudioBus(total=600.0, sr=48000)
bus.place(pcm, at=12.35, gain=1.0, fade_in=0.02, fade_out=0.06)
bus.place(music_seg, at=0.0, gain=0.35, loop=True, fade_in=1.5, fade_out=2.0)
wav = bus.mix(normalize=True, fade=0.6)
```

优点：确定性（同输入必同输出）、精度 1/48000 s、可单层重放、可任意点插入、可中途打印峰值自检。

## 2. 音频参数铁律

| 参数 | 值 | 说明 |
|---|---|---|
| 采样率 | 48000 | 视频配音标准，AAC 原生支持 |
| 位深 | float32 内部 / int16 落盘 | 内部保留余量，落盘前才量化 |
| 声道 | 单声道总线 → 双声道输出 | 旁白单声道足够 |
| 母带响度 | **-16 LUFS ± 1** | 网络视频标准 |
| 真峰 | **≤ -1 dBTP** | AAC 编码会推高约 0.9 dB，混流前留 1.4 dB 余量 |
| 旁白与间隙比 | ≥ 12 dB | 人声必须明显突出（有代码保障：`mix_film` 旁白侧链） |
| 配乐电平 | 旁白以下 12–18 dB | 否则听不清字（默认 `music.gain_db=-12`；-1.5 时背景与台词几乎等高，不合格） |

## 3. 响度链路（三步）

```python
# 本仓库**实际**链路（filmkit.mix_film + mux）：
#   旁白 voice_gain=1.0 居中（不被侧链动）
#   → 音效按 CUE_BASE_DB 逐条，再按旁白包络压 3 dB
#   → 配乐 music.gain_db(默认 -12) → 音效响时 duck(按风格 3.0–5.5) → 旁白包络再压 6 dB
#   → 求和 → 峰值保护 0.89 → ffmpeg loudnorm 两遍到 -16 LUFS / 目标真峰 -1.5
af = K.loudnorm_two_pass("work/audio.wav", target_i=-16.0, target_tp=-1.5)
```

> **下面是"设计建议"，本仓库没有实现**：
> 「各轨目标 LUFS 旁白 -13.5 / 音效 -24.5 / 配乐 -26.5」+「前瞻限幅器补差额」——
> 这套是专业分轨母带流程，本项目用"相对增益 + 最终 loudnorm"替代，**代码里没有逐轨 LUFS 对齐，
> 也没有前瞻限幅器**。要那套效果得自己在 `mix_film` 之后接。

**不要用 RMS 近似 LUFS**：RMS 是线性平均，LUFS 有 K 计权 + 门限，误差可达 6–8 dB。
**不要整体拉高补响度**：会把峰值推爆。正确顺序是"分轨对齐 → 限幅压峰 → 母带归一"。

## 4. 程序化配乐（numpy 合成）

### 4.1 和弦铺底

```python
def pad_chord(freqs, dur, sr=48000, amp=0.05, detune=0.004):
    n = int(dur * sr); t = np.arange(n) / sr
    out = np.zeros(n, dtype=np.float32)
    for f in freqs:
        for d in (-detune, 0.0, detune):          # 三声部微失谐 = 合唱感
            out += amp * np.sin(2 * np.pi * f * (1 + d) * t)
    return (out * env / max(1, len(freqs))).astype(np.float32)
```

和弦进行模板：
- 抒情/纪录：Am–F–C–G（A2 110, F2 87.3, C3 130.8, G2 98.0 Hz）
- 推进/数据：Dm–Bb–F–C
- 收尾转大调：把最后一段根音升高小三度

### 4.2 节奏型

```python
kick = K.tone(55.0, 0.28, amp=0.5, decay=14.0)      # 底鼓
hat  = K.noise_burst(0.05, amp=0.12, decay=60.0)     # 踩镲
```

### 4.3 段落响度叙事

同一张和弦表，按段落改配器与电平：叙事段比推进段低 **4–6 dB**，高潮段多加一层八度。观众感觉"有起伏"，但换段不会有突兀的电平跳变。

## 5. 程序化音效（物理建模）

**核心通则：激励用加速度（接触力的一阶导），不用位移。**
- 位移激励 → 频谱质心只有约 200 Hz，听起来像闷鼓
- 加速度激励 → 质心提到 900+ Hz，才像"敲击"

```python
def impact(dur=0.35, sr=48000, freq=180.0, decay=18.0):
    n = int(dur*sr); t = np.arange(n)/sr
    body = np.sin(2*np.pi*freq*t) * np.exp(-decay*t)
    body = body * (-(2*np.pi*freq)**2)          # 二阶导 = 加速度激励
    click = np.random.RandomState(7).randn(n).astype(np.float32) * np.exp(-decay*3*t)
    body = body / (np.max(np.abs(body)) + 1e-9)
    return (0.3*body + 0.12*click).astype(np.float32)
```

常用配方：

| 音效 | 做法 |
|---|---|
| 纸张翻动 | 短噪声 8–20 ms + 带通 2–6 kHz + 快衰减 |
| 笔尖/墨水 | 极短噪声 + 高通 + 随机微延时（沙沙感） |
| 键盘/机械 | 冲击 + 金属共振（几个固定频率正弦，衰减 8–12） |
| 转场 whoosh | 噪声 + 带通频率扫描 500 Hz→4 kHz + 0.3 s 包络 |
| 数字落定 | 正弦 660/880 Hz + 极快衰减 + 短混响尾 |
| 环境风声 | 粉噪声 + 带通 200–800 Hz + 慢 LFO 调制幅度 |

## 6. 循环环境音（无缝）

**频域整周期噪声法**：在频域生成噪声，只保留整数个周期，逆变换后首尾天然相接。

```python
def loop_noise(dur=8.0, sr=48000, lo=180, hi=900, seed=5):
    n = int(dur*sr)
    rng = np.random.RandomState(seed)
    spec = np.fft.rfft(rng.randn(n).astype(np.float32))
    freqs = np.fft.rfftfreq(n, 1/sr)
    band = ((freqs >= lo) & (freqs <= hi)).astype(np.float32)
    win = np.hanning(64); win = win / win.sum()
    band = np.convolve(band, win, mode="same")     # 软化边缘防振铃
    out = np.fft.irfft(spec * band, n).astype(np.float32)
    return out / (np.max(np.abs(out)) + 1e-9) * 0.3
```

接缝跳变比 < 1.5 视为无缝（首尾样本差 / 常态相邻样本差）。

## 7. 旁白处理

```python
# edge-tts 每条尾部约 0.95 s 静音，55 条累计 61.5 s
# filmkit.tts(trim=True) 默认裁掉首尾静音，并把裁剪后的 wav 作为 decode 源：
#   meta.path -> xxx.trim.wav, meta.dur = 裁剪后实测时长；原 mp3 保留在 meta.mp3
# 缓存 key = sha1(text|voice|rate|pitch)；改台词会自动重新合成
pcm = K.decode_pcm(mp3)
trimmed = K.trim_silence(pcm, thresh_db=-42.0, keep_ms=80)   # 不是 trim_tail：本仓库没这个函数

# 轻 EQ：200 Hz 以下衰减 2 dB（去闷），3 kHz 提 1 dB（清晰度）
```

### 7.1 声线（edge voice id）与语气（tone）：没有 persona 身份表

> **没有 persona 身份表**（`bright_female` / `narrator_male` 之类 9 个身份）：`voice` 只认
> **裸 edge-tts voice id**（如 `zh-CN-YunxiNeural`）+ 实测响度补偿表 `assets/voice_loudness.json`；
> tone 的 6 档（hook/body/quote/outro/emphasis/calm）照旧。

```json
// 默认（采样器产出的样子）：整片一个旁白，map 的四个 kind 都指向同一个 id
{"voice": {"id": "zh-CN-YunxiNeural",
           "map": {"hook": "zh-CN-YunxiNeural", "body": "zh-CN-YunxiNeural",
                   "quote": "zh-CN-YunxiNeural", "outro": "zh-CN-YunxiNeural"},
           "jitter": 0.35, "max_distinct": 1}}

// 用户点名「多人对话 / 访谈 / 广播剧」时的多声线档（仍受 max_distinct 约束）
// {"id": "zh-CN-YunxiNeural",
//  "map": {"hook": "zh-CN-YunxiaNeural", "body": "zh-CN-YunxiNeural",
//          "quote": "zh-CN-YunyangNeural", "outro": "zh-CN-YunxiNeural"},
//  "jitter": 0.35, "max_distinct": 3}
```

```bash
python <SKILL_DIR>/scripts/voicekit.py --list    # 音色响度表（裸 id + 实测 gain_db）与 6 档 tone
python <SKILL_DIR>/scripts/voicekit.py --plan film.json   # 打印逐句声线计划（不发请求）
```

- **voice id** 直接就是 edge-tts 的音色名；`--list` 里带的是**实测响度补偿**（不同音色天然差 3–7 dB，
  实测跨度 6.0 dB）。写了表里没有的音色，补偿回落 0 = 旁白电平没校准。
- **tone** 决定相对偏移与句前/句后停顿：hook / body / quote / outro / emphasis / calm
  （`body` 是基准档：lead 0.62 / tail 0.92 / 所有 delta=0）。
- **内容规则**会自动升级语气：引号句 → quote（并换到 quote 声线）、数字密集 → emphasis、
  问句/感叹 → 稍快稍亮、长句 → 降速加尾部留白；显式 `lines[].voice/tone` 优先级最高。
- **jitter**（由设计采样，范围 0.10–0.30；不写则 voicekit 按 0.0 = 无抖动）用 sha1 派生 ±1.5% / ±1Hz / ±0.04s 的微扰，去掉"每句等距等音量"的机械感。
- **单声线是默认**：采样器只在你明确要求「多人对话 / 访谈 / 广播剧 / 分角色」时才产 `max_distinct >= 2`；其余情况四个 kind 都映射同一个 id，整片只有一个旁白（更不会出现"换个 kind 就换人"）。手改 `voice.map` 永远优先，`lines[].voice` 最高。

**缓存键**：`sha1(v2|text|voice|rate|pitch|volume|trim|trim_db)`。key 必须含 trim——
不含 trim 时把 `trim_silence` 改成 false 仍会命中裁剪版，"关了裁剪其实没关"。
`v1` key 仍给既有缓存保留。

## 8. 混音自检（必做）

```python
# 每 20 秒窗口测 RMS，低于 0.002 记 SILENT —— 防"后半段全程静音"
for i in range(0, len(wav), 20*48000):
    seg = wav[i:i+20*48000]
    if np.sqrt(np.mean(seg**2)) < 0.002:
        print("SILENT at %.0fs" % (i/48000))

print("peak:", np.max(np.abs(bus.bus)))      # 期望 < 0.99
```

## 9. 常见音频故障

| 现象 | 根因 | 修法 |
|---|---|---|
| 后半段静音 | ffmpeg 多输入混流 | numpy 总线 |
| 爆音/削波 | 先 astype 再判 dtype | 先判 dtype 再转；打印中间峰值 |
| 听起来糊 | 配乐电平过高 | 配乐压到旁白以下 12–18 dB（默认 -12 且带旁白侧链） |
| 听不清台词 | 背景与人声响度接近 | `music.gain_db` 降到 -12、`voice_duck_db` 开 6；别用"整体拉高"救 |
| 响度上不去 | AAC 推高真峰后限幅 | 混流前留 1.4 dB 余量 |
| 环境音接缝咔 | 直接拼接 | 频域整周期噪声 |
| 配音机械 | 语速超过 +15% | 降到 +6% 左右，加自然停顿 |
| 字幕比声音慢/快 | 按字数估时长 | 实测反推 |

## 9.5 两条混音路线的取舍（含实测坑）

### 路线 A：numpy 采样级叠加（推荐）

完全确定、精度 1/48000 s、可单层重放、可中途打印峰值。`filmkit.AudioBus` 就是这条。

### 路线 B：ffmpeg 滤镜链（轻量场景可用）

单遍完成，不用把 PCM 都拉进内存：

```bash
ffmpeg -i voice.wav -i bgm.wav -filter_complex \
  "[1:a]volume=0.13[b];\
   [0:a][b]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[m];\
   [m]loudnorm=I=-16:TP=-1.5:LRA=11[o]" \
  -map "[o]" -c:a aac -b:a 192k out.m4a
```

**三个必须记住的参数**：

| 参数 | 不这么写会怎样 |
|---|---|
| `amix=...:normalize=0` | 默认 `normalize=1` 按输入数均分，2 路输入直接**掉 6 dB** |
| `amix=...:duration=first` | 否则按最长一路，可能被循环 BGM 拉到无限长 |
| 显式 `-t <总时长>` | `-stream_loop -1` 会让 `-shortest` 失效，产出 13 小时的怪物文件 |

### 不要用 adelay 铺轨

`adelay=ms|ms` 存在**系统性约 -0.6 s 偏移**（实测），越长的片子错得越明显。要精确对位就用 numpy 按采样点写位：

```python
i0 = int(round(at * sr))
bus[i0:i0+len(src)] += src * gain      # 精确到 1/48000 秒
```

### 首镜必须从 0 开始

典型事故：第一个镜头 `start ≠ 0`，全片音画错位（实测 1.2 s：画面先跑，声音从 0 开始）。**时间轴第一段 start 必须严格等于 0**，且 `voice_start ≥ start`。

### BGM 循环的淡出陷阱

BGM 素材自带淡出尾音，被 `-stream_loop` 循环后会在每个接缝处"死一下"。做法：循环时只取素材的**稳态段**（裁掉头尾淡入淡出），或改用频域整周期噪声。

## 10. 提示点系统（先读这一节）

**问题**：手工把音效放到"第 12.5 秒"，只要片子里改一句台词、加一个停留窗口、把 BPM 从 120 改成 100，
所有音效就全错位。改一次要重新对一遍时间——这就是为什么很多程序化视频"声音和画面对不上"。

**做法**（来自 ai-history-film 的 cue 系统）：**画面登记提示点，音频照着提示点合成**。

```
场景代码 ──cue(t, type)──> work/cues.json ──> sfxkit 逐条合成 ──> work/sfx.wav ──> 混音
                ▲                                      ▲
                │                                      │
        web 引擎由页面导出                     每条 cue 的 t 是成片绝对秒
```

### 10.1 三种登记方式

```python
# A. film.json（少量关键音效，最好改）
"sfx": {"cues": [
  {"at": "l03+0.05", "type": "impact", "size": 1.1},
  {"at": "abs:12.5",  "type": "whoosh", "dur": 0.9, "gain": -2}
]}

# B. scenes.py 的 cues() 钩子（推荐：画面算到哪就响到哪）
def cues(tl, script):
    out = []
    for s in tl["scenes"]:
        if s.get("kind") == "body":
            for i, _ in enumerate(s.get("items") or []):
                out.append({"at": "%s+%.2f" % (s["id"], 0.48 + 0.32 * i),
                            "type": "ui_blip", "pitch": 1760.0 + 110.0 * i, "gain": -6})
    return out

# C. web 引擎直接调 K.CueBus（页面里：S.cue(t, type, params)）
```

### 10.2 at 的写法

| 写法 | 含义 | 什么时候用 |
|---|---|---|
| `"abs:12.5"` | 绝对秒 | 固定位置的重击（片头标题落定） |
| `12.5` | 数字，同义 | 同上 |
| `"l03+0.35"` | 场景 l03 起点 + 0.35 s | **绝大多数情况**：跟着这一段的节奏 |
| `"l03-0.2"` | 场景 l03 起点 - 0.2 s | 转场前的"吸气"/预兆 |
| `"l03"` | 场景起点 | 段落切换的 whoosh |

**先想"这个声音属于哪个事件"，再写 at。** 属于"第 3 段第 2 张卡片落位"就写 `l03+0.9`，
不要写 `abs:21.3`——后者在停留窗口一改就废。

### 10.3 gain 怎么给

`gain` 是**相对该类音效基准电平**的 dB 偏移（基准见 `filmkit.CUE_BASE_DB`）：
- `impact` 基准 -5 dB → 写 `gain: -3` 就是"这一记重击比默认轻 3 dB"
- 同一类音效在一段里连响 5 次，后面的要递减（`-2, -3, -4, -5, -6`），否则听众只听见前两下

### 10.4 预览与检查

```bash
python render.py ... --stage cues      # 打印条数、类型分布
python render.py ... --stage sfx       # 合成音效轨，打印峰值
python qa_frames.py out/film.mp4 --cues work/cues.json   # 看音画同步 dt
```

**音画同步 dt > 60 ms 就是错**：人眼/耳对 40–60 ms 以内的错位不敏感，超过就会"感觉哪里不对但说不出来"。
dt 大的典型原因：cue 挂在字幕出现的时刻上，而画面重击晚 100 ms——应该挂在动画时刻上。

## 11. 程序化配乐（musicgen）

> **没有「配乐模板」。** 配乐由 `musicgen.py` 按参数**现场编排**：没有可选曲风，也没有风格表，
> 只有参数。下面仍是「一张和弦表贯穿全片」的技术思路，实现落在参数化编排器上。

```python
import musicgen as MG
# 参数就是「设计」：bpm / key / scale / mood / seed，加可选的编排参数
samples, report = MG.render(389.0, bpm=120, key="Dm", scale="minor",
                            mood="steady", seed=7)   # 同参数逐采样一致
MG.save("work/music.wav", samples)
```

要更细的控制就传 `sections` / `progressions` / `motif` / `drums` / `voices` ——
它们真的参与事件展开，不是死旋钮（接口见 `musicgen.py` 模块 docstring）。

底层原语（吸气、分段能量、过门）仍在 `scorekit.py` 里，但**它不是配乐引擎**：
它只提供和声表 / 律动层 / 混音 / 响度测量这些可复用件。要自己拼一条非常规配乐可以直接
调它的 `Score` 再用 `scorekit.save()` 落盘；成片链路用的是 musicgen。

### 11.1 为什么"一张和弦表贯穿全片"

这是"像一首曲子"和"一堆配乐拼起来"的分水岭：全片同一个调、同一张和弦进行，
换段只改**律动层数与亮度**。观众听到的是"同一首曲子在推进"，而不是"换了五首 BGM"。

### 11.2 分段能量

| energy | 配器 | 用在哪 |
|---|---|---|
| 0.1–0.3 | pad + 偶尔的拨弦 | 开场、回忆、安静陈述 |
| 0.4–0.6 | + bass + kick（每小节 2 下） | 正文讲解 |
| 0.7–0.85 | + hat + arp | 数据推进、竞赛 |
| 0.9–1.0 | 全开 + 加花 | 高潮、爆发 |

规则：**相邻两段能量差 ≤ 0.3**，否则会"突然换歌"。
真正的高潮靠**前面几小节压住**（`suck`）然后放开，不是靠这一段更响。

### 11.3 段落边界对齐小节

`plan_from_anchors` 把每个场景的起点 snap 到最近的小节线（`bpm=120` → 每小节 2 s）。
代价是段落边界与画面边界差 ≤ 1 s（观众感知不到），收益是**所有画面重音都落在拍点上**。

### 11.4 性能与确定性

- 389 s 立体声 48 kHz 合成应当 ≤ 60 s；慢就是某个乐器在 Python 循环里逐采样合成，改成向量化。
- 同 seed 必须逐采样一致（`np.random.default_rng(seed)`，不许用全局 `np.random`）。
- 配乐只保证"不削波、不直流、峰值 ≤ -1 dBFS"；**最终响度交给 ffmpeg loudnorm**。

## 12. 程序化音效（sfxkit）

### 12.1 为什么不"画波形"

画波形（正弦叠加 + 包络）得到的是**合成器音色**；真实音效是**物理过程**的记录。
两者的差别在三个地方，而这三个地方恰好是人耳判断"真不真"的依据：

| 物理量 | 决定什么 | 合成器常犯的错 |
|---|---|---|
| 模态比（形状） | 音色是"棒/板/膜/钟" | 用整数倍泛音 → 听起来像风琴 |
| 衰减率（材质） | "木头还是金属" | 所有材质用同一个衰减 |
| 接触时间（力度/软硬） | 亮不亮 | 力度只改音量，不改亮度 |

`sfxkit` 就是按这三个物理量建模的：模块顶部模态区里的 `MATERIALS`（eta/alpha）、
各种形状的模态比（`bar_ratios` / `plate_ratios` / `ring_ratios` / `BELL_RATIOS`），
以及 `Hit(contact_ms, hardness)`——**力度越大接触越短，所以重击天然更亮**，不需要额外调 EQ。

```python
import sfxkit as S
S.render("impact", seed=3, size=1.2)          # 已做完母带（按真峰 -1 dBTP 归一）
S.list_recipes()                               # [{name, title, tags, params}]
```

### 12.2 配方速查（cue 的 type 就是名字）

| 类别 | 配方 | 备注 |
|---|---|---|
| 界面 | `ui_blip` `ui_click` `relay_click` `roulette_tick` `answer_chime` | `ui_blip` 有音高，**全片少用** |
| 文字 | `typing` `typing_at` `text_stream` | `typing_at`/`text_stream` 带 `times[]` 逐字对齐 |
| 转场 | `whoosh` `riser` `impact` `sub_drop` `reverse_swell` `glitch` `tape_rewind` | `impact` 是"重击"的主力 |
| 环境 | `wind` `rain` `campfire` | 长环境声，用 `dur` 控制长度 |
| 撞击 | `knock_wood` `metal_hit` `glass_clink` `go_stone` | 模态合成，改参数换材质 |

### 12.3 逐字对齐（AI 打字声的正确做法）

画面上"AI 逐字输出"时，声音不能是一串等间隔的咔哒——要**跟着字出现的时刻**：

```python
out.append({"at": "%s+0.3" % s["id"], "type": "text_stream",
            "times": [i * 0.055 for i in range(len(s["sub"]))]})   # 相对提示点的秒数组
```

人在打字用 `typing_at`（更脆、更不规则），AI 输出用 `text_stream`（更连贯、偏"沙沙"）。

### 12.4 听感问题诊断表（照症状查）

| 症状 | 根因 | 改法 |
|---|---|---|
| 一团闷的低频 | 接触时间太长 / 模态只到低频 | 缩短 `contact_ms`、加 `hardness`、加辐射高通 |
| 像电子音、纯音 | 整数倍泛音、没有噪声成分 | 用真实形状的模态比；加 `contact_noise`；对称物体用 `split` 产生拍频 |
| 一串同样的"哒哒哒" | 同一个核被重复几百次 | 核变体 ≥ 30 个；`scatter` 里每粒用不同 seed |
| 刺耳、嘶嘶 | 10 kHz 以上太多 / 非线性混叠 | 空气吸收 `spectral_tilt_by_distance`、低通、过采样饱和 |
| 机械感（等间隔等音量） | 事件是均匀网格 | `poisson_times` / `human_rhythm` + `power_law` 幅度 |
| 悬在真空里 | 没有空间 | `reverb` / `outdoor`，湿声 -18～-9 dB |
| 小音箱听不见 | 能量集中 60 Hz 以下 | 降次低频层，补中频"质感"层 |
| 长音死板 | 没有慢变起伏 | `smooth_random` 调制音量/滤波频率/事件速率 |

### 12.5 音量只在成片混音里量

混音时每个音效会先按峰值归一（`finalize`），所以**配方内部的 amp 参数不影响最终响度**。
真实电平由 `filmkit.CUE_BASE_DB[type] + gain` 决定。要"更响"就调 `gain`，不要改配方里的 amp。

### 12.6 命名与许可

`sfxkit` 的算法思想改编自 `ai-history-film`（MIT）的 `sfx/` 包，实现为本项目单文件重写；
文件头已注明出处。配方名、参数名保持与上游一致，方便对照上游文档。

## 13. 片间差异与片内分离

> 完整契约见 **references/audio-variation.md**；这里只记"怎么用、怎么验"。

### 13.1 为什么"差不多"

"每片都不一样"不能只靠随机，得让**内容进结构**；下面三种做法就会让片子"差不多"：

- 配乐：内容指纹只进 `seed`（音色细节），和弦进行/动机/鼓型/段落骨架全固定
  → 两段 20 s 配乐相关性 **0.966**（实测）。
- 音效：`CueBus.build_audio` 的 seed 取 `seed_base + i`（只跟 cue 顺序）
  → 同一批 cue 跨片逐样本相同。
- 片内：提示音硬编码 D 小调五声、配乐过门与 sfx 转场在同一段落边界撞车、duck 只有 3 dB。

### 13.2 怎么变

| 层 | 行为 | 开关 |
|---|---|---|
| 配乐和声/动机/鼓型 | 由 musicgen 的编排参数直接决定：`sections` / `progressions` / `motif` / `drums` 参与事件展开（没有可挑的曲风表） | `music.seed_from_content` 控制 seed 是否掺内容指纹；结构差来自上述编排参数，而不是「换一套风格」 |
| 音效 seed | `content_seed(base, style, fp, type, t)`，随内容变 | `sfx.content_seed`（默认 true；false = 退回 `seed_base + i`） |
| 提示音调性 | `in_key(freq, key)` 跟随配乐调性 | `CueBus.build_audio(key=...)`，render.py 自动传 |
| 段落边界 | [边界-2.2s, 边界] 内的 whoosh/riser 自动 -3 dB | `sfx.duck_transitions`（默认 true） |
| duck | 按风格 3.0–5.5 dB（默认 4.0） | `music.duck_db` 显式覆盖 |

**兼容开关**：`sfx.content_seed: false` 时音效退回 `seed_base + i`（逐样本可复现）；`key` 为空时提示音回落 D 小调五声。

### 13.2.1 旁白优先

视频以旁白为主，**BGM 与音效是可选层**：它们负责情绪与重音，不能抢字。具体做法：

| 手段 | 默认值 | 说明 |
|---|---|---|
| 配乐基线 | `music.gain_db=-12` | -1.5 时背景与台词几乎等高；-12 是"人声明显压住背景"的经验线 |
| 旁白侧链（配乐） | `voice_duck_db=6` | 有人声的地方再压 6 dB；间隙由包络自动恢复（不会整片闷住） |
| 旁白侧链（音效） | `voice_duck_sfx_db=3` | 提示音/转场也让人声 |
| 语音阈值 | `voice_thresh_db=-42` / `voice_floor_db=-60` | 10 ms 块 RMS 映射成 0~1 的活动度，起音快、释放慢 |
| 旁白自身 | `voice_gain=1.0` | **不被任何侧链影响**——旁白优先不等于"压人声" |
| SNR 兜底 | `guard_snr_db=12` / `guard_cap_db=30` | 混音后实测人声活跃区的人声/背景差，不足就整体补压背景（只压背景） |

实测（真实 edge-tts 旁白 + scorekit 配乐）：不做上面这些处理时 **SNR -4.2 dB**（背景比台词还响，
就是"听不清"的原因）；按上表默认值 **SNR 12.0 dB**；合成信号口径 15.0 dB，真实配乐素材口径 12.9 dB。
设 `voice_duck_db=0` / `voice_duck_sfx_db=0` / `guard_snr_db=0` 可分别关掉对应机制。

### 13.3 验收：别靠耳朵，跑脚本

```bash
python <SKILL_DIR>/tools/audio_similarity.py --strict
```

A 组量"同参数换内容指纹"和"换编排参数"的相关性；B 组量"跨片音效是否还逐样本相同"（同时验
位置派生可复现）；C 组读 `render.py` 的 duck 默认值并打印质心对照；
D 组构造"有人声段 + 间隙"，量人声段旁白/背景响度差。任何一项不达标 exit 1。

### 13.4 改音频代码后的自检清单

1. `python <SKILL_DIR>/tools/audio_similarity.py --strict` —— A/B/C/D 四组达标。
2. `python <SKILL_DIR>/scripts/selfcheck.py` —— **150 条**全 PASS（第 33 条盯内容派生 seed、第 35–38 条盯旁白优先，第 39 条盯音频边界）。
3. `python musicgen.py --selftest` / `python sfxkit.py --selftest` —— 各自全 PASS（musicgen 的 27 项覆盖编排与确定性）。
4. 改 `assets/scenes.py` 的 `cues()` 后，跑一次 `--stage cues` 看类型分布是否覆盖 hook/body/quote/outro。

## 附：SKILL.md 正文迁入（原 5.1-5.4 三层声音 / 提示点 / 配乐 / 音效）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 5. 声音：配乐 + 音效 + 提示点

> 这一节的思路来自一部真实成片（`ai-history-film`）的复盘：**声音不好不是"混得不够响"，而是"声音不认识画面"**。
> 解决顺序永远是：先让声音知道画面上发生了什么（提示点），再谈音色，最后才是母带。

### 5.1 三层声音

| 层 | 谁做 | 落盘 | 说明 |
|---|---|---|---|
| 旁白 | `filmkit.tts`（edge-tts） | `work/tts/*.mp3` | **唯一的时长权威**：时间轴由它反推 |
| 配乐 | `musicgen.py`（参数化编排）或外部配乐 | `work/music.wav` / `music.mode=file` 的 `music.file` | params 按设计里的 bpm/key/scale/mood/seed + 编排参数现场生成（**没有现成曲风可挑**）；`mode=file` 时 `design.audio.music.file` 或 film.json 顶层 `music.file`（相对 film.json 目录或绝对路径）真正被 `music_plan`/`st_audio`/`_music_path` 读取；未给 file 时沿用 `work/music.wav`；file 不存在明确报 `missing-file` 并点名路径 |
| 音效 | `sfxkit.py`（物理建模） | `work/sfx.wav` | 按 `cues.json` 里登记的提示点逐条合成 |

三条总线在 `--stage audio` 里合成：**音效响起时配乐自动让位**（`duck_db` 默认 4 dB，
cinema/epic 5.5 dB——3 dB 的让位量在段落过门时配乐几乎与音效等高，听感会糊成一团），
最后交给 ffmpeg 两遍 loudnorm 到 -16 LUFS / 真峰 ≤ -1 dBTP。**不要**自己在 numpy 里做最终响度标准化——
你有 `loudnorm`，它比手写归一化准得多，而且真峰才是门禁。

> **片内分离**：配乐在段落交界本来就有过门（编排器写的 swell / riser / sub_boom），
> sfx 轨不在同一个边界重复放 whoosh/riser——`--stage sfx` 会对落在
> [边界 - 2.2 s, 边界] 内的转场类 cue 自动 -3 dB（`sfx.duck_transitions=false` 可关）。
> 提示音的音高跟随配乐调性（`in_key(freq, key)`），不硬编码某个调的五声音阶。

### 5.2 提示点：让声音跟着画面走

**这是整套声音设计的地基。** 画面在该响一下的地方登记一个提示点，音频阶段按提示点合成音效：

```python
# 方式一：写在 film.json 里（好改，适合少量关键音效）
"sfx": {"cues": [
  {"at": "l03+0.05", "type": "impact", "size": 1.1},
  {"at": "abs:12.5", "type": "whoosh", "dur": 0.9}
]}

# 方式二：写在 scenes.py 的 cues() 钩子里（推荐——画面改了声音自动跟着改）
def cues(tl, script):
    out = []
    for s in tl["scenes"]:
        for i, _it in enumerate(s.get("items") or []):
            out.append({"at": "%s+%.2f" % (s["id"], 0.48 + 0.32 * i), "type": "ui_blip"})
    return out

# 方式三：web 引擎里由页面导出（提示点跟着动画代码走）
S.cue(t, 'impact', {size: 1.1});   // 页面里的时刻是"本幕局部秒"
python render.py ... --engine web --stage cues   # 自动导出 work/cues.json
```

`at` 有三种写法：`"abs:12.5"`（绝对秒）、`12.5`（数字同义）、`"l03+0.35"` / `"l03-0.2"`（段 id ± 偏移）。

**为什么值得多写这一层**：改一句台词、加一个停留窗口、把 BPM 从 120 改成 100，
所有音效仍然贴着画面，不需要重新对时间。纯手工"在 12.5 秒放一声"的方案，改一次节奏就全废。

### 5.3 配乐（musicgen 编排；scorekit 只是合成原语）

> 配乐的"身份"（调式/调性/BPM/情绪）由 `design.json` 的 `audio.music` 决定（§5.5），
> 下面这些都是**可选**的底层覆盖；不写就听设计的。

`film.json` 里仍可手调这些底层参数（`bpm: "auto"` 表示按 design 的 BPM 走）：

```json
"bpm": "auto",
"music": {"enabled": true, "mode": "score", "mood": "auto",
          "key": "auto", "seed": 7, "seed_from_content": true,
          "gain_db": -12, "duck_db": 4.0,
          "sections": [{"at": "l01", "name": "intro", "energy": 0.3},
                       {"at": "l03", "name": "drive", "energy": 0.8}]}
```

> 没有"配乐风格表"这回事：`music.style` 写了也不参与渲染。
> 配乐的调式/调性/BPM/情绪/seed 由 `design.json` 的 `audio.music` 决定，`musicgen` 现场编排。

- **一张和弦表贯穿全片**，段落之间只换"色彩与能量"，不换调——这是"听起来像一首曲子"而不是"一堆配乐"的关键。
- `energy` 控制律动层数（pad / bass / kick / hat / arp）与亮度；安静段比律动段低 4–8 dB。
- 段落边界**对齐小节线**（按 `bpm` 算），画面重音才落在拍点上。
- 重击前用 `Score.suck()` 让配乐"吸一口气"（压低 3–8 dB、0.2 s 内恢复），落差立刻出来——
  **不要**用静音断层，那会让声音像断了。
- `"mode": "bed"` 是和弦床兜底（没有 bpm 编排时用）；`"mode": "off"` 不要配乐。

### 5.4 音效（sfxkit）

`sfxkit` 是**物理建模**而不是"画波形"：撞击 = 材质（衰减率）× 形状（模态比）× 敲击位置 × 接触时间；
风 = 噪声 + 时变滤波（参数由慢变控制曲线驱动）；雨/火 = 泊松事件 + 幂律幅度 + 多核散布。

```bash
python sfxkit.py --list                      # 全部配方与参数
python sfxkit.py --render impact --seed 3 --set size=1.2 --out /tmp/i.wav
python -c "import sfxkit; print(sfxkit.render('whoosh', dur=1.2).shape)"
```

常用配方（**cue 的 `type` 就是这些名字**）：

| 用途 | 配方 |
|---|---|
| 界面/提示 | `ui_blip` `ui_click` `relay_click` `roulette_tick` `answer_chime` |
| 文字 | `typing` `typing_at`（逐字对齐，`times` 是相对提示点的秒数组） `text_stream` |
| 转场 | `whoosh` `riser` `impact` `sub_drop` `reverse_swell` `glitch` `tape_rewind` |
| 环境 | `wind` `rain` `campfire` |
| 撞击 | `knock_wood` `metal_hit` `glass_clink` `go_stone` |

**音效设计的三条经验**（都是踩过坑才写下的）：

1. **"叮叮咚咚"是头号污染源**：有音高的小提示音多了就变成八音盒。全片只留几个**关键**的叮
   （开场任务完成、认出猫、片尾），其余换成不带音高的"咔嗒"。
2. **"嗖"要从物理出发**：多普勒 + 1/r 音量钟形 + 越远越闷 + 地面反射的梳状相位。
   合成器式的扫频"咻"听起来像电子音，物理飞过模型才像"有东西飞过去"。
   它的定位是**环境声**：基准电平要比同刻配乐低 10 dB 以上。
3. **音量一律在成片混音里量**，不要按配方内部音量推断——混音时每个音效会先按峰值归一，配方里的"响"是没用的。

## 附：SKILL.md 正文迁入（原 5.6 混音链）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

### 5.6 混音链（照着做，别自创）

```
旁白(单声道, 居中) ─────────────────────────────┐
配乐(立体声, -12dB 基线) ─> 音效duck(-4dB) ─> 旁白duck(-6dB) ─┤─> 求和 ─> 峰值保护(0.89) ─> loudnorm 两遍 ─> -16 LUFS / TP<=-1
音效(立体声) ───────────────────> 旁白duck(-3dB) ─────────────┘
```

- **旁白优先是硬行为**，不是文档口号：`mix_film` 里旁白固定 `voice_gain=1.0` 居中、不被任何侧链影响；
  配乐基线 `music.gain_db=-12`（再高一档背景就会与台词几乎等高）；有人声的地方再按旁白包络压
  配乐 6 dB、音效 3 dB（`music.voice_duck_db` / `music.voice_duck_sfx_db`，间隙自动恢复）。
  实测人声段"旁白/背景"响度差 **12.9 dB**（真实配乐素材下；合成信号口径 15 dB），
  selfcheck 第 35/36 条与 `audio_similarity.py --strict` 的 D 组守着这条。
- **SNR 兜底（混音的最后一道闸）**：混音后按台词活跃区实测"人声/背景"，不足 12 dB 就整体再压背景
  （`music.guard_snr_db`，最多 `guard_cap_db=30`；补压 >18 dB 会提示检查素材电平）。
  这是唯一一条"混音后自己改电平"的门禁，保证换任何配乐素材都不会把旁白盖住。
- **BGM 与音效是可选层**：它们的作用是铺情绪与打重音，不该抢字。想更安静就调低 `music.gain_db`
  或设 `music.enabled=false`；"让观众听清旁白"永远优先于"背景好听"。
- 音效响时配乐自动让位：`design.json` 的 `audio.music.duck_db` 决定档位（默认 4.0 dB），
  `film.json` 的 `music.duck_db` 显式值永远优先。3.0 dB 的让位量不够——段落过门时配乐几乎与音效等高，
  听着像"配乐和音效是同一套"。但让得太多会"音乐一抖一抖"，所以按设计分级而不是一律压狠。
- **本项目不做母带压缩**：链路是 求和 → duck → 峰值保护 0.89 → `ffmpeg loudnorm` 两遍。
  代码里**没有压缩器**（想加请自行在 `mix_film` 之后接），所以也不存在"压太狠"的问题；
  要让重击前后有能量差，靠的是配乐分段 energy 与 `suck()`，不是压缩。
- 成片音轨必须 48 kHz（`mux` 已显式 `-ar 48000`，selfcheck 第 12 条守着）。

## 读音词典与自定义 TTS 后端（schema 4.1+ 扩展）

- `tts.pronunciations`（对象 `{显示词: 合成词}`，也支持 from/to 列表）：只改合成语音，不改字幕/屏幕显示文本。例如 `{"伟景行":"伟景航"}`；修改词典会使对应句子缓存失效。
- `tts.backend_module`：本地 `.py` 模块路径（默认不加载，仅显式配置才启用）。模块可导出 `tts(text, out_mp3, *, voice, rate, pitch, volume, trim, trim_db, words)`，或实现 `register()` 调用 `filmkit.register_tts_backend()`；配合 `tts.backend` 选择名称。
- `tts.voice` 覆盖 design/顶层声线（design.audio.voice < tts.voice < lines[].voice）；有冻结 design 时顶层 `voice` 单值会被 filmcheck 以 `removed_voice_string` 提前拦截。
- 缓存键已含 backend 名与读音后的语音文本；普通 `render --stage tts` 不会把上一版不同词典/后端的音频误当缓存。

## 外部调用纪律：请求指纹 / 写前 claim / 未知阻塞 / 回执（P0-7）

> 模块：`scripts/callledger.py`（纯标准库）。接线：`filmkit.tts()/tts_batch()`（默认自动生效）、
> `llmroute.py --record`（回执随成本账本落盘）。理念参考 Orkas-VideoStudio（MIT）与 VideoLingo（Apache-2.0）公开文档，
> 本项目净室重写。

### 为什么

外部调用（edge-tts / 本地 TTS / LLM）只有两种结果：**确定成功**或**确定失败**之外，还有第三种——
**请求已经发出，但结果未知**（超时、断流、进程崩溃）。把它当失败自动重试，可能重复扣费/重复计费；
并发时两个线程同时发现缓存缺失，也会各发一次。所以需要：规范化请求指纹 + 派发前 claim +
结果未知阻塞不自动重放 + 回执随产出。

### 账本长什么样（默认 `work/callclaims/`）

    work/callclaims/
      claims/<sha256>.json       进行中的调用（O_CREAT|O_EXCL 原子创建；并发只有一个成功）
      receipts/<sha256>.json     成功回执：key / kind / target / request（规范化 JSON）/ at / atText /
                                 outputs[{path,name,bytes,sha256,exists}] / outputSha256 / extra（含 dur 等）
      unknown/<sha256>.json      结果未知标记：error、request、output、at；存在即阻塞该请求
      resolved/<sha256>.json     人工解除审计：note、clearedUnknown、clearedClaim
      known_failures.jsonl       确定性失败流水（仅审计，不阻塞）

- **请求键** = sha256(规范化 JSON)：`callledger.normalize_request(kind, params, target)` +
  `canonical_json()`（键排序、紧凑分隔符、浮点 6 位、整数等价浮点归一、密钥类字段脱敏）→ `request_key()` 64 位十六进制。
  TTS 的 params：`text/spoken_text, voice, rate, pitch, volume, trim, trim_db, backend`（另加 `backend_module` 基名、
  本地后端 `local_config` 配置指纹）；`target` = 输出文件名（如 `l01.mp3`）——两句相同台词落在不同行各用各的
  claim，不会互相阻塞；同一行重复调用才是"同一请求"。时间/重试次数/线程数不进键。
- `filmkit.tts()` 在**现有缓存命中判断之后**才 claim：缓存命中直接返回旧音频（不碰账本，不重新联网）；
  缓存未命中才 `claim()` → 派发 → 成功后 `finish()` 写回执并释放 claim。账本不可写时退化为旧行为（打 WARN），
  但 `CallBlocked`（unknown/已有 claim）**原样抛出**，不会被吞掉。
- 边界映射（filmkit 的异常分流）：

| 情形 | 处理 | 后续 |
| --- | --- | --- |
| 未注册后端 / 已知配置错误（`KnownCallError`：缺可执行文件、缺配置等） | `fail_known()` 释放 claim，不写 unknown | 修好环境可直接重试 |
| edge 在 import 阶段失败（没装 edge_tts） | 记 `known_failures`，不写 unknown | 装好依赖可直接重试 |
| 已派发但重试耗尽仍失败（网络/服务端异常） | `mark_unknown()` 写 unknown + 释放 claim，抛 RuntimeError（含解除命令） | 同请求自动重放被阻塞，必须人工 `--resolve` |
| 音频已缓存、仅词级时间戳拿不到（words 降级） | 释放 claim（不写 unknown），返回旧音频 + `words_ok=False` | 下次补词级时再派发 |
| 合成成功但后处理（decode/trim/meta）失败 | 释放 claim（不写 unknown），报错可重跑 | 音频已在，重跑会重新合成（free 端点无重复扣费） |
| 后端返回缺 path/dur | 按结果未知处理（unknown） | 人工确认后 `--resolve` |

### 怎么解除 unknown（避免"卡死无出路"）

错误信息里会带可直接照抄的命令（`<root>` 是账本目录，`<key>` 是 64 位哈希，可只给前 8+ 位唯一前缀）：

    python <SKILL_DIR>/scripts/callledger.py --root work/callclaims --list
    python <SKILL_DIR>/scripts/callledger.py --root work/callclaims --resolve <key> --note "确认上次未扣费，可重试"
    python <SKILL_DIR>/scripts/callledger.py --root work/callclaims --clear-claim <key>   # 只清残留 claim
    python <SKILL_DIR>/scripts/callledger.py --root work/callclaims --status '<request JSON 或文件>'
    python <SKILL_DIR>/scripts/callledger.py --root work/callclaims --verify '<request JSON 或文件>' [--output path]

- `--resolve`：人工确认可重试后清除 unknown+claim 并写 `resolved/` 审计；之后同请求可再次 claim。
- `--clear-claim`：只清残留 claim（进程崩溃后），不解除 unknown。
- `--list` 非 JSON 输出在有 unknown 时退出 1（方便脚本发现阻塞）；`--resolve` 没找到标记退出 1。
- Python API：`callledger.claim/finish/fail_known/mark_unknown/resolve/clear_claim/status/list_ledger/
  receipt_valid/is_reusable`；`CallBlocked`（`RuntimeError` 子类）带 `.key/.state/.root`；
  `KnownCallError` 供自定义后端声明"确定性失败，可直接重试"。
- 复用判据 `is_reusable(root, request, output_path)`：请求严格相同 + 回执里每个输出文件存在且 sha256 一致
  （请求变了、输出被改/被删都判不可复用）。当前 TTS 缓存仍以原有 `tts_key_v2` + meta 为准（不破坏旧缓存）；
  `receipt_valid/is_reusable` 供需要"精确请求复用"的调用方使用。
- `llmroute.py --record`：原有成本账本字段不变，新增 `requestHash` 与 `callReceipt`（相对 work 的
  `callclaims/receipts/<key>.json`）；回执含 `kind:"llm"`、请求参数（stage/tier/impl/provider/contentHash/
  inputTokens/outputTokens/files[sha1]）、输出文件 sha256（若有 `--output-file`）、`extra.recordSha256`。
  `--dry-run` 仍零写盘（不写成本账本也不写回执）。注意：llmroute 记的是调用**之后**的成本账，不经过
  claim；需要派发前 claim/unknown 阻塞的调用方请直接用 callledger。

### 外部音乐/音效的来源与许可字段（供 gates 接线；schema 提案）

现有 `tools/asset_license.py` 认 `film.json` 的 `assets.audio[]`：

    "assets": {"audio": [{
        "path": "bgm/theme.mp3",          // 相对 film.json 所在目录或绝对路径（示例）
        "title": "Theme", "author": "…",
        "source": "https://… 或 自有/委托说明",
        "license": "CC-BY-4.0",           // SPDX 风格；自定义写 other:<说明> 并显式写 commercial
        "commercial": true,               // 仅 other: 必须；布尔值，不接受字符串
        "credit_required": false          // 可选覆盖
    }]}

本次新增的校验入口（不改 gates.py，由 lead 接线）：

- `callledger.media_license_report(film, base_dir="")` / 别名 `media_license_gate(film, base_dir="")`：
  返回三态 `{status: "pass"|"fail"|"skipped", ok, detail, errors, warnings, entries, needs_credit,
  declared, engine}`。优先复用 `tools/asset_license.py`（`check_entry/needs_credit`，`engine="asset_license"`）；
  技能目录被单独拷走、缺该工具时退回内嵌最小校验（`engine="embedded-minimal"`，字段/SPDX 表同口径）。
  - `assets.audio` 为空且没有声明外部配乐：`skipped`（**没登记 ≠ 通过**；全程序化合成则本就无需授权；
    用了外部素材必须登记）。
  - 有登记且全部通过：`pass`（`needs_credit` 列出需署名条目）。
  - 缺字段 / 授权不可商用却写 `commercial=true` / 不认识的授权：`fail`（errors 逐条）。
  - **外部配乐声明**：`music.mode` 为 `file/external/provided` 或显式写 `music.file`（或
    `design.audio.music.file`）时，`assets.audio` 里必须有对应登记（按文件名/stem 匹配或任一条目）；
    否则 `fail`——"用了外部音乐却没出处"不能静默放过。
  - 登记了但文件不存在：warning（交付前必须补齐）。
- CLI：`python callledger.py --check-media-license film.json [--base-dir DIR] [--json]`；
  `status=fail` 退出 1；`skipped` 退出 0（调用方按自己的严格度决定是否把 skipped 视为未通过）。
- 建议门禁接线（lead）：在 G 系列里新增 advisory 门禁或在 `gates.py` 里读取
  `callledger.media_license_gate(script, base_dir=...)`；`status=="fail"` 可作阻断（授权缺项与 F5 同口径），
  `skipped` 按三态语义记录，不要静默当 pass。若在 filmcheck 的 `SCRIPT_SPEC` 增加
  `assets.audio[]` 的 schema 描述，字段与上表一致即可（`path/title/author/source/license/commercial/credit_required`）。
  可选：`music.source`/`music.license` 作为简写——但**单一真源**仍是 `assets.audio[]`，避免两处漂移。

## 可选本地 TTS 后端（P1-5）

> 模块：`scripts/tts_local.py`（仅标准库 + 可选 numpy 用于 WAV trim；不引入任何 TTS Python 库）。
> **默认仍是 edge**；本地后端只在 `film.json` 显式写 `tts.backend` 为 `"local"` / `"local:piper"` /
> `"local:kokoro"` 时才启用。本机没装 piper/kokoro 也没配命令时报清晰错误（`KnownCallError`，只释放 claim、
> 不写 unknown），绝不静默降级或联网。

### 配置方式（按优先级）

1. 环境变量命令模板 `VS_TTS_LOCAL_CMD`（或其引擎专属版本 `VS_PIPER_CMD` / `VS_KOKORO_CMD`）：
   列表形式用 JSON 数组字符串（推荐，路径含空格也稳）：`["C:\\tools\\piper.exe","--model","C:\\models\\zh_CN-huayan-medium.onnx","--output_file","{out}"]`；
   或普通字符串模板（按词法拆 argv，**不经过 shell**；Windows 支持引号包路径）。
2. 每项目配置 `<work>/tts_local.json`（随项目走，不污染环境变量）：

       {"cmd": ["piper", "--model", "models/zh_CN-huayan-medium.onnx", "--output_file", "{out}"],
        "engine": "piper", "timeout": 300, "voices": {"zh_CN-huayan-medium": "models/zh_CN-huayan-medium.onnx"}}

3. 自动探测（尽力而为）：`--` 环境变量均未给、无 `cmd` 时，`local` 依次试 piper → kokoro；
   `local:piper` / `local:kokoro` 只试对应引擎。
   - **piper**：PATH 里有 `piper` 且能解析到模型（`VS_PIPER_MODEL` / `work/tts_local.json` 的
     `piper.model` 或 `voices[voice]` / voice 本身是 `.onnx` 路径）→ `piper --model <model> --output_file {out}`。
     找到 piper 但没有模型 → 明确报缺模型并给配置指引。
   - **kokoro**：PATH 里有 `kokoro` / `kokoro-tts` → 默认模板 `kokoro --voice {voice} --output {out}`。
     不同版本 kokoro CLI 参数可能不同：探测不适用时请显式配 `VS_KOKORO_CMD` / `VS_TTS_LOCAL_CMD`。
   - 优先级：显式 `env` 命令 > `work/tts_local.json` 的 `cmd`（engine 需与 backend hint 匹配或为 generic）> 自动探测。

### 命令模板占位符

| 占位符 | 含义 |
| --- | --- |
| `{out}` / `{wav}` | 输出 WAV 路径（`<out_mp3 去扩展名>.local.wav`）；命令把音频写到这里 |
| `{text}` | 朗读文本（含空格/引号时用 JSON 列表模板，或在模板里**不写** `{text}` 让文本走 stdin） |
| `{voice}` `{rate}` `{pitch}` `{volume}` | 声线 id 与原始参数串（`+0%` / `+0Hz` / `+0%`） |

- 模板里没有 `{text}` 时，文本以 UTF-8 写入子进程 stdin（你的脚本请用 `sys.stdin.buffer.read().decode("utf-8")`）。
- 命令退出码非 0 / 超时 / 没有产出有效音频 → `KnownCallError`（带 stderr 摘要），filmkit 只释放 claim，
  不写 unknown；修好后可直接重试。超时默认 300s（`work/tts_local.json` 的 `timeout` 或 `VS_TTS_LOCAL_TIMEOUT`）。
- 输出容器：**WAV 最稳**（标准库直接测时长/裁剪，不依赖 ffmpeg）；非 WAV（mp3 等）回退到 filmkit 解码测时长，
  无 ffmpeg 时报清晰错误。
- 裁剪：`trim=true` 时对 WAV 做首尾静音裁剪（`trim_db` 默认 -42 dB，保留 80ms），输出
  `<stem>.trim.wav` 并返回 `trimmed=true`；`trim=false` 返回原 WAV。
- **词级时间戳**：本地引擎不提供词级事件 → 始终返回 `words=[]`、`words_ok=False`，meta 记
  `local_engine/local_cmd_source`；词级门禁据 `words_ok` 记 skipped（诚实标注，不伪造）。若需要词级字幕，
  仍用 edge 或后续 forced-aligner。
- 回执/请求键：本地后端的规范化请求带 `local_config`（命令模板/引擎/voices 配置的 sha256 前 16 位，
  `tts_local.config_fingerprint()`）。**注意**：现有音频缓存键 `tts_key_v2` 不含本地配置指纹（为兼容旧缓存），
  换了本地命令后若想强制重合成，请改 `tts.backend` 名（如 `local:piper` ↔ `local:kokoro`）或
  `render --stage tts --force-tts` 清缓存。

### 声线与本地后端（voicekit）

- 默认（edge）仍严格校验 edge voice id（形如 `zh-CN-YunxiNeural`），错误信息与行为不变。
- 当 `film.json` 的 `tts.backend` 显式是本地后端（`local` / `local:*`）时，`voicekit.voice_plan()` 放宽为
  **本地声线 id**：非空、无空白/控制字符、长度 ≤128、字符集 `[A-Za-z0-9._-:@/+]`（如 `zh_CN-huayan-medium`）。
  `design.audio.voice`（`mode:"local"` + `id`/`map`）、`tts.voice`、`lines[].voice` 均可写本地 id；
  edge id 在 local 后端下也放行（方便混用/迁移）。计划里会标 `local_backend` 与 `unmeasured_voice`：
  本地声线不在 `VOICE_LOUDNESS` 表里，响度补偿按 0 dB（不猜），换声线后请按成片实测（`qa_metrics`/听感）再调
  `gain_db`/混音。`voicekit.calibrate_voice()` 只测 edge，本地声线返回 `measured=False`（不联网、不伪造）。
- 相关 API：`voicekit.is_local_backend(backend)`、`voicekit.is_local_voice(name, backend="local")`、
  `voicekit.is_valid_voice(name, backend)`；旧 `is_edge_voice` 语义不变。

### 配音时长适配：`tts_local.fit_tts_to_slot()`（纯函数，为未来配音线准备）

一句 TTS 实测时长 `actual_s` vs 字幕/镜头/配音窗口目标 `target_s`：

    ratio        = target_s / actual_s          # 目标/实际；时间轴缩放因子
    speed_factor = actual_s / target_s          # 播放速度因子（= 1/ratio）
    rate_pct     = (speed_factor - 1) * 100     # 给 TTS 的语速建议（近似线性）
    word_time_scale = ratio                      # 变速后词级时间戳同乘

决策（`fit_tts_to_slot(actual_s, target_s, tolerance_s=0.08, ratio_tolerance=1.02,
min_stretch=0.80, max_stretch=1.25, max_step_pct=25, rate_min_pct=-30, rate_max_pct=50, max_regens=3)`）：

1. `|actual - target| <= tolerance_s` 或 `1/ratio_tolerance <= ratio <= ratio_tolerance` → `action="accept"`；
2. `min_stretch <= ratio <= max_stretch`（且不在容差内）→ `action="stretch"`：时间轴与词级时间戳按
   `stretch_ratio=ratio` 缩放（不重新合成）；`word_time_scale=ratio`；
3. 否则 → `action="regen"`：给 TTS 的 `regen_rate_pct` = `rate_pct` 夹到 `[rate_min_pct, rate_max_pct]`，
   按 `max_step_pct` 拆成最多 `max_regens` 步的累计目标 `rate_steps`（如 `+40%` → `[25.0, 40.0]`），
   每步重合成后用实测时长再调一次；`word_time_scale=0`。

返回值含 `actual_s/target_s/diff_s/ratio/speed_factor/rate_pct/within_tolerance/action/reason/stretch_ratio/
regen_target_s/regen_rate_pct/rate_steps/word_time_scale/formula`；传 `words=[{text,start,dur,end}]` 时另附
`scaled_words`（accept/stretch 下按 ratio 缩放，不改入参）。`actual_s/target_s` 非正或非有限 → `ValueError`。

示例：实测 5.0s，槽位 5.5s → `ratio=1.1`，在 `[0.80, 1.25]` 内 → `stretch`，`stretch_ratio=1.1`，
`word_time_scale=1.1`；若槽位只有 3.2s → `ratio=0.64` 超下限 → `regen`，`rate_pct≈+56.25%` 夹到
`+50%`，`rate_steps=[25.0, 50.0]`。
注意：这只是**计划/建议**（当前渲染链路未自动变速或二次合成）；真要落地配音线时，变速后的实测时长仍是
唯一权威，需重新跑时间轴与门禁；`stretch` 对语速/音高的听感影响需在真实片单标定。

### 接线与测试（给维护者）

- **render.py 无需改动**：`st_tts` 已把 `tts.backend` 传给 `tts_batch`；filmkit 在选中 `local*` 时懒加载
  `tts_local` 并 `ensure_registered(filmkit)`，注册 `local/local:piper/local:kokoro` 三个后端（edge 仍为默认，
  `tts_backend_names()` 首位不变）。`tts.local_cmd` 若想直接写进 film.json，需 lead 在 render.st_tts 把
  `tts.local_cmd` 写入 `work/tts_local.json`（或设置 `VS_TTS_LOCAL_CMD`）；在此之前推荐用环境变量/工作区配置文件。
  另需 lead 在 filmcheck 的 `SCRIPT_SPEC.tts.props` 补 `local_cmd`（以及可选 `local_engine`/`local_timeout`）
  以避免未知键警告（当前未知键仅 WARN，不会硬失败）。
- **收编版说明**：`scripts/tts_local.py`、`scripts/callledger.py`、`references/reference-remake.md`、
  `references/sourcelint.md` 已随本收编版分发并在 SKILL.md 点名；上游仓库级的 `tools/*_selftest.py`
  与 `ci_check` 登记项不随本收编版分发。
- **测试**：`python <SKILL_DIR>/scripts/filmkit.py --selftest`、`voicekit.py --selftest`、
  `llmroute.py --selftest` 仍须通过；`callledger` / `tts_local` 的契约由 `selfcheck` 与出片链路覆盖。
- **已知限制**：本地后端无词级时间戳；`fit_tts_to_slot` 仅提供计划不自动改片；`tts_key_v2` 不含本地配置指纹；
  `llmroute --record` 只有事后回执、无派发前 claim；`media_license_gate` 尚未接进 `gates.py`（由 lead 接线）。
