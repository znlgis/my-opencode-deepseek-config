---
name: video-studio
description: 做中文视频的两条生产线：(A) 素材剪辑 footage——有素材（本地文件/链接/网上下载）就按文案剪成片，自带素材检索、转写定位镜头、字幕水印治理；(B) 零素材——没有素材且找不到时用代码逐帧画。两条都走 edge-tts 实测时长排轴 + 采样级混音 + 自动质检。做视频/宣传片/纪录片/配音配字幕/把报告变成视频/修音画不同步/修画面糊，或提到 ffmpeg、字幕、分镜、混音时使用；开工先跑 intake.py 问完 8 个问题。 | Two pipelines for Chinese videos — footage-cut (source clips -> narration -> timeline) or code-generated frames; ffmpeg, edge-tts, subtitles, QA gates.
---

# 视频工作室（video-studio）

**视频 = 剧本 + 音频实测时长 + 画面（素材或代码生成）+ ffmpeg 编码 + 自动质检。**
两条线共用底盘（TTS 实测时长、时间轴、采样级混音、loudnorm、门禁），区别只在"画面从哪来"。

> 本文件只放**必须常驻**的东西：铁律 + 一条命令 + 目录。其余都在 `references/`，**卡住时按目录读一篇，不要全读**。
> `<SKILL_DIR>` = 加载技能时 `skill` 工具回报的 `resourceBase.path`（OpenCode 为 `~/.config/opencode/skills/video-studio`）；`tools/` 与 `schemas/` 也在 `<SKILL_DIR>` 下。

## 铁律（违反任意一条，成片一定出问题）

1. **先分诊**：给了素材/链接 → footage 线（`footage.py`，契约 `footage.json`）；都没有且题材不该用现成画面 → 零素材线（`render.py` + `work/design.json`）；两边都占 → 默认 hybrid 形态 3（`compose.py`），按段拼必须显式 `--hybrid-form 1`。
2. **先问诊**：`intake.py` 固定 8 题**一次问完**；没答完 `propose.py` 会拦。
3. **先提案再出片**（不论用户是否要求）：`propose.py` 采样候选 → 用户挑 → `--confirm` 冻结 `work/design.json` → 才允许渲染。纯修复/重渲可跳过并说明原因。
4. **音频先做**：时间轴由 TTS **实测时长**反推，**绝不按字数估算**。
5. **每帧是纯函数**：禁 `random`/`time()`，要随机用 `filmkit.hash2/hash3/vnoise`；同一帧号永远同一张图。
6. **文字落在安全区**：正文 `y ∈ [58, 974]`，字幕带 `y ∈ [872, 1030]`。
7. **原始帧直通**：PIL 帧 → `rawvideo` → libx264（CRF18）；**不要**用 `cv2.VideoWriter` 做中间文件。
8. **混音用 numpy 采样级叠加**，别用一条 ffmpeg 命令喂上百个输入（Windows 上会非确定性静音）；母带两遍 `loudnorm` 到 -16 LUFS / 真峰 ≤ -1 dBTP。
9. **声音跟着画面走**：提示点写在 `scenes.py` 的 `cues()` 或 `film.json` 的 `sfx.cues`，画面改了提示点自动跟。
10. **没看清就加停留**：`hold`（全局）/`lines[].hold`（单句）在语音后加停留；配乐 `bpm` 对齐小节。别整片放慢。
11. **指纹绑死**：签核绑内容指纹（剧本 + `scenes.py` + 设计），改任一即失效；`--resume` 会按分段指纹复用，改设计后自动重渲受影响段。
12. **交付前必须质检 + 亲眼看 3 张静帧**（`read`）。`skipped` 不等于通过，报告里要说明为什么没跑。
13. **默认 PIL 引擎**；要粒子形变/着色器质感才上 web（`--engine web`，需 playwright），换引擎要重做画面。
14. **交付前跑一次独立终检**（`--stage review`）：生成评审包，派**干净上下文**的 subagent 逐条给「✓/✗/无法验证」+ 帧号证据。评审包生成 ≠ 评审完成。

## 一条命令（推荐主路径）

```bash
python <SKILL_DIR>/scripts/make.py next      # 只读：现在到哪一步 + 只该跑的那条命令（免判断）
python <SKILL_DIR>/scripts/make.py new --title "一句话说清这条片子" --lines 6
#   → 只填 film.json 的 lines[].text（口语旁白 12–40 字）/ sub（字幕 ≤14 字）/ kind
python <SKILL_DIR>/scripts/make.py auto --brief "题材，时长下限，气质" \
  --set topic:"..." --set duration:at_least_3m --set tone:bright-lively \
  --set voice:female-bright --set music:upbeat     # 一次给全，省往返
#   → 问答→提案→停（exit 2，打印唯一下一步）；看一眼候选并排图，再：
python <SKILL_DIR>/scripts/make.py auto --candidate A     # 确认+出片+质检（默认快速档）
python <SKILL_DIR>/scripts/make.py verify --review        # 交付前：质检 + 评审包
#   交付档：加 --full（出片时算 VMAF+ASR，约 +45s）或 verify --strict --full-qa（skipped 也算失败）
python <SKILL_DIR>/scripts/make.py report                 # 交付摘要（照抄 QC 报告的数字）
```

- `make.py` 只**转发**给 `intake/propose/render`，不改它们的行为；子进程日志全落 `work/logs/`，失败才贴尾巴。
- **退出码**：`0` 完成 / `2` **需要人**（缺答案、要挑候选、缺剧本——按它打的那条命令继续，别重试）/ `1` 失败（贴了失败项与日志路径）。
  `auto` 的 `--json` 给机读结果（`{"ok":false,"need":"..."}`），省掉解析日志。
- 问诊答案不知道就先只给 `--brief`：其余选项题用推荐项补齐（输出会明写补了几项）；`--json-questions` 拿题目 JSON。
- 分步/细调时直接调原脚本（下表与目录）；`--stage` 支持逗号多值（归一序见「分阶段」）。

## 自检纪律（Tier 0-3，按这个顺序跑，别一路重跑全量）

1. **Tier 0** `precheck.py film.json --design work/design.json`：0 帧秒级，拦 statement 超 24 字被截、构图原料缺失、深色 wipe、同 type 连坐（见 [precheck.md](references/precheck.md)）。
2. **Tier 1** 亲眼看 3 张静帧（封面/数字卡/收尾）+ 联系表：截断、同句两现、字幕带被占只有眼睛能判。
3. **Tier 2** `render.py --stage all --qa-quick` 一次全量门禁。**过了别再改内容**，改一句就回 Tier 0。
4. **Tier 3** `--stage qa` + `seal.py` + reviewloop 闭环；review 闸=结论已回收；五闸齐放行。
5. **发布物料**：`--stage all` 末默认生成 B 站封面/简介（`out/publish/`）；缺则 next 报 `publish`。

## 目录（**卡住/要改这一块时**才读；一行一篇）

> 先 `llmroute.py --budget` 看账、只读一篇；能靠 next/报错/--help 解决的不翻文档。

| 何时读 | reference |
|---|---|
| 剧本写完还没出片 / 解释为什么门禁没抓到 | [precheck.md](references/precheck.md) |
| 有素材要剪 / 分诊拿不准 / 素材太少或下载失败 | [footage.md](references/footage.md) |
| 素材+图文混合 / 要不要调色 / 叠加占比 | [hybrid-overlay.md](references/hybrid-overlay.md) |
| 出提案 / 换方向 / 手改 design 重绑 / 候选怎么选 | [proposal.md](references/proposal.md) |
| 定外观（配色/字体/母题/转场/字幕/版式轮换） | [appearance.md](references/appearance.md) |
| 场景类型怎么选 / 改 scenes.py / 要不要 web 引擎 | [scene-grammar.md](references/scene-grammar.md) |
| 写自己的渲染器 / 构图 / 超采样 / Canvas | [scene-authoring.md](references/scene-authoring.md) |
| 八阶段细节 / 契约 JSON / 批量·预览·run-id | [pipeline.md](references/pipeline.md) |
| 声音设计 / 混音链 / 提示点 / 配乐 / 音效 | [audio.md](references/audio.md) |
| 两部片声音太像 / 片内声音打架 / 音频改动验收 | [audio-variation.md](references/audio-variation.md) |
| 设计音效（配方表/听感诊断/物理模型） | [sfx-design.md](references/sfx-design.md) |
| 上浏览器引擎（Canvas2D/WebGL、逐帧截图） | [web-engine.md](references/web-engine.md) |
| 帧级质检报错看不懂 / 怀疑闪烁或同步 | [frame-qa.md](references/frame-qa.md) |
| 查某道门禁的判据/阈值/关闭方式 | [delivery-gates.md](references/delivery-gates.md) |
| 方法论门禁 / 交付清单 / 锐度比算法 | [quality-gates.md](references/quality-gates.md) |
| 判"好不好看"没依据 / 返工原因说不清 | [aesthetic-rules.md](references/aesthetic-rules.md) |
| 某段多长/字幕放哪/配什么音效 | [shot-cards.md](references/shot-cards.md) |
| 交给人在剪映里改 / 用了外部素材 | [export-handoff.md](references/export-handoff.md) |
| 音乐卡点 / 动作语言不统一 | [beat-sync.md](references/beat-sync.md) |
| 终检/回执/受控修改 | [final-review.md](references/final-review.md) · [review-loop.md](references/review-loop.md) · [change-experiment.md](references/change-experiment.md) |
| 词级折行 / cue 打词 / words=false 的旁白锚点 | [word-timeline.md](references/word-timeline.md) · [narration-anchors.md](references/narration-anchors.md) |
| 改了字段不知道要重跑什么 | [change-impact.md](references/change-impact.md) |
| 怪问题（抖动/音轨断/字幕丢/越跑越慢） | [pitfalls.md](references/pitfalls.md) |
| 确认这台机器能不能跑 / 换机 / 排期估算 | [machine-facts.md](references/machine-facts.md) |
| 查某个脚本的完整参数与坑位 | [script-index.md](references/script-index.md) |
| 竖屏（9:16）/ 亚像素推镜为何不采用 | [portrait-and-motion.md](references/portrait-and-motion.md) |
| 参考片拆解/复刻 | [reference-remake.md](references/reference-remake.md) |
| 源级扫描/字体体检 | [sourcelint.md](references/sourcelint.md) |
| 剧本前置评审 | [script-judge.md](references/script-judge.md) |

**脚本入口**：`make.py`（一条命令）/ `render.py`（17 stage）/ `propose.py` / `intake.py` / `footage.py` / `hybrid.py`（形态 1）/ `compose.py`（形态 3）/ `series.py`。完整表见 [script-index.md](references/script-index.md)。

## 高频分支（细节都在对应 reference）

**素材线**：写 `footage.json`（每句旁白 + 来源 path/url + 用第几秒）→ `footage.py --footage footage.json --work work --out out/footage.mp4 --stage all`。
素材预算按片长反算：推荐 3 个来源/分钟、硬下限 2 个/分钟；低于硬下限 `--stage edl` 直接停（`--allow-sparse-sources` 显式放行，F8 仍记 fail）。

**形态 1（按段拼）**：`hybrid.py --footage footage.json --script film.json --work work --out out/film.mp4 --stage all`。
**别再手拼 ffmpeg**：素材段常 full-range、图文段 limited，copy 会偏色；时基不一致时 `avg_frame_rate` 会走形。

**自己改画面**：剧本同目录放 `scenes.py`（`draw_frame(scene, t_local, dur, t_global, script, frame)`，6 参数少一崩）→ 自动发现；不写用 `assets/scenes.py`。先抄内置绘制器，已处理纯函数、排版缓存、预烘焙底版。

**分阶段**：`--stage style|tts|layout|beats|score|cues|sfx|audio|frames|mux|qa|stills|review|editlist|jianying|accept|explain|all`（合法值，多值按出片依赖序执行）；
`all` 顺序 `style→tts→layout→score→beats→cues→sfx→audio→frames→mux→qa`（**score 在 cues 前**，cues 解拍用这一版 music.wav）。
长片：`--stage frames --jobs 4`（缺省自动 `min(4, cpu//2)`）+ `--resume` 断点续跑；改设计后 `--resume` 只重渲受影响段，强制全量用 `--reset-segments`。
成本预演：`python <SKILL_DIR>/tools/estimate.py --script film.json --jobs 4`。
交付签核：`cat out/QC-REPORT.md` → `--stage accept --gate review`/`release`，**`--by` 必填**（用户写 `user`，代理署名；自动验收见 [review-loop.md](references/review-loop.md) §3.1.3）。

**门禁三档语义**：`pass` 真查了且过；`fail` 查了没过（非 0 退出）；`skipped` 本次没执行（默认不计失败、退出码 0；`--strict-gates` 下算失败）。**skipped ≠ 通过**，报告必须逐条说明。
PIL 音画同步默认可能没查：给 cue 写 `visual_at`，或 `QA_REQUIRE_SYNC=1` 升级为 error。
阈值清单、G0/G10–G17 判据与交付话术见 [delivery-gates.md](references/delivery-gates.md) / [quality-gates.md](references/quality-gates.md) / [frame-qa.md](references/frame-qa.md)。

**画幅/批量/预览**：`film.json` 写 `"video": {"width":1280,"height":720,"fps":24}`（默认 1920x1080@30）；竖屏 1080x1920 加 `--layout portrait`（experimental）；`--batch films.json`（≤100 条，开跑前全量预检、预检不过一条都不跑；开跑后单条失败不阻断其余）；`--preview 15`；`--run-id hero-v3`（`work/runs/<id>/`）。**上采样直接报错**。

**成本与路由**：阶段只声明 `fast|balanced|quality`，模型名只放在 `assets/llm-routing.example.json`；本收编版没有插件配置注入，执行侧可用 `--routing` 或 `LLM_ROUTING_JSON` 指向本地路由表。
`llmroute.py --print-routing` 看实际路由；稳定前缀 `assets/llm-prefix.md`（约 1.0k token）+ 每阶段紧凑契约（70–120 token），**不要把上一阶段原文拼进下一阶段**。

> 省 token 三条命令：`llmroute.py --budget`（常驻/前缀/契约各多少）、`--contracts`（挑一个阶段的契约）、
> `--contract <stage>`（只回那一小段，替代整篇 reference）。常驻预算只作参考（本收编版没有 CI 的 4200 token 门禁）。
每个模型阶段记一行 `llmroute.py --record ...`，否则 G16 是 skipped（≠ 通过）；纯代码路径用 `--declare-rule-only`。

**换机/环境**：必需 ffmpeg（libx264/aac/loudnorm）+ numpy/Pillow/edge-tts；可选 cv2、scipy、playwright+Chromium、faster-whisper（G12）、libvmaf（G11）。
依赖：`pip install -r <SKILL_DIR>/requirements.txt`；ffmpeg 路径可 `FILMKIT_FFMPEG` 覆盖。
换机先跑：`cd <SKILL_DIR>/scripts && python selfcheck.py`（**自检 150 条**，不联网；本收编版以它为唯一可用性判据）。