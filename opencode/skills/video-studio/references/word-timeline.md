# 词级时间轴与词锚点

> 本页是 `work/words.json` 的**契约**、`cue at` 词锚点的**语义**，以及四个在真实跑里踩过的坑。
> 设计前提一句话：**句子时长仍以 TTS 实测时长为权威**；词级时间戳只是附加值，
> 用来折字幕、打锚点、让门禁发现"词事件突然没了"。

---

## 1. 数据从哪来

```
film.json 的 "words": true（默认）
        ↓  --stage tts
edge_tts.Communicate(text, voice, rate=, pitch=, volume=,
                     boundary="WordBoundary").stream()
        ↓ 同一路 async for 里  chunk["type"]=="audio" 写文件 / 其余进 raw_events
work/tts/<id>.mp3.part  --os.replace-->  work/tts/<id>.mp3
        ↓ decode_pcm + trim_silence_bounds（算出被裁掉的句首秒数 shift）
work/tts/<id>.mp3.json 的 meta：words / words_key / words_events / words_shift / words_ok
        ↓  _write_words()
work/words.json          ← G10、字幕折行、cue 词锚点**唯一**的事实来源
        ↓  build_timeline(..., fps=)
timeline.json 的 scenes[].words_abs  （句内词表平移到绝对时间）
```

三道防呆，缺一条都会出问题：

| 防呆 | 为什么 |
|---|---|
| 显式 `boundary="WordBoundary"` + `stream()` | 用 `save()` 会把词事件丢掉；不传 `boundary` 时默认 `SentenceBoundary`，**一条词事件都收不到**（实测 edge-tts 7.3.1 / zh-CN：词事件数 = 0） |
| 音频先写 `.part` 再 `os.replace` | 直接 `open(目标, "wb")` 时，一次断网/超时就把**已缓存的好音频截成 0 字节**；先写 `.part` 再替换，失败只丢本次新音频，旧缓存还在 |
| 词表独立缓存键 `tts_words_key` | 并进 `tts_key_v2` 会让**全部已有音频缓存一次性失效**（必须整片重新联网合成）。分开记 -> 已有音频照旧复用，只在"这次显式要词级"时补采一次 |

### 1.1 `work/words.json` 契约

```jsonc
{
  "schema": 1,
  "enabled": true,
  "lines": {
    "l03": {
      "dur": 7.1836,          // 该句语音实测时长（秒，裁剪后）
      "n": 13,                // 词事件条数
      "covered": 5.2013,      // 词时长之和 —— 注意它**小于** dur（词间空隙 + 句尾静音）
      "tail": 0.0901,         // dur - 末词 end，句尾静音量
      "start": 0.0412,        // 首词起点（相对本句语音起点）
      "gaps": [0.183, 0.207], // 相邻词之间的空隙（秒）
      "mono": true,           // 词偏移是否单调
      "words": [{"text": "画质", "start": 0.0412, "dur": 0.2814, "end": 0.3226}, ...]
    }
  },
  "stats": { "lines": 4, "words": 64, "empty": [] }   // empty = 拿不到词事件的句 id
}
```

`stats.empty` 非空就是"这些句这次没有词级"。它**不是崩溃**，而是服务端行为变了或者该句被裁坏了；
G10 会因此记 `skipped` 或 `fail`（看是全部为空还是个别句为空）。

---

## 2. 关键函数（`filmkit.py`）

| 函数 | 作用 | 退化行为 |
|---|---|---|
| `tts_words_key(text, voice, rate, pitch, volume, trim, trim_db)` | 词级缓存的独立键 | — |
| `trim_silence_bounds(pcm, sr, thresh_db=-42.0, keep_ms=80)` | 返回 `trim_silence` 会保留的样本区间 `[a, b)`；`a/sr` 就是 `words_shift` | 全静音 -> `(0, 0)`，等于不裁剪 |
| `words_normalize(events, *, offset_shift=0.0, dur=None, min_gap=0.0)` | 100 ns 事件 -> `{text,start,dur,end}`；减 `offset_shift`；负起点钳到 0；按 `prev_end` 夹紧保证单调；末词 end 不超过 `dur` | 空事件 -> `[]` |
| `words_summary(words, dur=None)` | 出 `n / covered / gaps / tail / mono / start`（G10 判据全在这里算） | — |
| `sub_words_at(scenes, t)` | 当前上屏字幕对应的 `words_abs`，没有就 `None` | 无词级 -> `None`（调用方回退整句） |
| `wrap_by_words(text, f, max_w, words)` | 按真实词边界折行；词表与原文对不上（有尾差/切不开）就返回 `None` | `None` -> `fit_sub_lines` 回退字符折行 |
| `fit_sub_lines(..., words=)` / `draw_subtitle(..., words=)` | 排版入口，多一个可选参数 | `words=None` 时排版与不带词级时逐像素一致 |
| `build_timeline(..., fps=)` | 给每段补 `words_abs`（句内词表平移到绝对时间） | 该句没有 `words` 就没有 `words_abs` |
| `cue_time(at, scenes=, total=)` | 解析 `at`（含 `l03:w2` 词锚点） | 见 §3 |

---

## 3. 词锚点：`"l03:w2"` / `"l03:w2+0.1"`

```jsonc
{"at": "l03:w2",      "type": "impact"}   // 第 3 段第 2 个词的起点
{"at": "l03:w2+0.1",  "type": "impact"}   // 该词起点 + 0.1 s（偏移可带符号）
{"at": "l03:w2-0.05", "type": "whoosh"}   // 提前 50 ms
```

- **下标从 1 开始**：`w1` = 第一个词（和"第 1 句是 l01"一致，不玩 0 基）。
- 解析优先读 `scenes[].words_abs`，没有就退到 `scenes[].words`（句内相对时间）。
- **找不到该词时静默退化**：`l03:w99` 不会炸，只打一条
  `[WARN] cue at='l03:w99'：l03 只有 13 个词，w99 不存在，退化为句偏移`，然后按 `l03+偏移` 处理。
  —— 所以**改完台词一定要看 stdout 有没有这条 WARN**，否则你会以为自己精确打到了某个词。
- 场景 id 本身不存在时才 `raise ValueError`（先跑 layout，或者改用 `abs:秒`）。
- `abs:12.5` / `12.5` / `l03` / `l03+0.35` 这几种写法不含词锚点，行为与不带词级时**完全一致**。

---

## 4. 四个坑（都是实测踩出来的）

### 4.1 词间有 0.1–0.3 s 的空隙

edge-tts 的 WordBoundary 只覆盖"发音区间"，相邻词之间的停顿**不在任何事件里**。
所以 `covered = Σ dur` 永远小于句长。示例片实测 4 句 64 词，覆盖率约 0.7 量级。
**判据不能写 `covered == dur`**——G10 的覆盖率下限是 **45%**（低于它才是"明显少了"）。

### 4.2 句尾静音不在事件里（约 0.5 s）

排轴用的是**整句实测时长**，不是词时长求和。G10 只检查"末词终点离句尾不超过 **0.40 s**"
（示例片实测 0.09 s）。这条超过 0.40 s，通常不是"片子坏了"，而是词事件本身整体错位了。

### 4.3 裁剪会让词整体提前（`words_shift`）

`trim_silence=True`（默认）会裁掉句首尾静音，时间轴用的是裁剪后的语音；但词事件的 offset 是相对
**原始 mp3** 的。`trim_silence_bounds()` 与 `trim_silence()` 共用同一套判据，
`words_normalize(offset_shift=a/sr)` 负责平移。**不平移，词会整体提前 0.1–1 s**
（模板句实测 shift ≈ 0.10 s 量级）。这两个函数必须**永远**共用判据，改一个不改另一个就会系统偏移。

### 4.4 首词起点也要查

裁剪后首词通常离句首 ≤ 0.05 s；G10 的上限是 **0.20 s**。这条超了，多半是"裁掉的静音量算错了"
或"词事件从更早的句子串过来了"——两种都会让字幕比声音先亮。

---

## 5. 自己验一遍（不联网也能查一半）

```bash
# 1) 词级有没有真的落盘（看每句 n / covered / tail）
python -c "import json;d=json.load(open('work/words.json',encoding='utf-8'));print(d['stats']);[print(k, v['n'], v['covered'], v['tail']) for k,v in d['lines'].items()]"

# 2) 词锚点解析（故意写一个不存在的词，必须看到 WARN）
python -c "import filmkit as K, json; tl=json.load(open('work/timeline.json',encoding='utf-8')); \
print(K.cue_time('l01:w1', scenes=tl['scenes'])); print(K.cue_time('l01:w999', scenes=tl['scenes']))"

# 3) 全片门禁视角
python render.py ... --stage qa      # 看 QC-REPORT.md 的 G10 行
```

**可证伪性检查**（这条最值钱）：随便把某句的 `work/words.json` 手改一个词的 `start` 到乱序，
重跑 `--stage qa`，G10 **必须**报"词偏移非单调"。不报就说明门禁没读到那个文件。

---

## 6. 关掉它

- 单片：`film.json` 写 `"words": false` -> `--stage tts` 不再收词事件，G10 `skipped`（写明"本片未启用"），
  字幕退回整句折行。**不要词级能力就写这一行。**
- 只跳过门禁不跳过能力：没有开关——G10 就是词级数据的体检，没数据就 skipped，不会 fail。
- 词事件拿不到（服务端变了）：不阻断出片，G10 `skipped` / `fail` 二选一看覆盖面，
  meta 里 `words_ok=false`、`words_events=0` 是排查入口。

## 附：SKILL.md 正文迁入（原 6.1 词级时间轴与词锚点）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 6.1 词级时间轴与词锚点

> **一句话**：句时长仍然是权威；词级时间戳是**附加值**，只用来「字幕按词折行 / cue 打到某个词上 /
> 门禁判它有没有变」——它不参与排轴，也**绝不**用词时长之和去推算句子时长。

**开与关**：`film.json` 顶层 `"words": true|false`，默认 **true**。
`--stage tts` 会额外收 edge-tts 的 `WordBoundary` 事件，落盘 `work/words.json`：

```jsonc
{ "schema": 1, "enabled": true,
  "lines": { "l03": { "dur": 7.18, "n": 13, "covered": 5.2, "tail": 0.09,
                      "gaps": [0.18, 0.21, ...], "mono": true,
                      "words": [{"text":"画质","start":0.04,"end":0.32}, ...] } },
  "stats": { "lines": 4, "words": 64, "empty": [] } }
```

**它怎么来的（实现口径，改代码前先看）**：
- 必须显式 `edge_tts.Communicate(..., boundary="WordBoundary").stream()` 同时收音频与词事件。
  用 `save()` 会把词事件丢掉；不传 `boundary` 时默认是 `SentenceBoundary`，**一条词事件都收不到**
  （实测 edge-tts 7.3.1 / zh-CN：默认设置下词事件数 = 0）。
- 音频先写 `<句>.mp3.part` 再 `os.replace`。旧写法直接 `open(..., "wb")`，一次断网就把**已缓存的好音频
  截成 0 字节**；现在失败只丢这次的新音频，旧缓存还在。
- 词事件 offset 是相对**原始 mp3** 的 100 ns 单位；`trim_silence=True` 时时间轴用的是裁剪后的语音，
  所以 `words_normalize(offset_shift=裁掉的句首秒数)` 会把词表整体平移。**不平移，词会整体提前 0.1–1 s**
  （实测模板句 shift = 0.10 s 量级）。
- 词表有独立缓存键 `tts_words_key`，没并进 `tts_key_v2`：老音频照旧复用，只在"这次显式要词级"时补采一次。
- 词事件收不到**不是失败**：meta 里记 `words_ok=false`、`words_events=0`，打印 WARN 并复用已有音频；
  G10 会记 `skipped`（"词事件为空"），不许冒充 pass。

**下游怎么用**：

| 能力 | 用法 | 退化行为 |
|---|---|---|
| 字幕按词折行 | `fit_sub_lines(..., words=)` / `draw_subtitle(..., words=)` | 词表对不上原文或折出来超过 2 行 -> **回退字符折行**（老项目排版不变） |
| cue 词锚点 | `"at": "l03:w2"` / `"at": "l03:w2+0.1"`（**从 1 数**，w1 = 第一个词） | 该句没有那么多词 -> 退化为 `l03+偏移` 并打 WARN；场景 id 也不存在才报错 |
| 门禁判据 | G10 读 `work/words.json`（唯一事实来源，不再各自翻 `*.mp3.json`） | 没开/没数据 -> skipped |

**三个坑（都在真实跑里踩过）**：

1. **词间有空隙**：实测 edge-tts 相邻词之间有 0.1–0.3 s 不在任何事件里。所以"词时长求和"永远小于句长，
   G10 的覆盖率阈值才定在 45%（低于它才是"明显少了"），别拿 `sum(dur) == dur` 当判据。
2. **句尾静音不在词事件里**：约 0.5 s，靠**整句实测时长**兜底。G10 只检查"末词终点离句尾不超过 0.40 s"
   （示例片实测 0.07–0.12 s），超过它通常意味着词事件本身错位了。
3. **词锚点会静默退化**：`l03:w99` 不会炸，只会 WARN 后退回句偏移。**改台词后先看 stdout 有没有这条 WARN**——
   否则你会以为自己精确打到了某个词。同样的，`words=false` 或词事件为空时，字幕不会报错，只是退回整句断行。

**老项目第一次升级**：默认 `words=true` 会让每句**重新联网合成一次**（老缓存里没有 `words_key`）。
一次全片 TTS 的网络成本，换词级能力；不想付就把 `"words": false` 写进 `film.json`，行为退回整句断行。

细则（词级契约、时长权威性、裁剪平移公式、词锚点退化路径）见 [references/word-timeline.md](word-timeline.md)。


---

## 7. 字幕逐词高亮（P1-4，2026-12，默认关闭）

基于现有 `words_abs` 词级时间戳的逐词高亮：**只改词的颜色，不改折行与字号**。默认关闭时
`draw_subtitle` 走旧绘制循环，**逐像素不变**。

### 7.1 设计字段（可选）

`design.json` → `visual.subtitle.highlight`：

```json
{ "mode": "active", "color": [255, 214, 102] }
```

- `null`/`false`：关闭（默认）。
- `true` 或 `"active"`：按当前显示时刻 `t` 高亮 `words[].start <= t <= end` 的当前词。
- `"all"`：所有词都用高亮色。
- `{ "mode": "active"|"all", "color": [r,g,b]|"#rrggbb", "enabled": bool }`：自定义颜色。
- 不写 `color` 时：优先主题 `accent`，否则默认暖黄 `(255,214,102)`。
- 校验（`designkit.validate_design`）：`mode` 枚举、颜色格式、**高亮色对字幕背板对比度 ≥ 4.5**
  （背板 = `bg2` 以 `plate_alpha` 叠在 `bg` 上，同 `visual.subtitle.color` 门禁）。

**schema 字段（待 lead/wg-release 写入 schemas/design.schema.json，additionalProperties=false）**：
`visual.subtitle.properties.highlight = {"oneOf": [{"type":"boolean"}, {"type":"string","enum":["active","all"]}, {"type":"object","additionalProperties":false,"properties":{"mode":{"type":"string","enum":["active","all"],"default":"active"},"color":{"oneOf":[{"type":"array","items":{"type":"integer"},"minItems":3,"maxItems":3},{"type":"string"}]},"enabled":{"type":"boolean"}}}]}`，默认 `null`。

### 7.2 渲染 API（`filmkit.py`）

```python
# 关闭（旧调用逐像素不变）
K.draw_subtitle(frame, text, theme=th, words=words, **K.subtitle_kwargs(plan))
# 开启：按当前显示时刻 t 逐词高亮
K.draw_subtitle(frame, text, theme=th, words=words, t=tg,
                **K.subtitle_kwargs(plan), **K.highlight_kwargs(plan, tg))
```

- `draw_subtitle(..., highlight=None, t=None, highlight_color=None)`：`highlight=True|"active"|"all"`
  或 dict；`t` 必须与 `words`（`words_abs`）同一时间基准（全局秒）；`t is None` 时等同关闭。
- `highlight_kwargs(plan, t=None)`：从设计取参，关闭时返回 `{}`（不污染 `subtitle_kwargs`；后者保持
  旧行为，避免参考帧/审计因缺 `t` 与成片像素不一致拉低 VMAF）。
- **render.py / qavmaf.py 接线点**：`_render_range` 的字幕调用与 `qavmaf._draw_ref_frame` 都需同时
  传 `t=tg`（主渲染）与 `**K.highlight_kwargs(plan, tg)`；参考帧与成片同源，否则高亮开启时 VMAF
  会掉。未接线时 `subtitle_kwargs` 不含 highlight → 像素与旧版一致（安全降级）。

### 7.3 字幕体检元数据钩子（P0-4）

`filmkit.subtitle_meta_start()` / `subtitle_meta_take()`（默认关、零开销）：打开期间每次
`draw_subtitle` 记录 `{kind:"subtitle", text, box:[x0,y0,x1,y1], size, lines, color, plate, plate_alpha,
align, max_lines, role:"subtitle"}`。`qatext.audit_scan` 用它把字幕纳入对比度/字号/遮挡/数字追溯。

### 7.4 切缝丢词（`qaasr.cut_word_loss`，advisory）

`qaasr.report` 新增 `cut_word_loss={judged, seams:[{seam, split_words, expected_words,
expected_chars, observed_chars, recall}], warnings, reason}`：检查切缝（默认场景 start）是否拦腰
切断 TTS 词、切缝 ±0.35 s 内 TTS 词与 ASR 文本字符召回是否 <0.6。只作 warning，不改 G12 判定；
缺 `words_abs`/无切缝/无 ASR 文本时 `judged=False` 并写 `reason`。`report` 另附 `asr_confidence`
（有段级 `avg_logprob` 时 = exp(均值)，否则 None）。

