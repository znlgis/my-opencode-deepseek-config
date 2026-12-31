# 账本门禁：渲前预检 / VMAF / ASR / 卡点 / 时长下限 / 平台交付规格 / 独立终检

> 本页讲账本里的这几行：`G0` 渲前预检 · `G11` 全片 VMAF · `G12` ASR 回读 ·
> `G14` 卡点网格 · `G15` 时长下限 · `G17` 平台交付规格 · `R1` 独立终检。`G10` 词级时间戳在
> [word-timeline.md](word-timeline.md)；`G13` 版式文字冲突在 [frame-qa.md](frame-qa.md)；
> 方法论与可复制代码（G0–G8）在 [quality-gates.md](quality-gates.md)。

> 这些行都是**可选**的（模块不可用、web 引擎或显式关闭就记 `skipped` 并写明原因，不会让渲染失败）。
> 三档语义：`pass` = 这次真的查了且通过；`fail` = 查了没过；
> `skipped` = **这次没执行**——它**不等于通过**，交付时要逐项说明为什么没跑。

| 模块 | 门禁 id | 什么时候跑 | 实测代价 | 关掉 |
|---|---|---|---|---|
| `scripts/preflight.py` | `G0` | `frames` 之前（任何 stage 开渲前） | < 1 s | `--no-preflight`（留痕，不算通过） |
| `scripts/qavmaf.py` | `G11` | `qa` 收尾，全片逐帧 | 29 s 片 **14.2 s**（同机负载高时 28.8 s） | `--vmaf off` / `"qa": {"vmaf": {"mode": "off"}}` |
| `scripts/beatgrid.py` | `G14` | `qa` 收尾（只读 beat_data.json + cues.json） | 不跑 ffmpeg，毫秒级 | 本片没有 `beat:`/`bar:` 锚点 → `skipped`（判锚点，不看有没有 music.wav） |
| `scripts/qaasr.py` | `G12` | `qa` 收尾，转写成片音轨 | 29 s 片 **8.7 s**（faster-whisper small / CPU） | `"qa": {"asr": {"enabled": false}}` |
| `scripts/platformcheck.py` | `G17` | `qa` 收尾（读 probe 实测宽高/时长） | 纯标准库，毫秒级 | 无平台 -> `skipped`（n/a）；显式 `--platform` / `film.json.platform` / `work/intake.json` 推断 |

---

## 1. G0：渲染前资源预检（`preflight.py`）

### 1.1 为什么要有它

缺字形（✓ / emoji / 生僻字）和坏 TTS 音频都是"**渲染完才报**"的问题：`filmkit.glyph_missing_chars()`
本身是准的，但只在 `layout` / `qa` 才被调用——等 870 帧渲完，才发现某句 `big` 里有个方块。
preflight 不新写检测器，只把现成检测**前移**，并把结论整理成「字符 + 字段 + 句 id」：

```
[FAIL][preflight] 2 处问题（下面是前几条）：
  - l02.big：缺字形 '✓'（字体候选里没有这个字，渲染时会画成方框）
  - l03.sub：缺字形 '🚀'
```

### 1.2 五个检查项（三档语义，**"没查"不许写成"通过"**）

| id | 查什么 | skipped 何时出现 |
|---|---|---|
| `script` | 剧本可解析、最小结构合法（title / lines / id 唯一 / text 非空） | 不 skip |
| `glyphs` | 所有上屏文本逐字过 `glyph_missing_chars`；**按字段实际绘制的字重**检测（big/kicker=bold、lead=light、sub=reg+light、items=reg、text=bold+reg、title/chapter=reg） | 不 skip |
| `tts` | `work/tts/*.mp3` **若存在**，必须能被 ffprobe 解析出音频流（坏文件/半截缓存在这里就暴露） | `work` 没给 / 还没有 TTS 产物 |
| `fonts` | 字体候选至少一个真的能加载（对 bold / reg / light 各取一次 `filmkit.font()`） | 不 skip |
| `web_page` | `engine="web"` 时入口页存在（`script.web.entry` 或 `<剧本目录>/web/index.html`） | pil 引擎 |

> 为什么要按权重分：`msyhbd / msyh / msyhl` 是三个文件，字形覆盖不完全相同。用错权重会把
> "只有 reg 缺、但该字段画 reg"误报成没事，或者反过来。

### 1.3 单独跑 / 接 CI

```bash
python preflight.py --script film.json --work work --engine pil --json
#   --json 时 stdout 只有 JSON，人读提示走 stderr
#   退出码 0 = 没有 error；1 = 有 error；--strict 时 skipped 也算 error
```

它是**纯函数**：`check(script, *, work=None, engine="pil", timeline=None) -> {ok, errors, warnings, checks, engine}`，
不打印、不落盘、不改入参。`render.py` 调 `_run_preflight`，有 error 就**在渲染前**返回非 0
（`--no-preflight` 可通过，但会在 QC 报告"本次绕过的门禁"里留痕）。

---

## 2. G11：全片 VMAF / SSIM（`qavmaf.py`）

### 2.1 这条门禁的关键不是阈值，是**参考帧从哪来**

**参考帧必须由场景函数实时重渲染**（`scenes.draw_frame`），绝不能拿成片自己抽的帧当参考——
那是"拿成片和成片比"，VMAF 恒等于 100，门禁形同虚设。

实现路径与 `frames` 阶段同一套绘制管线：`draw_frame -> draw_subtitle -> 片头/片尾淡入淡出`，
逐帧生成 rgb24 经 **stdin 管道**喂给 ffmpeg 的 rawvideo 输入，与成片解码流做 libvmaf / ssim 比较。
**只渲一遍帧**：一次 ffmpeg 调用里用 `filter_complex + split` 同时算 VMAF 与 SSIM。内存恒定（不缓存整片帧序列）。

### 2.2 三档语义与阈值

| 档 | 条件 | 账本 |
|---|---|---|
| `fail` | VMAF 均值 **< 92.0**（`qavmaf.VMAF_PASS`） | G11 = fail，阻断交付 |
| `pass` + warning | **92.0 ≤ VMAF < 96.0**（`qavmaf.VMAF_WARN`） | G11 = pass，但打印"建议复核 / 别降档" |
| `pass` | VMAF ≥ 96.0 | G11 = pass |
| `skipped` | 没拷 `qavmaf.py` / web 引擎（没有可重渲的参考帧）/ `--vmaf off` / 成片不存在 / 缺 timeline / 缺 filmkit / ffmpeg 无 libvmaf / 解码失败 / 比较 0 帧 | G11 = skipped，写明原因 |

**SSIM 是诊断项**，低于阈值只记 warning、不单独阻断（文本画面的 SSIM 对字幕边缘过敏感，VMAF 才是感知门禁）。

### 2.2b 逐镜头 VMAF（`per_shot`）：全片均值之外的返工线索

全片均值会把"某一段糊了"平均掉。实测一部 12 段的片子里单段最低 VMAF 只有 71，而全片均值仍有 94.6
（轻松过 pass≥92）——均值合格的成片里照样有镜头明显发糊，而"哪一段"才是唯一可执行的返工线索。
`qavmaf` 因此把**已经抽样比较过**的逐帧分数按 `timeline.scenes` 的段边界聚合成逐镜头分数
（不额外渲染、不额外跑 ffmpeg），结论写进 `work/qa/vmaf.json` 的 `per_shot`，并进 G11 的 detail 行。

| `qa.vmaf.per_shot` | 行为 |
|---|---|
| `warn`（默认） | 有段低于 pass 线**只报警不阻断**：全片已达标时，单段偏低通常是该段画面本身复杂（颗粒/细纹理），未必要返工 |
| `fail` | 任何段低于 pass 线即 G11 = fail（交付要求"每个镜头都不糊"时用） |
| `off` | 只出数，不打印 FAIL/WARN、不参与判定 |

口径是刻意的保守：段内**只抽样到 1 帧就记 `skipped`**，不拿 1 帧的均值冒充"这一段画质"；
没有可信样本时 `worst` 为空（"没有证据"不能变成"这一段最差"）。尾帧归最后一段。

```json
{ "qa": { "vmaf": { "per_shot": "fail" } } }
```

> 交付摘要里 G11 的 detail 会带一段"最差段 s3 VMAF 92.14"——只看"全片 97.08"看不出哪个镜头糊了。

### 2.3 阈值 92 / 96 是怎么来的（**只有一份权威定义**）

判据来自 qavmaf 作者对**同一部示例片**（参考帧含字幕与片头片尾淡入淡出）的三组实测：
crf17 → **97.24**（pass）、crf30 → **95.74**（pass + warning）、二次编码 + 缩放坏片 → **29.45**（fail）。

**阈值只有一份**：权威定义是 `qavmaf.py` 的 `VMAF_PASS=92.0` / `VMAF_WARN=96.0`
（SSIM 0.95 / 0.98 只作诊断、不单独阻断）。`render.py` **刻意不再设第二套常量**——
同一事实只留一个权威值，改阈值只改 `qavmaf.py` 一处。

按片收紧或放宽：`film.json` 的 `"qa": {"vmaf": {"pass": 92, "warn": 96}}`（会透传给 qavmaf）。

> 参考：另一份 1080p **无字幕纯测试图**的 CRF 阶梯是 96.98 / 96.32 / 94.87 / **92.25** / 83.03 / 50.23
> （crf18 / 22 / 26 / 30 / 36 / 46）——它的 crf30 恰好压在 92 的失败线上。**素材不同不可直接比较**，
> 所以判据以带字幕的真实成片标定为准；这也说明"crf30 附近会抖动"，交付时按片覆盖阈值或直接降一步 CRF。

**门禁反证（判据必须能失败）**：

| 素材 | VMAF | 判定 |
|---|---|---|
| crf17 正常片 | **97.24** | pass |
| crf30 正常片（模块默认 92/96 下） | **95.74** | pass + warning（低于 warn 96） |
| 二次编码 + 缩放坏片 | **29.45** | **fail** |

也就是说：好片落在 95+、坏片直接掉到 29，中间没有灰区——阈值取 92/96（模块默认）时，
"crf30 该提醒"和"坏片该阻断"两件事同时成立。

**720p / 540p 的阈值沿用 1080p 标定**：分数不完全可比（降采样后比较分辨率变了），
qavmaf 会在报告里打 warning 提醒这一点，但**不因此改判**——实测同片 720p VMAF 比 1080p 只低
**0.12 分**（另一份独立素材测得 -0.22），说明"内部 1080p 构图 + 编码时 lanczos 下采样"
确实是**超采样式降规格**，不是糊。

### 2.4 分辨率：下采样合法，上采样是 fail

结构性不符是 **fail**（不是"没法查"）：

- 成片分辨率 **> 内部构图 1920x1080**：上采样不是合法交付（把 1080p 包装成"更高分辨率"）；
- 宽高比不是 16:9 横屏；成片尺寸与 `timeline.video` 声明的交付尺寸不一致；读不出成片分辨率；
- **下采样交付是合法配置**：内部构图恒 1080p，编码时 lanczos 缩到 720p / 540p。此时 qavmaf
  **在成片分辨率下比较**——参考流在 ffmpeg 滤镜图里用 `scale=w:h:flags=lanczos` 缩到成片分辨率
  （与 `FrameSink` 编码时同口径，不用 PIL resize），返回的 `ref_scale` 记录映射关系。
  VMAF 阈值仍按 1080p 标定沿用（实测 720p 与 1080p 的 VMAF 差不到 3 分）。

### 2.5 实测耗时与成本

| 项 | 实测 |
|---|---|
| 29.011 s 示例片全片（870 帧，1080p 交付） | **14.2 s**（同机负载高时同一份代码测到过 28.8 s，见下"成本口径"） |
| 720p@24 交付（696 帧） | **7.2 s**（帧数少 + libvmaf 比较分辨率低） |
| 分项吞吐 | 参考帧渲染受 ffmpeg 消费速度限制；libvmaf threads=min(8, CPU) 时约 124–160 帧/秒（threads=0 只有约 20 帧/秒） |
| 抽样模式 | `--vmaf sample`（每 5 帧取 1）实测 8.0 s 跑完 184 帧，VMAF 与全片差 0.34 分 |
| 分数稳定性 | 对 n_threads **完全不敏感**（threads=0/1/4/8/16 与跨进程复跑的逐帧分数 sha1 全同） |

**成本口径要说清**：全片门禁 = 参考帧渲染 + 比较，模板场景 1080p 约 **0.5× 片长**（29 s 片 14.2 s）；
创意场景 `draw_frame` 更重（模板 6–10 ms/帧，复杂场景 30–50 ms/帧），整体按 **0.4–1× 片长** 估，
12 分钟片按 0.4× 外推约 **5 分钟**。**同一台机器负载不同能差近 2×**（另一轮同代码实测 28.8 s），
所以这里只写"这一跑"的数，不写承诺。纯 libvmaf 比较（参考帧已就绪）约 1.2× 实时——
**别把"纯比较的 1.2×"当成端到端成本**。

**迭代期用 `--qa-quick`**：G11 VMAF（130–180 s）+ G12 ASR（42 s）占 `--stage qa` 的大头
（同一片实测 210 s → 53.8 s）。`--qa-quick` 把这两项记 skipped 并写明原因（**不等于通过**），
其余门禁照跑；`--no-asr` 只跳 ASR。交付前必须再跑一次完整 `--stage qa`。

**qa 比渲染还贵**：29 s 示例片 `--stage all --cost` 实测总 **47.3 s**，
其中 `frames` 12.5 s、`qa` 23.9 s（VMAF 14.2 + ASR 8.7 + 其余）。
决策影响：**批量出片的瓶颈在质检而不是渲染**——想压回渲染量级就 `--vmaf off` 或 `--vmaf sample`。

### 2.6 单独跑 / 可证伪性

```bash
python qavmaf.py --film out/film.mp4 --timeline work/timeline.json \
    --scenes scenes.py --script film.json --mode full --out work/qa/vmaf.json --json
# 退出码：0=pass；1=fail；2=skipped（CI 必须把 2 也当"没通过"处理）
python qavmaf.py --selftest     # 内置自检：验证三档语义不许"没查写成通过"
```

**证明它真的在查**：把 `crf` 从 18 调到 36 重渲一遍，G11 **必须**从 pass 掉进 fail。
不掉就是参考帧/对齐环节没接对。

---

## 3. G12：ASR 回读（`qaasr.py`）

### 3.1 为什么

容器 / 响度 / 帧 / 音画同步这几项质检都建立在一个假设上：
**成片音轨里念的就是剧本那几句话**。可是 TTS 缓存串了、换声线时漏了某句、混音把某段压没了、
重新渲了但音轨是旧的——这些从容器和波形上都看不出来。把音轨转回文字逐句对账才能发现。

### 3.2 引擎优先级与匹配方式

1. **faster-whisper**（本机已装，import 失败才降级）→
2. **ffmpeg whisper 滤镜**（ffmpeg 9.0.2-full_build 带 `--enable-whisper`，实测有 whisper 滤镜、没有 asr 滤镜）→
3. 两者都不可用 → `skipped`（**不许把"没查"写成 pass**）。

匹配：按 `timeline.json` 每段 `start/end` 取 ASR 结果里落在窗口内的文本，
去标点 / 空白 / 数字写法差异 / 常用繁体（whisper 中文输出常夹繁体）后做**字符级多重集召回**。
- 字符级：中文没有词边界，词级召回不成立；
- 多重集而不是集合："是"这种字重复出现要计数，否则少一句也能凑出高召回。

每句还报 ASR 首字相对 `voice_start`（缺省 `start`）的偏移，`|偏移| > 0.35 s` 给 warning。

### 3.3 三档语义与阈值

| 档 | 条件 | 账本 |
|---|---|---|
| `fail` | 字符召回 **< 0.72**（`render.QA_ASR_RECALL_WARN`） | G12 = fail |
| `pass` + warning | **0.72 ≤ 召回 < 0.85**（`render.QA_ASR_RECALL_PASS`） | G12 = pass，但提示"可能串了缓存" |
| `pass` | 召回 ≥ 0.85 | G12 = pass |
| `skipped` | 没拷 `qaasr.py` / `qa.asr.enabled=false` / 两个引擎都不可用 / 模型下载失败 / 成片没音轨 | G12 = skipped，写明原因 |

按片覆盖：`"qa": {"asr": {"recall_pass": 0.85, "recall_warn": 0.72, "model": "small"}}`。

### 3.3b 时间戳可信度（`coverage` / `confidence`）：召回之外的第二个问题

字符召回只回答"成片里的词和剧本对得上吗"，不回答"**时间戳可信吗**"。后者才是字幕对齐、
cue 落位与卡点判定的前提。G12 因此附加三个字段（**不改召回判据**，旧 CLI 行与 JSON 原样保留）：

| 字段 | 含义 | 拿不到时 |
|---|---|---|
| `coverage` | 有**可信实测时长**的旁白行占比。时长来源按权威性：`voice_span`（TTS 实测 `voice_start..voice_end`）> `words_abs`（TTS 词级首末跨度）> `asr_words`（成片 ASR 词级跨度） | 记 **None**，原因写进 `timing.duration_degraded`——**永不写 0**（0 会被读成"全不可信"） |
| `confidence` | 段级时间戳可用率 × (0.5 + 0.5 × 词级首字覆盖率) | 一个可用时间戳都没有时记 **None** |
| `timing` | 上面两项的降级原因明细（`oov_degraded` 等） | — |

**词典外字符是已知坑**（whisperX 的公开局限）：数字、外币符号、缩写常常拿不到词级时间戳，
backtrack 失败时回退整段。本项目的口径是**显式降级**——这类行的 ASR 时长不采信（记 None + 原因），
不进置信度分子，并在 gate detail 与 warnings 里点名，而不是给一个看起来正常的 0。

> 为什么这比"再多算一个分数"重要：时间戳不可信时，字幕会悄悄错位、cue 会落在错误的拍上，
> 而所有基于"时间戳存在"的门禁仍然全绿。

### 3.4 为什么默认线是 0.85 而不是 0.95

实测（29 s 示例片，含 "DeepSeek 4.1 Flash / DeepSeek Harness" 这类中英混排专名）：

| 场景 | 召回 |
|---|---|
| 干净示例片 1080p（4 段全对上、缺句 0） | **0.803** |
| 干净示例片 720p@24（同剧本） | **0.853** |
| 干净示例片（另一轮） | **0.811 – 0.828** |
| 丢句反证：把 l03 从音轨剪掉、timeline 仍写 3 句 | **0.677**（`missing_lines=["l03"]`、gate=fail、exit 1） |

0.803–0.853 不是流水线坏了，是 ASR 对中英混排专名的正常误差——实测把 "DeepSeek 4.1 Flash"
听成过 "DIXX4.1flash"、"DeepX Carnacy" 等变体，但 4 段**全对上、缺句 0**。
所以这条门禁的定位是**"抓整句丢失 / 音轨不是这一版"，不是逐字校对**：

- **< 0.72 才说明"整句丢了 / 音轨跟剧本不是一套"**——这是真正要阻断的；
- 0.72–0.85 给 warning：仍然出片，但提示可能是缓存串了；
- **≥ 0.95 会把干净的示例片判成 fail**，所以不能拿短测试片的 0.985（19.87 s 纯中文素材，
  没有专名）当默认线。

### 3.5 实测耗时

| 阶段 | 实测 |
|---|---|
| 模型加载（small，CPU int8） | 1.99 s |
| 转写 28.9 s 音轨 | 3.79 s（RTF ≈ 0.13） |
| 合计（第一次实测） | **6.18 s**（`elapsed_s`） |
| 合计（全链 `--stage all` 里） | 1080p 交付 **8.7 s** / 720p 交付 **6.4 s**（同机负载与交付时长不同） |
| 模型体积 | 484 MB（HF 缓存 972 MB = fp16 + int8 两份），内存峰值 < 1 GB |
| tiny 模型 | 只适合快速冒烟：加载 1.36 s、转写 0.50 s，但错字多、时间戳只到整秒 |

### 3.6 两个已知限制（写下来别装看不见）

1. **中英混排专名会掉召回**：这是判据本身的限制，不是片子坏了。真要更严就按片覆盖
   `recall_pass`，但要先确认"专名被听错"和"真的丢了句"能区分开——用 `missing_lines` 定位。
2. **偏移检查依赖 `voice_start`**：手搓的 timeline 若没有 `voice_start`，偏移会退化成"相对段 start"，
   于是每句都多算一个 `lead`（默认 0.55 s）→ 全片报偏移 warning。`filmkit.build_timeline` 写的
   timeline 一定带 `voice_start`，只有手搓才会缺。

### 3.7 单独跑 / 可证伪性

```bash
python qaasr.py out/film.mp4 --timeline work/timeline.json --script film.json \
    --model small --lang zh --out work/qa/asr.json
# 退出码：0=pass；1=fail；2=skipped
# 阈值只有一份权威：qaasr.py 的 QA_RECALL_PASS=0.85 / QA_RECALL_WARN=0.72，
# render.py 的 G12 直接引用同一组常量（CLI 默认值与 --recall-pass/--recall-warn 同源）。
python qaasr.py --selftest                    # 不联网自检
# 离线回放（CI 用，不加载模型）：
python qaasr.py film.mp4 --timeline ... --asr-json <已有 ASR 结果.json>
```

**证明它真的在查**：拿一条音轨把某句剪掉、timeline 不动，G12 **必须** fail（实测召回 0.677、exit 1）。
不 fail 就是窗口/对齐没接对。

---

## 3.5 R1：独立终检评审包（`--stage review`）

门的不是画面，是**评审有没有真发生**。制作方自检有确认偏差，最常漏的是「我以为我做了」那部分，
所以交付前要把成片、逐镜关键帧、机器门禁摘要、一份可逐条打勾的清单打包，交给干净上下文的评审者。

```bash
python <SKILL_DIR>/scripts/render.py --script film.json --work work --out out/film.mp4 --stage review
# 产物：
#   work/review/PACKET.md        评审者唯一入口（清单 + 输出格式 + 门禁现状）
#   work/review/packet.json      机器可读清单（内容指纹 / 段数 / 帧来源 / 门禁摘要）
#   work/review/frames/          每段 enter / settle 各一张（帧号来自 timeline.review，layout 阶段算死）
#   work/review/_sheet.png       联系表（每行一段，左 enter 右 settle）
```

- **帧从成片抽**，不是重渲：评审要看的是"交付出去的那一版"。成片缺失直接拒绝，不降级成重渲。
- **帧号只有一个来源**：`timeline.review.marks`（`--stage layout` 写入，hold 之后算，所以短段/竖屏逐类停留都跟着对）。
- R1 判据：**0 张帧 = fail**；少于 2×段数 = fail（缺证据等于评审失明）；齐了记 pass，但仍注明
  「要人/评审 agent 看过才算过」——生成评审包不等于完成评审。
- 评审者必须按 `PACKET.md` 的格式逐条回 `✓ / ✗ / 无法验证`，✗ 与「无法验证」都要给帧号或文件名。
  **说"整体感觉不错"等于没评。**

## 3.6 G14：卡点网格（--stage qa）

### 3.6.1 为什么单独一条

卡点错位**不会让画面糊、也不会让响度不对**——它只是"看着不对"。G9 深检量闪烁/空窗，
G11 量编码损失，G12 量旁白是否对得上，没有一条能回答"这个音效真的落在鼓点上了吗"。
而它恰恰是卡点片最容易翻车的点：BPM 手改过、BGM 换过、剪辑重排过，
work/beat_data.json 还是上一版，音效就整片偏半拍。

### 3.6.2 判据

| 情况 | 结论 |
| --- | --- |
| 本片没有 `beat:`/`bar:` 锚点 | skipped：非卡点片（**不假装通过**；判的是锚点，不是"有没有 music.wav"——score 路线也有音乐，但没做卡点） |
| 有锚点但 work/beat_data.json 不存在 | fail：先跑 --stage beats |
| 网格 ok=false | fail：有锚点却定不了拍（氛围乐/纯人声属正常，但那就不该做逐拍卡点） |
| residualMs > 30 | fail：等距不成立，卡点必然漂 |
| `beat:`/`bar:` 锚点的落点与声明差 > 1 帧（33ms @30fps） | fail：用 `filmkit.cue_time` 按声明值复算（含 `bar:3+0.1` 的偏移），列出前几条与偏差毫秒 |
| 以上都没有 | pass：报 BPM / 拍数 / 残差 / 核对了几条卡点锚点 |

为什么容差是 1 帧：抢拍/拖拍是合法表演手段，但超过一帧就不是表演而是没卡上。

### 3.6.4 网格绑定曲目（musicFp）

`work/beat_data.json` 里记着它来自哪一份 `music.wav`（`musicFp` = 该文件 sha1 前 16 位）。
G14 会比对当前音乐与网格的指纹：

- 不一致 → **fail**，点名「先跑 --stage beats」；
- 旧网格没有这个字段（v3.1.0 之前的产物）→ 有音乐就重算一次，不复用；
- 本片没有任何 `beat:`/`bar:` 锚点 → 不校验（非卡点片）；有锚点但音乐缺失时仍然校验并报错。

为什么必须绑：换 BGM 而不重跑 beats 时，旧网格会让 G14 拿**上一首曲子**的拍点去判这一版
成片 —— 那种 pass 毫无意义。这条也是修 `--stage all` 顺序缺陷的副产品：修之前网格总是
建在上一轮的音乐上，但没人看得见；加上指纹之后它当场就红了。

> `--stage all` 的固定顺序是 `… → score → cues → sfx → audio → …`：**必须先有这一版的
> 音乐，`cues` 才能解拍**。单跑 `--stage cues` 时如果 music.wav 不存在，会写出 ok=false 的
> 占位网格，后续 `beat:` 锚点会明确报错而不是静默落到 0 秒。


### 3.6.3 自己验一遍

    python <SKILL_DIR>/scripts/render.py --script film.json --work work --stage beats
    # 看 BPM / T / 首拍 / 残差；残差 >15ms 会打 WARN
    python <SKILL_DIR>/scripts/render.py --script film.json --work work --stage qa
    # out/QC-REPORT.md 里找 G14 那一行

> skipped 不等于通过：非卡点片的 skipped 要在交付说明里写明"本片没做卡点"；
> 卡点片报 skipped 说明音乐没读到，属于配置漏项，不是"不需要"。

## 3.7 G15：时长下限（--stage qa）

### 3.7.1 为什么单独一条

intake 里用户明确回答过「不少于 3 分钟」，但这句话过去只在 layout 阶段 `print` 一行
（`下限时长 180.0s / 实际 204.29s`）——删掉几句台词让成片掉到 2 分钟，**没有任何门禁会红**，
交付凭据里也查不到这条要求。要求写下来了却没进证明链，等于没要求。

### 3.7.2 判据

| 情况 | 结论 |
| --- | --- |
| `design.structure.target_sec` 没设 | skipped：这次没有时长下限要求 |
| target_sec 不是数字 | skipped：写明拿到的原值 |
| 实测 < target_sec × 0.97 | fail：写明实测/下限/差多少秒（差多少决定补一句还是重写一段） |
| 实测 ≥ target_sec × 0.97 | pass：写明实测与余量 |

容差 3%：TTS 时长本身有几十毫秒级抖动，不让 1–2 秒的舍入把人卡死。
注意 G15 只判**下限**：成片一长到底仍由实测旁白决定，不要靠拉白凑时长。

## 3.8 review：独立终检的结论必须可签核（--stage accept --gate review）

`--stage review` 只证明「评审包生成了」；`R1` 的 detail 自己写着「要人/评审 agent 看过
才算过」——但过去系统里**没有任何地方**记录「谁看过、结论是什么」，评审有没有真的发生
无从证明。v3.1.0 起它变成第五道人工签核闸：

    --gate: style | stills | facts | review | release

签 `review` 的前提是 `work/review/PACKET.md` 真的存在（证据不在就拒绝签核）；
签核同样绑内容指纹——改了剧本 / 场景 / 设计，旧签核自动失效。建议的 note 写法：
「谁评的、几条阻断项、每条怎么处置（改了 / 反证不成立）」。

**review 闸的语义是「独立终检结论已回收」**（无论结论是通过还是不通过），不是「评审通过」：
它只证明评审真的发生过、结论被记录；放行与否由 `reviewloop.py score` 的加权分、问题台账和
`scored-pass` 决定。评审者不要把「review 闸还没签」当作不能给结论的理由（曾导致死锁：
评审说唯一阻断是该闸未签 -> 制作方等评审通过才敢签 -> 永远不通过）。制作方应在拿到首份结论后
就按真实结论签核并推动修复/复核，不能等评审通过后再补签，也不能把签核写成“评审通过”。

另外：评审通过后重跑 `--stage review` 会把 R1 从 fail 刷新为 pass，QC 结论行随之从「未通过」
变为「有条件通过/通过」；reviewloop 已把这种 R1 回声归一化，不再因此判 `QC_REPORT_CHANGED`。

> `--stage review` 还会顺手产出 `work/review/REVIEWER-BRIEF.md`：评审范围（联系表 +
> 4 张关键帧）、必须回答的 5 问、输出格式、15 分钟时限。实测让评审者逐张看 40 帧会 40 分钟
> 不返回；收敛成这份任务单后 15 分钟给完整结论。派评审时把它一起发过去。

### 3.8.1 B 站发布物料（默认随 --stage all 生成）

- 时机：`render.py --stage all` 在 **成片 + QA 通过 + editlist** 之后调用 `publishkit`，输出到 `out/publish/`；`--no-publish` 可关闭。失败只打印 `[WARN]`，不阻断成片，但状态机会提示补齐。
- 文件：`cover-bilibili-1920x1080.png/.jpg`、`cover-bilibili-1146x717.png/.jpg`、`bilibili-publish.json`（标题、时长、要点、章节时间码）、`bilibili-publish.md`（人读版）。
- 封面字体：优先用工程随附的 Noto Serif/Sans SC VF（按 `VSTUDIO_COVER_FONT*` 环境变量 → `design.visual.cover.font` → work 上级目录字体目录的顺序查找）；找不到才回退 `filmkit` 默认字体链。标题按词/标点边界折行，不拆“更新 / 了什么”。
- 简介：`film.publish.description/highlights` 可覆盖；否则从各行 `sub`/`big` 自动提炼“本片要点”并附章节表。
- 状态机：签核齐但缺发布物料时 `make.py next` 报 `step=publish`（不报 done）；补跑 `make.py cover` 与 `make.py publish-kit` 即可，或重跑 `--stage all`。
- `make.py auto --json` 成功结果含 `publish` 目录；终端会打印物料路径或缺失提醒。`verify --delivery` 仍只做评审与签核编排，不生成物料。

## 3.9 评审包的门禁摘要是快照，不是现状

`PACKET.md` 里的「门禁现状」是**生成本包那一刻**的读数。签核或重跑 qa 之后它就过期了——
实测发生过评审者拿旧摘要（`pass 13` / `signoff 未签`）把已经修好的事报成阻断项。
现在该节标题写明「本包生成那一刻的快照」，标注快照时刻，并把 `out/QC-REPORT.md` 指成
唯一权威。改过内容要重跑 `--stage qa` 再重新生成评审包。

## 3.10 画面字段改了却只跑 layout？现在会自动合并（声音字段才失败）

`st_layout` 的 line 数据来自 `work/tts.json`，而 tts.json 存的是**整条 line dict**
（含 `type/items/stats/steps/series/big/kicker/sub/chapter`）。所以「只影响画面、不影响语音」
的字段一改，只跑 `--stage layout` 会用上一轮 tts 时的旧值——timeline 落盘成功、退出码 0、
stills 也照出，但画的是旧图。

两类漂移分开处理：

| 漂移 | 判定 | 理由 |
| --- | --- | --- |
| 画面字段（`type/items/stats/steps/series/sides/big/kicker/sub/chapter/quote/by/subtitle`） | **自动合并**并从剧本覆盖，打印合并了哪些行 | 这批字段对音频零影响，合并是完整修复；逼用户重跑 TTS 与「改字幕 TTS 可复用」矛盾 |
| `text` / `kind` / 行集合（增减句） | **失败**（`SystemExit`，给出重跑命令） | 音频已按旧内容合成，合并只会得到声画不一致 |

合并时的提示长这样（不是错误，是让你知道 timeline 用的是新字段）：

    [note] 剧本的画面字段已合并进时间轴（不必重跑 tts）：l08、l19

声音字段漂移则明确失败并给命令：

    [layout] 这些改动**影响声音**，work/tts.json 是旧的，画面对不上旁白：
       text/kind 改了：l05
    修法：重跑 --stage tts（没改的句子命中缓存，只补改动的）

## 3.11 G17：平台交付规格（--stage qa）

### 3.11.1 为什么单独一条

`platforms.py` 早就有规格矩阵与 `check_delivery()`，但预检与 `qa` 从未调用它——成片可以 16:9
横屏发抖音、也可以超过时长上限，直到上传后才发现。G17 只做**接入**：判定数字全部来自
`platforms.py`（不编造官方数值、不联网核对最新规则、不自动上传发布）。

### 3.11.2 平台从哪来 / 什么时候跑

优先级：显式 `--platform` > `film.json` 的 `platform` 字段 > `work/intake.json` 的 `platform`
（`intake.detect_platform` 的关键词推断，带 `platform_inferred` 提醒，不当显式确认）。
都没有 -> 平台块 `status=n/a`、G17 记 `skipped`（**不默认 generic、不冒充通过**）。

- `render.py --stage qa`（`all` 收尾同样调用）：用 probe 的实测视频流宽高与 `format.duration`。
- `make.py verify --platform ...` / `auto --platform ...` 透传；`make.py next` 打印当前解析到的
  平台（只读，不跑 check_delivery）；`make.py report` 摘 QC 报告的 `| 目标平台 |` 与 `| 平台结论 |`。
- `precheck.py` 的 G17 静态侧见 [precheck.md](precheck.md)：尺寸取 `film.video`，时长只取
  `work/timeline.json` 的 total，没有就 `skipped`。

### 3.11.3 判据与三档状态

| 情况 | 平台块 status | 账本 G17 |
|---|---|---|
| 没有目标平台 | `n/a` | `skipped`（文案写明 n/a，不是通过） |
| 未知平台 id / 类型不是字符串 | `fail`（`unknown_platform`） | `fail` |
| `check_delivery` 的 fails：尺寸 / 比例差 >2% / 超时长上限 | `fail` | `fail`（阻断） |
| 交付尺寸未知 / 时长未知 / 平台时长上限未核对（视频号、小红书） | `skipped`（`unverified` 列出未确认项） | `skipped` |
| 以上都没有 | `pass`（提醒仍保留） | `pass` |

提醒（`warns`，不改变 check_delivery 的 ok，但写进 detail / 报告；不影响退出码，`--strict-gates`
只把 skipped 当失败）：

- `spec_observed_not_official`：规格来源 `observed`（生产规格表快照，非官方逐条核对）；
- `spec_inferred`：规格来源 `inferred`（如视频号 / generic，不能当官方规格引用）；
- `duration_limit_unverified`：`max_duration_s=None` 且平台在未核对名单（None ≠ 无上限）；
- `platform_inferred`：目标平台来自 intake 关键词推断；
- `orientation_mixed`：画幅方向不一致；
- `safe_area_layout_exceeds` / `safe_area_subtitle_exceeds`：当前布局的正文安全区 / 字幕带超出
  平台**经验**安全区（仅当画布尺寸与平台规格一致时比较）。

安全区：`platforms.py` 的百分比是排版经验值，报告照抄来源三档与 `verified_at`，并给出参考像素
矩形；不要把它当平台官方数值。

### 3.11.4 输出在哪

- `work/gates.json`：`items` 里一条 id=`G17`（状态为 pass/fail/skipped），另存 `platform` 块；
- `work/platform.json`：同一份平台块（`--stage qa` 写出）；
- `out/QC-REPORT.md`：顶部 `| 目标平台 |` 行 + 「三·六、平台交付规格（G17）」专节（目标平台 /
  平台来源 / 规格来源与快照 / 规格依据 / 安全区经验值 / 实测 / 平台结论 / 平台缺口 / 缺口与建议）；
- `python platformcheck.py --film ... --work ... [--platform ...] [--out out/PLATFORM-CHECK.md]`：
  独立的平台交付规格检查单（不自动上传发布，不声称官方最新）。

退出码延续账本口径：G17 fail 让命令非 0；skipped 默认 0、`--strict-gates` 下非 0。`make.py`
的汇总与 `verify` 都按同一份日志/报告显示，不另算一套。

## 4. 三道门禁一起关掉会怎样

`skipped` 是**合法的**（例如线上机器没装 faster-whisper、或 web 引擎路线），
但交付前请把每一行 `skipped` 的理由抄进验收话术：**"没查"必须说出来，不能混进"通过"里**。
`--strict-gates` 会把所有 `skipped` 升级成失败——交付流水线里建议开着它跑最后一次。

另外 `<SKILL_DIR>/tools/golden_frames.py` 是**像素级**金帧回归（不进门禁账本）：
`--check` 渲 3 帧算 SHA-256 与 `assets/golden_frames.json` 比对，
同环境像素变了 = fail，换机器（字体指纹不同）= skipped。改绘制代码后先跑它，再跑 `selfcheck.py`。

## 附：SKILL.md 正文迁入（原 7 质检门禁 / 7.0 交付凭据 / 7.0b 阶段新鲜度）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 7. 质检门禁（error 必过 / warning 别当看不见）

```bash
python render.py ... --stage qa     # 只读质检：分辨率/音轨/时长/响度/真峰/锐度比/黑帧/字幕条数 + 帧级深检
python selfcheck.py                 # 技能自身回归（150 条针对真实缺陷的断言）
python qa_frames.py out/film.mp4 --cues work/cues.json   # 单独跑帧级深检，出 JSON + 图
# qa / all 收尾会自动写 out/QC-REPORT.md（机器可读交付结论）
#       并落 work/gates.json（三档 gate matrix）与 work/cost.jsonl（实测耗时台账）
```

### 7.0 交付凭据：`out/QC-REPORT.md` 与人工签核

> 这一节解决的是"**质检结论只活在控制台里**"——会话一断，"我查过了"就无从复现。

**三档状态**（这是最关键的语义，不许混）：

| 状态 | 含义 | 退出码 |
|---|---|---|
| `pass` | 本次**真的查了**且通过 | 0 |
| `fail` | 查了没过 | 非 0（除非 `--no-gate` 绕过，且会留痕） |
| `skipped` | 本次**没有执行**（没装 cv2 / 没写 visual_at / 没签核） | 默认 0，`--strict-gates` 下非 0 |

**"skipped ≠ 通过"** 是这套机制的全部意义：以前"没查"和"查了没事"在输出上都叫"没报错"。

```bash
cat out/QC-REPORT.md                          # gate matrix + 实测值 + 签核 + 耗时，交付时一起给
python render.py ... --stage qa --strict-gates   # 交付前：skipped 也算失败
python render.py ... --stage accept --gate stills --by <署名> --note "看过联系表"   # 签核（--by 必填）
```

**报告头部有「运行编号」与「输入指纹」两行**：前者是 `--run-id`（不给就按时间戳生成），
后者是 script / scenes / words / filmkit 四个内容的指纹。同一部片跑了好几版之后，
"上一版的门禁结论到底是什么"就靠 `work/runs/<runId>/` 里的快照回答（只归档小文件，
视频/音频/分块就地保留）。

**五道人工签核闸**（`style` 风格与声线 / `stills` 母版静帧 / `facts` 上屏数字 / `review` 独立终检结论 / `release` 成片验收）：

- 签核前会检查"证据产物存在"（如 `stills` 要求 `work/qa/sheet.png`），**没有证据不许签**——
  否则签核就是橡皮图章。
- 签核绑**内容指纹**（剧本 + `scenes.py` + 引擎）。改了其中任何一个，旧签核**自动失效**，
  报告里会标成 `skipped` 并写明"内容已变"。这不是麻烦，是防止"我签过了"变成空头支票。
- 逃生阀是 `--no-gate`（整体跳过签核检查），但会写进 QC 报告的"本次绕过的门禁"一节，
  **留痕不等于通过**。

**耗时台账** `work/cost.jsonl`：每个 stage 一行实测墙钟。**3.3.1 起默认写**（`--no-cost` 关闭）；复盘归因靠它，以前默认不写，事后只能凭感觉估。
它是 SKILL.md「环境与换机」里那张"排期公式"的对照（现已迁到 references/machine-facts.md）——公式从来没被验证过，现在有数据了。

### 7.0b 阶段新鲜度：别让旧产物混进新片

> 与 §1 的分块指纹同源：那里只修了 `frames` 一个点，其余 stage 此前是裸奔的
> （改了 `style` 后 `--stage audio` 仍读旧 `music.wav`；改了 `hold` 后 `--stage frames` 仍用旧 `cues.json`，**都不报错**）。

```bash
python render.py ... --stage explain          # 哪些阶段过时了、为什么、最小重跑命令
python render.py ... --stage qa --strict-stale   # 有过时就失败（CI / 交付前）
# 机读：问 stagewatch（render.py 的 explain 只打人读文本，不接受 --json）
python scripts/stagewatch.py --work work --json
```

机制：每个 stage 结束往 `work/manifest.json` 记一行 `{stage, at, inputs:{名:指纹}, outputs:{名:指纹}}`；
下次该 stage 开始前重算上游输入与自己的产物指纹。**默认只告警**（`--strict-stale` 升级为失败，
`--allow-stale` 显式放行并留痕）。改一句要重跑什么，见 [references/change-impact.md](change-impact.md)。


---

## 8. 2026-12 新增门禁 G18–G22（均先以 advisory 落地）

> `gates.ADVISORY_GATES = ("G16", "G18", "G19", "G20", "G21", "G22")`：`fail` 只进报告与修复建议，
> 不阻断成片输出、也不因 `--strict-gates` 升级；`skipped != pass` 的三态语义不变。
> 新判据都先做**附加字段 + advisory**，待真实片单标定后再决定是否升级为阻断。

### 8.1 G18 声明式变更校验（`changecheck.py`，P0-5）

回答"**该变的地方确实变了、没声明的地方没动**"：对比变更前（源/上一版）与变更后（成片/新版），
用 ffmpeg `ssim` + `psnr` 一次调用同时算全帧与声明矩形区域的逐帧指标，音频按 0.1 s 窗算 RMS dB 差与
波形相关。

```bash
python scripts/changecheck.py --before work/src.mp4 --after out/film.mp4 \
    --expect-changed "[1.2,3.4]" --expect-changed "@640,900,640,120" \
    --expect-audio-changed "[1.2,3.4]" --expect-removed "[5.0,6.0]" \
    --out work/qa/changecheck.json
# 退出码：0=pass；1=fail；2=skipped（没执行 != 通过）
```

声明语法：`[t0,t1]` 时间窗（秒）、`@x,y,w,h` 空间矩形（after 像素坐标）、`@all` 整帧，可组合
`[1.2,3.4]@100,80,640,360`。`--expect-removed` 同时校验视频区明显变化 + 该时段音频静音且**变更前
确有声音**（否则无法证明"被移除"）。未声明时段默认按全帧 SSIM/PSNR 下限检查稳定性（含矩形声明时
无法从全帧统计拆出未声明区域，该项记 `skipped` 并 warning，不改判 pass）。

可调阈值：`--ssim-changed-max`（默认 0.98）、`--ssim-unchanged-min`（默认 0.995）、`--psnr-changed-max`
（默认 35）、`--psnr-unchanged-min`（默认 38）、`--audio-window`（0.1）、`--audio-diff-db`（3.0；
另有波形相关 ≤ `AUDIO_CORR_CHANGED=0.85` 判"同响度换音色"）、`--audio-active-dbfs`（-40）、
`--audio-silent-dbfs`（-45）。注意 SSIM 对重编码敏感：未声明区下限建议先跑一次同源片标定。

接入建议（render.py `st_qa` 或素材线 F2/F3 负对照）：有显式 `--expect-*` 时才记 G18；没有声明时不
冒充 pass，记 `skipped`（"未声明变更"）。素材线可用 `--expect-removed "@x,y,w,h"` 做"裁剪后字幕带
确实变干净"的负对照。

### 8.2 G19 首帧与钩子（`qa_frames.report` 的 `first_frame` / `hook`）

`first_frame.status == "empty"` 或 `hook.status == "weak"` → advisory fail（或 pass + 备注，按标定）；
`fade_in`/`dark_open` 只留 warning。字段与阈值见 frame-qa.md §7。

### 8.3 G20 运动健康 / 纯色闪 / 冻结×有声（`qa_frames.report` 新字段）

读 `deep.json` 的 `motion_health` / `flash_colors` / `freeze_audio` / `bg_cycle`：`motion_health.flat_film`、
`flash_colors.unexplained>0`、`freeze_audio.strong` 非空、`bg_cycle.status=warn`（或 warnings 含
「背景周期闪动」）→ advisory fail；纯 warning 的 `hook`/`dead_runs` 等只进 detail。`--no-motion` 时这些字段为 `skipped`，G20 必须记 skipped（不能当 pass）。

### 8.4 G21 屏幕文字真实性与可读性（`qatext.audit_scan`，P0-4）

在既有 G13（只查框相交/越界/截断）之外，**加法式**做四项体检：WCAG 对比度（大字 3:1 / 正文 4.5:1，
按 854 视宽等效 ≥24px 判大字）、手机宽度等效字号（<16px 告警）、遮挡比例（正文 ≥15%、原子标签
>1%）、屏幕数字可追溯（口播/剧本/brief；≥2 位有效数字允许四舍五入；忽略编号/时钟/URL/版本号/
1 位无量纲短数字）。对比度从真实帧像素估计；数字只采每段 ≥30% 段长的**稳定帧**（避免滚动数字的
中间值误报）。G13 的 `find_conflicts`/`gate_result` 语义不动，G21 是独立 advisory 门禁：

```python
res = qatext.audit_scan(tl, scenes_mod, script, safe=K.SAFE, sub_band=K.SUB_BAND,
                        work=work, brief=brief_doc)     # 写 work/qa/text_audit.json
lg.add("G21", "屏幕文字真实性与可读性", res["gate"]["status"], res["gate"]["detail"])
```

也可单独取 `res["audit"]`（含 `contrast/readability/occlusion/number_trace/warnings`）。缺帧时对比度
`judged=False/checked=0` 写明原因；没有任何帧/文字框时 `audit_gate_result` 记 skipped。

### 8.5 G22 音画偏移统计门禁 / 切缝丢词（`qaasr.cut_word_loss`，P1-4 部分）

`qaasr.report` 新增附加字段 `cut_word_loss`（advisory）：对照 `words_abs` 与 ASR 片段，检查切缝是否
拦腰切断词、切缝 ±0.35 s 内 TTS 词与 ASR 文本字符召回是否 <0.6；warning 并入 `report.warnings`，
不改 G12 判定。另附 `asr_confidence`（有段级 `avg_logprob` 时为 exp(均值)，否则 None）。G22 的统计
偏移部分归 review/口径，本包只为它准备 `cut_word_loss.judged/seams/warnings` 数据与 `asr_confidence`。

### 8.6 G11/P1-10：VMAF v1 / CAMBI / 最差帧 / dist-delay

`qavmaf.py` 新增（默认全部关闭，v0 行为逐字节不变；`_build_filtergraph` 默认图不变）：

```bash
python scripts/qavmaf.py --film out/film.mp4 --timeline work/timeline.json \
    --scenes scenes.py --script film.json [--vmaf-model v0|v1] \
    [--vmaf-model-path my_vmaf.json] [--cambi] [--dist-delay 0] --out work/qa/vmaf.json
```

- `--vmaf-model v1`：要求 libvmaf 能加载 `vmaf_v1.0.0`；本机 ffmpeg 若没有 → **整门 skipped 并写明
  reason**（绝不拿 v0 冒充 v1）。`--vmaf-model-path` 自定义模型优先；路径会复制进临时目录后以
  `model=path=` 引用（避免 Windows 盘符冒号破坏滤镜解析）。
- `--cambi`：加 `feature=name=cambi`，报告 `cambi={enabled,status,mean,min,max,threshold}`；均值
  > `CAMBI_WARN=5.0` 只 warning，不阻断；不支持 → `skipped` + warning，VMAF 照常判。
- `--dist-delay N`：整数帧偏移（正=成片滞后 N 帧）；用 trim 物理裁帧对齐（不靠 setpts 偏移，防
  framesync 凑对错一帧）；|N|>300 拒绝。
- 逐帧最差与分位：`vmaf.worst_frames`（升序最多 8 条，含 `i/t/frame/vmaf`）、`vmaf.p1/p5/p10`。
- **非有限指标拒绝**：`_read_vmaf` 把 NaN/inf 逐帧分数记 `nonfinite_frames/nonfinite_at`，`report`
  直接判 fail 并写 errors（不再可能出现"NaN 比较恒 False → pass"）。
