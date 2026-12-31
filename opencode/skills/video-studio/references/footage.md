# 素材剪辑线（footage 模式）

> 一句话：**画面从现成素材来，声音和时间轴仍然由代码保证。**
> 零素材线（render.py + design.json）解决"没有画面可拍、要自己画"；
> 这条线解决"有画面素材（下载的、自己的、手上的片子），要按文案剪成片"。

## 0. 什么时候走这条线（分诊）

按顺序判断，**先素材后自绘**：

| 顺序 | 情形 | 走哪条 |
|---|---|---|
| 1 | 用户给了素材（视频 / 图片 / 链接 / 一个片子文件） | **footage** |
| 2 | 用户没给，但网上能找到可用画面（纪录片、新闻片、公有领域影像） | **先 fetch，再 footage** |
| 3 | 都找不到，或题材不该用现成画面（数据、抽象、品牌、动画） | 零素材线（render.py） |

两条线共用底盘：TTS 实测时长 → 时间轴 → numpy 采样级混音 → 两遍 loudnorm → 质检报告。
区别只在"画面从哪来"：零素材线来自 draw_frame(t, frame)，素材线来自 sources[].at + len。

> **素材不必提前准备好**：sources[] 可以直接写 url，--stage fetch 负责下载；
> 也可以写本地 path（推荐用于回归与离线复现）。

### 0.1 参考片逆向（用户拿来一条参考片时，先拆片再走本线）

如果用户给的是"照这条片子的节奏/镜头做"的**参考片**，不要直接把它当素材源剪——先跑参考片拆解：

    python <SKILL_DIR>/scripts/refbreak.py --video ref.mp4 --work work
    # -> work/ref/REFERENCE.md（L0 卡片 -> L1 概览 -> L2 时间线 -> L3 逐镜）+ timeline.json + shots.json

- 先读 L0 卡片与 L1 概览：实测取证（切点/每镜时长/动幅/亮度/饱和/平坦块/边缘/噪声/重复帧更新率/相位相关）
  不带 `~`；制作方式（代码渲染/录屏/实拍/静图推拉/静态停留/AI/混合）与复刻路线、`user_assets` 全部带 `~ 推断`。
- 若 `~` 路线是实拍/静图/录屏（R3/R4/R5）：按 L1 的 `user_assets` 让用户提供授权素材（写 `license_note`），
  再把 L2 的每镜时长/切点当节奏输入填 `lines[].shot.at` 或剪辑表；`timeline.json` 的 `shots[].start/end/dur`
  可直接消费（目前不自动接入，需手动/脚本对照）。
- 若 `~` 路线是代码渲染/静态停留（R1/R2）：改走零素材线 `render.py`（见 `references/reference-remake.md`）。
- `intake.py --ref ref.mp4`（或题材里写视频路径）会在问诊/定稿输出里先给 refbreak 命令；8 题答案与外观 brief
  不受影响。详见 [reference-remake.md](reference-remake.md)。
- 提醒：`~` 推断必须人工看 `work/ref/frames/` 复核；"时长/布局相似"不等于复刻成功，不承诺复刻质量。

> **这条线由问诊第 2 题决定**：`intake.py` 的 `mode` 若解析成 `footage`（用户自己选了素材剪辑，
> 或选了 `auto` 且题材是真实影像），`--finalize` 会直接给出 `footage.py` 的下一步命令，
> 并提醒**提案层不适用**。走到这里说明产线已经定过了，别再回头跑 `propose.py` 给素材线定外观。
> `mode=hybrid` 时**默认走形态 3**（素材打底 + 小面积叠加）：本线出底片 / 混音 / 字幕，再写
> `overlay.json`，最后由 `compose.py --stage all` 叠层 + 烧字幕 + 响度归一；**默认链路不需要 `propose.py` / `matchstyle.py`**。
> 只有**显式** `intake.py --finalize --hybrid-form 1` 才走按段拼接（形态 1：`render.py` 出图文段 + `concat`），
> 那时才需要在拼接前对齐风格（否则就是"纪录片接 PPT"）：
> ```bash
> python matchstyle.py --footage footage.json --work work --report               # 只看素材画像
> python matchstyle.py --footage footage.json --work work --apply --align-bars   # 锚配色 + 对齐画幅
> python propose.py --adopt --work work                                          # 换了调色板要重绑
> ```
> 它把 **图文段** 的底色/主色锚到素材上，素材本身**一个像素都不上色**。
> 反过来的做法（在素材上叠一层主题色）实测只会让素材发灰、发闷——那不是统一，是糊。

## 1. 契约：footage.json

与 film.json **并列、不通用**。完整字段见 schemas/footage.schema.json，
可跑通的模板见 assets/footage/footage.template.json。

```jsonc
{
  "title": "片子名",
  "sources": [
    {
      "id": "film1983",
      "kind": "video",
      "path": "media/source.mp4",          // 或 "url": "https://..."
                                           // 相对路径的基准是 **footage.json 所在目录**，不是当前工作目录
      "license_note": "出处/授权说明",       // F5 要求非空
      "treatment": {"crop": "1280:720:0:0"}, // 按源覆盖全片 treatment（浅合并；可选）
      "clean": {"burned_subs": true, "watermark": true,   // 已核实无烧录字幕/水印（可选）
                "why": "自己渲染的分镜，无字幕轨"},        // clean 必须带 why，否则 F2/F3 判 fail
      "burned_subs": {"y0": 750, "y1": 824},                 // 原片烧录字幕带（源像素）
      "watermark": {"x": 1580, "y": 16, "w": 316, "h": 44}   // 原片水印框（源像素）
    }
  ],
  "treatment": {                            // 画面治理：一次定义、全片复用
    "crop": "1576:660:172:80",
    "scale": "1920:804",
    "letterbox_color": "0x0b0c0e"
  },
  "video": {"width": 1920, "height": 1080, "fps": 30},
  "audio": {
    "voice": "zh-CN-YunyangNeural", "rate": "-6%",
    "env_gain": 0.05,                       // 素材原声（环境层）。0.12 时 F6 只剩 0.1 dB 余量
    "music_gain": 0.05,          // 0.10 会让 F6（旁白/间隙 ≥12 dB）过不去，见 §5
    "music": {"bpm": 92, "key": "Dm", "scale": "minor", "mood": "steady", "seed": 11}
  },
  "subtitle": {"size": 46, "margin_v": 38},
  "credit": {"text": "素材：<作品名>（<出品方>，<年份>）", "at": 188.0},
  "pacing": {"lead": 0.35, "tail": 0.55, "outro": 2.2},
  "lines": [
    {"id": "s01", "text": "朗读文本", "sub": "上屏字幕",
     "shot": {"source": "film1983", "at": 175.0, "why": "开场空镜"}}
  ]
}
```

四条硬规则：

1. **shot.at 是源文件内绝对秒数**，len 可省（省掉就跟随该句旁白的实测时长）。
2. **每句都要 shot**：只有一张图就一路指同一个源，at 不变。
3. **burned_subs / watermark 是门禁的输入**（F2/F3 做几何判定），
   --stage probe 会打印建议值，直接粘进 sources[]。
4. **license_note 与 credit.text 是交付条件**（F5），缺了直接 fail。

## 2. 十三个 stage（`--stage all` 只跑出片必需的 7 个：**fetch**→probe→tts→edl→cut→mix→assemble→qa——`fetch` 只在有源还没落地时才真跑，素材都在本地时自动跳过。**fetch 排在最前是硬依赖**：probe 要量本地文件，纯 `url` 素材没落地时 probe 会把全部源判成缺失并中止，于是"网上下载素材"的首跑连 fetch 都轮不到。transcribe / roughcut / locate 是**准备阶段**（定位镜头、口播粗剪），accept / explain 是**人工闸与诊断**，都必须单跑，`--stage all` 不跑它们；已确认的 `work/roughcut.json` 仍会被 edl 自动消费）

`--stage` 接受三种写法：`all`、单个名字、或逗号分隔的多个名前缀（`--stage cut,mix,assemble`，
按依赖顺序归一，不按书写顺序）。改了一镜素材时用 `--stage cut,mix,assemble,qa`，
不必整条 all；`--from cut` 等价于"从 cut 跑到尾"。

```bash
python <SKILL_DIR>/scripts/footage.py --footage footage.json --work work --out out/film.mp4 --stage all
```

| stage | 做什么 | 落盘 |
|---|---|---|
| probe | 素材体检（时长/分辨率/有无音轨），给治理建议与声明值 | work/sources.json |
| fetch | 下载/落地素材（直链走 urllib，页面走 yt-dlp；sections 只下时间窗）；**带素材缓存**（见 2.2） | sources[].path / dl/ |
| transcribe | faster-whisper 转写（喂 float32 PCM，绕开 PyAV 版本坑）；`--asr-words` 保留词级时间戳 | work/transcripts/*.json |
| roughcut | 口播粗剪候选：停顿/口癖/重拍/假起句（只列不删；`--list` / `--confirm` / `--audition`） | work/roughcut.json、work/roughcut_audition/ |
| locate | 关键词定位镜头（**中文关键词不要走 shell 参数**）；`--by-scene` 输出 scdet 镜头索引 | work/locate.json、work/scenes.json |
| tts | 逐句旁白 + 实测时长（复用 filmkit.tts_batch） | work/tts/、work/tts.json |
| edl | 时间轴 + EDL（越界镜头在这里拦住） | work/timeline.json、work/edl.json |
| cut | 按 EDL 切镜（统一画幅 + 抽原声当环境层） | work/segs/ |
| mix | 三总线混音（旁白 1.0 / 原声 0.12 / 配乐 0.10） | work/mix.wav |
| assemble | 拼接 + ASS 字幕 + 两遍 loudnorm | 成片 |
| qa | F1..F11 门禁 + 通用质检（含帧级深检，`--no-deep` 可关；F11 为 advisory） | out/QC-REPORT-footage.md、work/footage-gates.json、work/source-ledger.json |
| accept | 算指纹写 `footage-signoff.json`（`--by` / `--note` / `--reject`） | work/footage-signoff.json |
| explain | 只报哪些阶段过时、为什么、该跑什么（不跑任何阶段） | 无 |

--stage all 只跑出片必需阶段；素材都在本地时自动跳过 fetch，
transcribe / locate 是**定位镜头**用的准备阶段，单独跑。

## 2.2 素材缓存（同一素材不重复下载）

`fetch` 与检索结果走磁盘缓存，键是 **SHA-256(命名空间 + 规范化 JSON 载荷)**，不写 `dl/` 就命中：

| 机制 | 做法 | 为什么 |
|---|---|---|
| 键 | `cache_key(ns, payload)` → `hashlib.sha256` 全 64 位，JSON `sort_keys=True` | 内置 `hash()` 按进程随机化，跨进程缓存会全废；字段顺序不该影响键 |
| TTL | 默认 **24h**（`VIDEO_STUDIO_FOOTAGE_CACHE_TTL` 可改） | 素材几十上百 MB，过期不删等于把磁盘当无限 |
| 原子发布 | 同目录唯一临时文件 → `flush`+`fsync` → `os.replace`；异常先删临时文件 | 中断/失败绝不留下"看着像缓存"的半截文件，这是缓存能被信任的前提 |
| 并发合并 | `dl/.locks/<key 前两位>/<key>.lock`（`O_CREAT|O_EXCL`），同 key 后来者等锁；等不到（120s）就自己下载 | 同一素材被并行任务同时拉一遍是纯浪费；但**不能因为等不到锁就卡住出片** |
| 关闭 | `VIDEO_STUDIO_FOOTAGE_CACHE_OFF=1` / `use_cache=False` | CI 与回归要能拿到"每次都真下"的行为 |

默认目录 `<work>/.cache/footage`（删 `work` 即清干净）；`VIDEO_STUDIO_FOOTAGE_CACHE` 覆盖目录。
命中/未命中都打一行 `[cache] HIT/MISS/STORE <key 前 12 位>` 便于核对；`--force` 跳过读缓存但重下后仍刷新缓存。

> 只缓存**下载产物与检索结果**，不缓存转写结果（转写有自己的键与校验）。
> 自测：`python <SKILL_DIR>/scripts/footagekit.py --selftest`（29 条，覆盖命中/过期/原子性/并发合并/关闭开关）。

## 2.1 素材预算：至少要有几个独立来源（F8 的量化口径）

口径的唯一真源是 `footagekit.source_budget()`（常量 `SOURCE_PER_MIN_RECOMMENDED=3` /
`SOURCE_PER_MIN_MINIMUM=2` / `SOURCE_ABS_MINIMUM=3`）：

```text
分钟数        = 片长(秒) / 60
recommended  = max(3, ceil(分钟数 × 3))                 # 推荐：3 个独立来源 / 分钟
minimum      = min(recommended, max(3, ceil(分钟数 × 2)))  # 硬下限：2 个 / 分钟
```

| 片长 | 推荐来源数 | 硬下限 |
|---|---|---|
| 45 s | 3 | 3 |
| 3 min | 9 | 6 |
| 6 min 25 s | 20 | 13 |

（按分钟向上取整，再夹**绝对下限 3 个**；短于 1 分钟的片子也是 3 个。）

**为什么要两条线**：只留推荐线会把正常片拦死；只留下限线，就会放过"2 张图撑 6 分钟"。

**F8 三档语义**（`footageqa.f8_source_variety`，与 F1–F11 一起注册在 `GATES` 里）：

| 判据 | 状态 | 说明 |
|---|---|---|
| `distinct < minimum` | **fail** | 明显偷懒：画面会全程是同一张图在平移 |
| `minimum ≤ distinct < recommended` | pass + **warning** | 画面重复度偏高，建议再补几个来源 |
| 单源连续 ≥3 镜 / 重复取景窗 >0 | warning | 指出是哪一段（同源且 `at` 相差 <0.5 s 算重复取景窗） |
| `licensing.allow_sparse_sources = true` | **skipped** | 显式豁免，detail 里写出 `why`；不许默认静默放过 |

**豁免写法**（先写明"为什么可以这么少"，再放行）：

```jsonc
{
  "licensing": {
    "allow_sparse_sources": true,
    "why": "客户只给了两张授权图，且要求全程同一文物特写"
  }
}
```

**EDL 阶段就拦**：`--stage edl` 会用同一个预算先量一遍，低于硬下限直接 `SystemExit`
（切了 40 个镜头才发现只有 2 个源 = 白 cut 一遍）。两个逃生口：

```bash
python footage.py --footage footage.json --stage edl --allow-sparse-sources   # 低于硬下限也继续；F8 仍记 fail
python footage.py --footage footage.json --stage all --allow-missing-sources  # 有源下载失败也继续（默认 fail-closed）
python footage.py --footage footage.json --stage edl --strict-edl            # EDL 越界/缺镜头直接失败（默认只告警）
```

> `--stage edl` 默认 **只告警不阻断**（exit 0，`edl.json` 照常写出，并打印一行"未加
> `--strict-edl`"）。要当场拦，加 `--strict-edl`；全链 `--stage qa` 的 F1 仍会判 fail，
> 所以只跑 edl 阶段时别把 exit 0 当成"EDL 干净"。

## 3. 素材定位：从"我要讲这句话"到"用第几秒"

素材线最耗时的一步是**找画面**。流程：

```bash
# 1) 转写（全片音轨，small 模型在 CPU 上约 15–20 倍速）
python footage.py --footage footage.json --stage transcribe --model small

# 2) 关键词定位（一次可给多个词；返回候选时间码 + 上下文）
python footage.py --footage footage.json --stage locate --keywords "土城,茅台,乌江,金沙江"

# 3) 把候选时间码填进 lines[].shot.at，再跑 edl/cut/...
```

三条经验（都是踩出来的）：

1. **中文关键词不要走 shell 命令行参数**。Windows 控制台是 GBK，
   python x.py 茅台 传进 Python 的字符串已经乱码，在 UTF-8 转写文本里永远 0 命中——
   会让人误判"转写里没有这个词"。要么走本脚本的 --keywords（Python 内处理），
   要么把关键词写进 JSON 再读。
2. **地名容易被转写错**：茅台/毛台、娄山关/楼山关、土城/土成 会混着出现。
   给同义词，或用 --n 多看几条，别只看第一条。
3. **先用 at 落点，再看 1–2 秒偏移**。电影的镜头切换很密，差 1 秒就换了画面；
   cut 出来的片段先抽帧看一眼，不对就调 at（改一句重跑只要几秒）。

### 3.0 镜头边界索引（`--by-scene`，零新依赖）

关键词定位回答"哪句转写命中"，`--by-scene` 回答"这句话/这个画面落在第几镜"：

```bash
python footage.py --footage footage.json --stage locate --by-scene                    # 全部源出镜头表
python footage.py --footage footage.json --stage locate --by-scene --keywords 蓝色    # 只列命中镜头，并写带 [镜N] 的 locate.json
python footage.py --footage footage.json --stage locate --keywords 茅台               # 默认关键词定位（若 work/scenes.json 已存在会顺带标 [镜N]）
```

- 实现：`footagekit.detect_scenes()`（ffmpeg `scdet`，默认 threshold=10、最短 1.0s；老 ffmpeg 无 scdet 回退 `select(scene)+showinfo`）。
- 缓存：按 `(解析路径, size, mtime_ns, threshold, min_duration)` 走 `cache_key("scenes", …)` 存 `<work>/.cache/footage/`（与下载/检索缓存同一套 TTL 与开关）。
- 产物 `work/scenes.json`：每源 `scenes=[{i,a,b,dur,text,segs,hits}]`（有转写就按镜头对齐文本，没有就只有镜头表）；图片源跳过；`--by-scene` 不改默认关键词定位输出。

### 3.2 口播粗剪决策层（`roughcut`，候选只列不删）

口播/录屏素材里的长停顿、口癖、重拍常占 10%–30% 时长。`--stage roughcut` 扫转写 + 源音频能量，产出**候选** `work/roughcut.json`，不会自动改片：

```bash
python footage.py --footage footage.json --stage transcribe --asr-words   # 词级时间戳可选：口癖切点用词尾、可压句中停顿、可查切点切词
python footage.py --footage footage.json --stage roughcut --list          # 只列候选，不写盘
python footage.py --footage footage.json --stage roughcut --audition      # 另导出每个接缝试听 wav + 切点联系表 -> work/roughcut_audition/
python footage.py --footage footage.json --stage roughcut --confirm       # 确认候选：写 confirmed=true，edl 才会按 timemap 映射 shot.at
python footage.py --footage footage.json --stage edl                      # shot.at 仍写**原片秒数**，自动映射到粗剪后保留时间轴
```

| 候选类型 `reason` | 规则（保守） | 置信度 |
|---|---|---|
| `pause` 停顿 | 句间停顿 > 0.45s 压到**气口 0.18s**（`pad_in 0.08 + pad_out 0.10` ∈ 0.17–0.30）；句中停顿 > 0.30s 压到 **0.11s**（`0.05 + 0.06` ∈ 0.05–0.15）；从句中压停顿需要词级时间戳，否则整句转写受保护 | high / medium |
| `lead_silence` / `tail_silence` | 片头留 0.15s 引子、片尾留 0.20s 收尾，多出的静音裁掉（至少 0.10s 才动） | high |
| `filler` 口癖 | 中文表只认**独立成句**（嗯/啊/呃/额/那个/这个/然后/就是/所以说/怎么说呢…）或**句首**：叹词类可直接删前缀；"那个/这个/然后/就是/就是说"类**必须紧跟标点/空白**（防"那个人"被删）；剩余正文 ≥2 字；句中一律不删；`--filler-lang en` 有英文小表，`none` 关闭 | high（叠词/整句叹词）/ medium |
| `retake` / `false_start` 重拍/假起句 | 相邻句归一化后完全相同、前缀重拍、或字 bigram Jaccard ≥0.34（紧邻 ≤0.85s；长间隔 ≤2.5s 判假起句）；**删前留后**，且后句内容须 ≥ 前句 80%；后句更短（可能被放弃的重起）只进 `review` 不自动删 | high / medium；低置信只进 `review` |
| `stutter` 结巴 | 仅词级时间戳：相邻同词间隔 ≤0.5s 删前一个（连续 3 个删前 2 个） | high |

**四条纪律**：

1. **只产候选**：`work/roughcut.json` 含 `schema / params / keeps / removes / review / timemap / reasons / confidence / sources / stats / caps / cut_warnings / confirmed / candidate_sig`。默认 `confirmed=false`；只有 `--confirm`（或人工确认）后 `confirmed=true`，`edl` 才消费；候选一变 `candidate_sig` 变，旧确认失效、F10 会抓到 EDL 映射过期。
2. **硬上限**：单源删除时长占比 **>35%** 或删除区间 **>400 段** 直接失败（`RoughcutCapError`，提示先 `--list` 看候选再调 `--max-remove-ratio` / `--max-cuts` / `--filler-lang none`）；超限绝不写 `confirmed=true`。
3. **接缝 0.05–0.30s**：`roughcut_params()` 校验句间气口合计 ∈ [0.17, 0.30]、句中 ∈ [0.05, 0.15]；整段删除（口癖/重拍）会把两侧停顿一并收进删除区间并给相邻保留语音留气口。自然间隔本身 <0.05s 时在 `cut_warnings` 里点名。
4. **保护词**：删除区间统一从受保护语音里扣掉——有词级时间戳按词区间，否则按整句区间；口癖/重拍只删明确标记的那段，其余语音一律不碰。

**EDL 怎么消费**：`--stage edl` 自动读取**已确认**的 `work/roughcut.json`（`--ignore-roughcut` 可显式不用；未确认/坏文件只提示不套用）。`lines[].shot.at` 仍写**原片秒数**，`make_edl` 经 `roughcut_map_time()` 映射到粗剪后的保留时间轴；`len`（或省略时的 `shot_len`）仍在粗剪后域；`orig_at`、`edl.roughcut.sig/sources[].kept` 写进 `work/edl.json`，越界按**粗剪后保留时长**判。`--audition` 的产物：`work/roughcut_audition/seam_XXX_<源>_<原片秒>.wav`（接缝前后各 0.7s 拼起来试听）+ 切点帧 `*.png` + `sheet.png` + `manifest.json`（最多 40 个接缝，截断写进 manifest）。

切点丢词单独的 advisory 助手（词级时间戳由 `python footage.py --stage transcribe --asr-words` 产出）：`python qaasr.py --cut-word-loss --edl work/edl.json --transcripts work/transcripts --out work/cut-word-loss.json`（给了 `--roughcut work/roughcut.json` 则按 `keeps` 的原片坐标核对）；没有词级时间戳只记"未执行"；默认 exit 0，`--strict` 下切点切词才 exit 1；"未进保留区间"只作信息项（b-roll 源片台词本来就不一定进成片）。

## 3.1 公有领域素材抓取配方（实测可照抄）

历史 / 考据类片子最省事的素材源是 Wikimedia Commons（公有领域 / CC）。下面这套流程实测跑通过：

**Step 1 · 用 Commons API 查图，同时拿到许可**

```bash
curl -s "https://commons.wikimedia.org/w/api.php?action=query&format=json" \
     "&generator=search&gsrnamespace=6&gsrlimit=20&gsrsearch=%E5%8D%83%E9%87%8C%E6%B1%9F%E5%B1%B1%E5%9B%BE" \
     "&prop=imageinfo&iiprop=url|size|extmetadata&iiurlwidth=1920"
```

- `iiurlwidth=1920` 让 API 直接给出 1920 宽的缩略图 URL（`thumburl`），比下原图快一个量级。
- 许可与作者在 `extmetadata` 里（`LicenseShortName` / `Artist` / `Credit`），写进 `footage.json` 的
  `license_note`（F5 要求非空），片尾 `credit.text` 写作品名与出品方。
- 中文关键词直接放进 `gsrsearch`（URL 编码），**不要走 shell 参数**（Windows GBK 会乱码，见 §3）。

**Step 2 · 下载缩略图：主机与路径都有硬性要求**

| 坑 | 现象 | 正确做法 |
|---|---|---|
| 路径漏了 `commons` 这一层 | **一直 400** | 缩略图路径必须是 `/wikipedia/commons/thumb/...`；换成 `thumb.wikimedia.org` 却省掉这层同样 400 |
| 直接拉 `upload.wikimedia.org` 直链 | **429**（出口 IP 限流），批量下尤其容易 | 退避重试：等 1、2、4、8、16、32 秒（**6–8 次递增**）；还不行就降 `iiurlwidth` 或错峰 |
| 用原图 URL 而不是 `thumburl` | 单张几十 MB，慢且更容易 429 | 优先用 API 返回的 `thumburl`（已缩到目标宽度） |

**Step 3 · 下载后必须验真**（别信 HTTP 200 和文件大小）

```bash
ffprobe -v error -select_streams v:0 -show_entries stream=width,height,codec_name -of csv=p=0 dl/xxx.jpg
python -c "from PIL import Image; im=Image.open('dl/xxx.jpg'); print(im.size, im.mode)"
```

错误页也会以 200 落盘（文件大小看着"很合理"，ffprobe 报 `Invalid data found`）——这一步不能省。

**Step 4 · 取景：竖图与长卷两种配方**

- **竖图**（立轴 / 碑帖 / 竖拍照片）：**整幅居中 + 模糊暗底填充**——背景=原图拉伸铺满 + 强高斯模糊 +
  压暗到 0.44；前景=清晰原图整幅放下，高占画布 88%。不要硬裁 16:9，会把主体裁掉。
- **长卷**（千里江山图这类）：**横向多窗口取景**，按横向位置切窗口 `x0 = (W-cw) * p`，
  同一张画一次切 **4~6 个镜头**（不同 `p` 就是不同画面），比多找 4 张图更容易保持一致。
- 素材的馆藏编号 / 扫描色卡 / 水印按 §4 治理；出处卡要真的出现在成片里。

## 4. 画面治理：烧录字幕、水印、画幅

素材常带三种"不该出现在成片里"的东西：**烧录中文字幕**、**平台水印**、**不统一的画幅**。
treatment 一次定义、全片复用：

| 字段 | 作用 | 典型值 |
|---|---|---|
| crop | w:h:x:y，先裁（去字幕带、去水印带、去黑边） | 1576:660:172:80 |
| scale | w:h，再缩放（等比；不拉伸） | 1920:804 |
| color | 最后调色（eq=...），统一不同素材的色差 | eq=saturation=0.92:contrast=1.04 |
| letterbox_color | 补遮幅的颜色 | 0x0b0c0e |
| motion | 静帧运动（只对图片源生效） | `{"kind":"in"}` / `"pan-right"` |

**静帧运动**（只对图片源生效）：`treatment.motion` 或 `sources[].treatment.motion`。

- `kind`：`in` / `out` / `pan-left` / `pan-right` / `pan-up` / `pan-down`
- `from` / `to`：zoom 倍数（>=1.0）。平移强制两端同一个 zoom——两端不同会边平移边推镜，看着晃。
- **不写 motion** = 静帧原样铺满整镜。一张图停 3–7 秒会被"每 3–6 秒要有视觉变化"判为不合格，
  但确实需要定格（比如全屏引文）时可以不管。
- 运动按**本镜帧数**推进，同一镜重渲必然同结果；抽帧预览拿不到帧数时不加运动。

选配方的顺序（不要反）：

1. --stage probe 看建议值（默认把底部 12% 当字幕带、右上 8% 当水印区）。
   **probe 只对"比例不同或尺寸不足"的源给建议**：同比例且尺寸够的源会合成一行汇总
   （否则 56 个源会打出 112 行噪声，还会诱导你把白裁的 crop 写进契约）；
2. **抽一帧亲眼看**字幕带到底占哪几行（有些片字幕在正中间，自动裁底部反而切一半）；
3. 把真实区间写进 burned_subs / watermark，让 F2/F3 能判；
4. 定 crop，确认 at + len 都在源时长内。

> **别用 delogo 硬盖水印**：实测会留下竖条纹，比水印本身更显眼。
> 能裁就裁，裁不掉就换素材。

> **hybrid 里 treatment.color 只用来统一"素材之间"的色差**（白平衡/饱和度/对比度），
> 不要写成"向设计主题看齐"的色罩：那会让素材失去自己的色彩，也让后面的 matchstyle
> 失去可测的基准（它抽帧时会带上 treatment.color，色罩会把测量结果一起带偏）。

## 5. 门禁（F1–F11；F11 为 advisory）

```bash
python footage.py --footage footage.json --stage qa          # 出 out/QC-REPORT-footage.md
python footage.py ... --stage qa --strict-qa                 # fail 或 skipped 都算失败（交付前建议开）
#   ⚠ --strict-qa 与 render.py 的 --strict-gates 同口径：skipped 也算失败。
#   素材线新增帧级深检（qa_frames）：跑完会多一行 [deep] 闪烁/空窗/error 统计，
#   报告 payload 里多一个 deep 字段；不想跑可设 FOOTAGE_SKIP_DEEP=1。
```

| 门禁 | 查什么 | 判据 | skipped 什么时候出现 |
|---|---|---|---|
| **F1** | 镜头越界 / EDL 合法性 | at+len ≤ 源时长；镜头总长与时间轴差 ≤0.6s；图片源不参与越界（它的"时长"由 EDL 决定） | 没有 EDL；**或没有 sources.json / 源没探到 dur**（越界判定根本没执行 -> skipped 并写明"先跑 probe"，绝不记 pass） |
| **F2** | 原字幕残留（声明 `clean.burned_subs=true` 的源直接记 pass，报告里写 `declared_clean`） | burned_subs 与 crop 后可见区**几何相交**；**没写 crop 时可见区 = 源整帧**（没裁过就全都能看见） | 源没声明 burned_subs；**声明了但解析不出合法区间（y1≤y0 / w·h≤0 / 非数字）= fail**（不是 skipped）；连源宽高都拿不到（没跑 probe 且没 crop）才 skipped |
| **F3** | 水印残留 | watermark 与可见区几何相交（没写 crop 时可见区 = 源整帧） | 同上：没声明才 skipped，声明了但非法是 fail |
| **F4** | 音画等长 | 视频与音频时长差 ≤ 0.05s | 读不到流时长；**成片不存在也是 fail**（不是 skipped） |
| **F5** | 素材溯源 | 每个源有 license_note + 有 credit.text | 不会 skipped（缺就是 fail） |
| **F6** | 旁白/原声比例 | 素材线现在有旁白侧链（`audio.voice_duck_db`，默认 6 dB）：人声段自动压低配乐与环境层，间隙恢复。`music_gain` 默认已降到 0.05，两者一起保证这条判据能过 | **本镜窗口内**旁白 RMS 比无旁白窗口（lead/hold/tail）RMS 高 ≥12 dB；无旁白窗口要 **≥0.25 s** 才计入（`tail` 调小到 0.2 s 以下时该镜不计） | 整片没有任何 ≥0.25 s 的无旁白窗口（每镜 lead/hold/tail 太小）；音轨短于 1 s |
| **F7** | 人工签核 | 联系表存在 + 签核指纹匹配（指纹含 lines/shot/treatment/subtitle/audio/credit/pacing/licensing/sources/video/EDL——改配乐音量、`licensing.allow_sparse_sources` 或片尾出处卡同样失效） | 未签核 / 内容已变 |
| **F8** | 素材多样性 | `distinct < 硬下限` fail；`< 推荐` pass + warning；单源连续 ≥3 镜 / 重复取景窗 >0 warning | 写了 `licensing.allow_sparse_sources`（需带 `why`）；没有时间轴 |
| **F9** | 字幕排版 | 每条 ≤2 行、每行 ≤ 安全宽（`w - margin_l - margin_r`，与写入端同口径）、`MarginV + 行数×1.2×字号` 不越画布底 | 没有 sub.ass / sub.ass 里没有 Dialogue 行 / 剧本无字幕 / 没有 filmkit（量不了像素宽） |
| **F10** | 素材台账 + EDL 不变量 | ① 每个被 EDL 用到的源文件算 sha256 记 `work/source-ledger.json`；size/mtime 未变复用旧哈希，哈希与首次入账基线不一致 = fail（源被换；基线不被重跑洗掉，删台账才重新入账）；② 非图片源同一源区间 `[at,at+len)` 不得重叠 >0.05s（图片源复用合法；确需复用视频段在 `edl.json` 顶层写 `reuse_allow: {why}` 显式降级为提示）；③ 有词级时间戳时跑 `footageedit.edl_word_invariants`（映射误差 ≤6ms、词落本镜窗口、成片时间轴单调；**切点切词只进 advisory**）；④ 套用过粗剪的 EDL 必须与 `work/roughcut.json` 当前 `confirmed` 与 `candidate_sig` 一致，`shot.at` 与 timemap 重算一致 | 没有 EDL；没有词级时间戳只记"未执行"不判 fail |
| **F11**（advisory） | 接缝静音 | 成片 16k 单声道 10ms 帧，阈值 = 底噪（第 8 百分位）+6 dB；相邻旁白句的 `shot_start` 前后各看 1.2s 量"前段语音结束→后段语音开始"：句间 **0.17–0.30s**（成片按 pacing `lead+tail` 排轴、`lead+tail`>0.30 时窗口并上 `pacing_gap±0.10s` 再核）、句内 **0.05–0.15s**。超区间记 fail 但**不阻断交付、`--strict-qa` 也不升级**，报告写"有条件通过" | 成片不存在 / 少于两句 / 音轨短于 1s / 接缝前后 1.2s 内找不到语音过阈边界（纯静音/纯配乐） |

**F2/F3 为什么是几何判定而不是"看画面像不像有字"**：实测过图像判据（底部/中部能量比、
亮像素占比、跨帧静止度），在真实素材上正反例区间重叠——已治理的成片 1.41、
未治理的原片 1.81，任何阈值都会误杀一类。而"该裁的地方裁了没有"是几何问题，
有唯一正确答案。所以门禁只认声明 + 可见区，图像指标仅作为人工复核线索打印出来。

### 签核（F7）

--stage qa 会生成 work/qa/footage-sheet.png（每镜一帧 + 镜头号/时间码）。
看过之后写 work/footage-signoff.json：

```json
{"fingerprint": "<报告里的指纹>", "verdict": "approved", "by": "user", "note": "看过"}
```

指纹 = footage.json 的 **title / treatment / subtitle / video（fps/分辨率）/ audio（voice·rate·pitch·三路增益·music_file·music）/ pacing / credit / licensing / sources（id·kind·license_note·burned_subs·watermark）/ lines（id·text·sub·shot·hold） + EDL shots** 的规范化哈希（dict 排序、list 保序、float 归一 6 位、`1` 与 `1.0` 同值；不把 path/url 放进去——换机器不该失效）。
**改了台词、镜头、配乐音量或片尾出处卡，旧签核都会自动失效**（F7 变 skipped 并写明"内容已变"），必须重新看片。

## 6. 常见故障

| 现象 | 根因 | 修法 |
|---|---|---|
| 成片比旁白短、片尾被吃 | 尾留白没并进最后一镜 → 视频短于音频 | 已修：build_timeline 把 outro 并进最后一镜 |
| 音轨全空 / 混音没声音 | --download-sections 只给视频流，没有音轨 | 另下一路音轨，或换整段下载；probe 会报 audio=NO |
| 画面变形（人变瘦/胖） | scale 与 crop 宽高比不一致，被强行拉伸 | crop 后按**同比例**写 scale；或让 scale 省掉自动算 |
| 字幕烧不上去 / ffmpeg 报 No option name near | ass=filename='D:/a/b.ass' 里盘符冒号被当参数分隔 | 用相对文件名 + cwd（footageedit.assemble 已处理） |
| 成片底部还挂着原片字幕 | crop 没盖住字幕带 | 看 F2 报的区间，改 crop 或 burned_subs |
| 右上角台标还在 | crop 只裁了上下，没裁左右 | 水印在角上时，crop 要同时缩 x 与 w |
| 后段听不清旁白 | 原片自带解说，env_gain 太高 | 降到 0.03–0.06（默认已是 0.05）；F6 会量"旁白/背景差"，余量 <2 dB 会在 detail 里提示 |
| 转写一条词都没有 | 中文关键词走 shell，或 faster-whisper 没装 | 走 --keywords；或 pip install -U faster-whisper |
| locate 命中一堆不相干的 | 转写把地名转错 | 给同义词、加时间窗、看上下文再定 |
| 粗剪候选为 0 / 全是口癖误报 | 音频是数字静音，或口癖表/阈值不合素材 | 看 `work/roughcut.json` 的 `cut_warnings`（能量为空会退回转写句区间）；`--list` 核对候选，`--filler-lang none` 或 `--max-remove-ratio` / `--max-cuts` 调参 |
| 粗剪后 EDL 越界/总长对不上 | `shot.at/len` 还按原片时长写，或粗剪后可用素材变短 | `shot.at` 写原片秒数由 timemap 映射；`len` 属粗剪后域；看 `edl.roughcut.sources[].kept`；改过 roughcut 要重跑 `--stage edl` |
| F10 报"源文件哈希变了"/区间重叠 | 换了素材，或两个镜头用了同一段视频画面 | 确认是预期替换就删 `work/source-ledger.json` 重新入账；复用画面改取景窗，或在 `edl.json` 顶层写 `reuse_allow: {"why": "…"}` |
| F11 报接缝静音超目标 | 旁白按 pacing 排轴或混音底噪高，接缝不在 0.17–0.30s | advisory 不阻断：核对 `pacing.lead/tail` 与 `roughcut` 气口；需要快剪节奏就调小 lead/tail 或直接用 `roughcut` 的气口 |
| 改了台词但镜头没变 | EDL 用了显式 len（不跟旁白走） | 删掉 shot.len，让镜头跟随实测时长 |

## 7. 交付前对照清单

1. --stage qa --strict-qa 无 fail；报告里每个 skipped 都能说出为什么。
2. out/QC-REPORT-footage.md 里的时长/响度/真峰抄进回复，不要凭印象说"没问题"。
3. work/qa/footage-sheet.png **亲眼看过**，并在回复里说出具体观察（哪几镜、有没有错位）。
4. 片尾出处卡在成片里（F5 pass 只是"写了"，还要看它真的出现在画面上）。
5. `python <SKILL_DIR>/tools/footage_selftest.py` 全绿（该脚本当前 25 个用例；改了这条线的代码就跑一次，离线约 40 秒）；另跑 `python <SKILL_DIR>/scripts/sublint.py --selftest`（字幕可读性）。上游仓库级的 `tools/footage_roughcut_selftest.py`、`tools/footageqa_invariants_selftest.py` 不随本收编版分发。
6. 素材预算核对过：`distinct ≥ 硬下限`（F8 不是 fail / skipped；豁免必须写了 `licensing.why`）；F10 pass（台账/区间/词级/粗剪一致）；F11 若是 advisory fail 要在交付说明里保留告警。

## 附：SKILL.md 正文迁入（原 0.1 分诊：有素材走 footage，没素材才自己画）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 0.1 【铁律】先分诊：有素材走 footage，没素材才自己画

> 位置说明：本节排在 §0 之前是有意为之——**分诊永远排第一**，故放在 §0 之前；别为编号整齐挪下去。

> 用户说"做个视频"时，**先问自己手里有没有画面素材**，再决定走哪条线。
> 走错线的代价是整片返工（拿代码画的图文去顶"有真实影像"的需求，用户一眼就否）。

| 顺序 | 情形 | 走哪条 |
|---|---|---|
| 1 | 用户给了素材（视频 / 图片 / 链接 / 一个片子文件） | **footage 线**：`scripts/footage.py` |
| 2 | 没给素材，但**网上能找到**可用画面（纪录片、新闻片、公有领域影像） | **先 `--stage fetch` 下载，再走 footage 线** |
| 3 | 找不到，或题材不该用现成画面（数据、抽象、品牌、动画） | **零素材线**：`scripts/render.py` + `design.json` |

> **这张表现在由问诊第 2 题「制作方式」直接问用户**（自己画 / 网上素材剪辑 / 两者结合），
> 并按题材给推荐值（`--recommend`）：真实影像题材 → footage、数据/原理题材 → 自己画、
> 两边都占 → 两者结合。用户怎么选就怎么走；显式选择永远优先于推荐。
> 上表的"顺序"是**推荐逻辑**，不是"agent 自己猜"——别跳过这一问替用户定产线。

- **footage 线的契约是 `footage.json`**（不是 `film.json`）：见 [references/footage.md](footage.md)。
- **素材不必提前准备好**：`sources[]` 可以写 `url`，`--stage fetch` 负责下载；
  本地 `path` 更可复现。
- 两条线都遵守 §0 的其它铁律（音频先做、时间轴由实测驱动、采样级混音、交付前跑门禁）。
- 走了素材线，**提案层（`propose.py` / 设计 DSL）不适用**——外观由素材本身的调色与遮幅决定，
  不是"采样几个设计选一个"（`propose.py` 会在问诊记录 `mode=footage` 时明确提示这一点）。
- **"两者结合"有三种形态，先选对再动手**（详见 [references/hybrid-overlay.md](hybrid-overlay.md)）：
  1. **按段拼接**：素材段走 `footage.py`、图文段走 `render.py`，最后 `concat`（图文段占 30~90%）。
     **只有形态 1 才这么干，且必须显式选择**：`intake.py --hybrid-form 1`
  2. **整屏卡片覆盖**：基本不该用——素材被遮掉，等于没用素材
  3. **素材打底 + 小面积叠加**（`compose.py`，**技能默认形态**）：素材就是画面，
     只把"必要的一点信息"（一行对照、一个标注）按时间窗叠上去，自绘面积**设计目标 ≤15%**（`compose.py` 机器审计：warn 20% / fail 30%）
  **技能默认形态 = 3（代码默认同此）**：`intake.py` 的 `--hybrid-form {3,1}` 缺省为 3，形态落盘进
  `intake.json` 的 `hybridForm` 字段，`--finalize` 会打印「形态: 3」与 compose 命令。链路是
  `footage.py --stage all`（底片 / 混音 / 字幕）→ 写 `overlay.json` → `compose.py --stage all`
  （叠层 + 烧字幕 + 两遍 loudnorm）。**形态 3 不需要 `propose.py` / `matchstyle.py`**；形态 1 需显式 `--hybrid-form 1`，那时才要那两个。
  判断法：先想"去掉所有自绘，只留素材 + 旁白还成立吗？" 成立 → 形态 3；不成立且缺的是
  "对比/数据/流程"这类结构信息 → 形态 1。**别默认选 1**：实测 88% 时长画整屏卡片
  会被判"割裂"，改成形态 3 反而更统一、工作量更小。
- **别在素材上叠整帧主题色**：素材段保持原色（只有 crop/scale/遮幅 + 显式 `treatment.color`）。
  想让两段像一部片，方向反过来——素材不动，把**图文段的配色**锚到素材上：
  `python matchstyle.py --footage footage.json --work work --apply`（见 §0.1.1）。
  半透明色罩盖上去不会"统一"，只会让素材发灰、发闷、细节像蒙了雾。
