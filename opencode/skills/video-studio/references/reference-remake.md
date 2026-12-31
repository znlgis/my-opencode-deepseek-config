# 参考片逆向：REFERENCE.md 分层拆片包（P0-1）

> 适用场景：用户拿来一条**参考片**（本地视频文件），希望"照着它的节奏/镜头/风格做一条"。
> 入口：`scripts/refbreak.py`；产出默认在 `work/ref/`；问诊入口：`intake.py --ref`（或题材里直接写视频路径）。
> 先读 L0 卡片（几百 token），再按需读 L1 概览 / L2 时间线 / L3 逐镜——别一上来把整包塞进上下文。

## 1. 为什么要有它（以及它不做什么）

- 只凭记忆描述风格：记不准，也说不清量化差异；直接截图当模板：抄了画面，学不到节奏，还容易侵权。
- refbreak 把参考片拆成两层，**分开标注**：
  - **实测取证（确定性）**：ffprobe 元数据、ffmpeg scene 切点、每镜时长、抽样帧动幅/亮度/饱和、
    平坦块占比、边缘密度、颜色丰富度、噪声估计、重复帧规律（画面更新率）、镜内相位相关
    （整镜刚性运动/静图推拉线索）、音频流是否存在。同一输入重复运行，产物逐字节一致。
  - **启发式推断（标 `~`）**：每镜与整片的"制作方式"猜测（代码渲染 / 录屏 / 实拍 / 静图推拉 /
    静态停留 / AI 生成 / 混合）、复刻路线建议、`user_assets` 清单。全部带 `heuristic/inferred`
    字段与置信度，**不是鉴定结论**。
- **不做/不承诺**：不用 VLM、不联网、不默认 OCR；"时长/布局相似"不等于"复刻成功"；不评估复刻质量；
  不自动生成复刻成片，只给路线与起步命令。

> 方法论与分层格式参考了 rea-video（Apache-2.0）公开文档的"卡片→概览→时间线→每镜 + 观测/推断分开标 `~` +
> user_assets"思路；本仓库为净室重写，未复制其规则库/代码/文案。与 `tools/refscan.py` 的关系：
> refscan 是轻量三列表模板（"手法 | 参考片实现 | 取舍"），refbreak 是完整分层包 + 推断 + 路线；
> `scripts/refindex.py` 是 **references 文档索引自检**，与参考片无关，不要混用名字。

## 2. 一句话工作流

    python <SKILL_DIR>/scripts/refbreak.py --video ref.mp4 --work work
    # -> work/ref/REFERENCE.md / timeline.json / shots.json / shots/shot-XX.md / frames/ / sheet.png

    python <SKILL_DIR>/scripts/refbreak.py --video ref.mp4 --probe          # 只看元数据，不产出
    python <SKILL_DIR>/scripts/refbreak.py --video ref.mp4 --work work --json  # 机读摘要
    python <SKILL_DIR>/scripts/refbreak.py --video ref.mp4 --ocr            # 有 tesseract 时附带 OCR

之后：读 `work/ref/REFERENCE.md` 的 L0 卡片 → 看 L1 路线 → 人工看 `frames/` 抽样帧复核 `~` 推断 →
按路线走 `render.py`（代码渲染 / 卡片）或 `footage.py`（实拍 / 静图 / 录屏素材）→ 需要混合时改走
`compose.py` / `hybrid.py`。参考片的时间线（`timeline.json` 的 `shots[].start/end/dur`）可以直接当
剪辑表/镜头节奏的输入。

### 2.1 intake 的参考片分支（不新增第 9 题）

8 题问诊固定不变；参考片走单独字段，不参与外观 brief 与必答校验：

    python <SKILL_DIR>/scripts/intake.py --work work --questions --json --ref ref.mp4
    python <SKILL_DIR>/scripts/intake.py --work work --ref ref.mp4 --show
    python <SKILL_DIR>/scripts/intake.py --work work --finalize     # 已答完 8 题时，先打印 refbreak 引导
    python <SKILL_DIR>/scripts/intake.py --work work --set reference:ref.mp4   # 也可写答案字段

- 输入来源（按优先级）：`--ref` > `intake.json.reference` > 题材/补充里带视频扩展名的路径
  （`.mp4/.mov/.mkv/.webm/.avi/.m4v/.flv/.ts`）。
- 落盘：`intake.json` 多出 `reference` 与 `refRoute`（`{ref, exists, command, dir, next}`）；
  `--questions --json` 顶部多出 `reference: {ref, exists, next, dir, note}`（仅检测到参考片时）。
- `--check` 仍然**只读**（连 `--ref` 也不写盘）；`--finalize` 输出里先给 refbreak 命令，再给产线下一步；
  `--json` 仍为纯 JSON。
- 参考片是"先拆片再选路线"的入口：**它不替用户决定产线**；拆片后按 L1 的 `~` 路线走。

## 3. 产物与分层读取（控 token）

| 文件 | 内容 | 什么时候读 |
| --- | --- | --- |
| `REFERENCE.md` L0 卡片 | 来源/时长/分辨率/镜头数、`~`主推断+置信度+首要依据、`~`首条路线、`~`需要用户提供的素材、证据缺口、继续读指引（约 150–350 token） | 进上下文第一段 |
| `REFERENCE.md` L1 概览 | 1.1 实测表 / 1.2 制作方式推断（分布+理由+备选）/ 1.3 复刻路线+起步命令 / 1.4 user_assets 清单 / 1.5 观测与推断口径 / 1.6 证据缺口 / 1.7 局限 | 定路线时 |
| `REFERENCE.md` L2 时间线 | 每镜一行：起止/时长/动幅/亮度/饱和/平坦·边缘·噪声/`~推断制作方式(置信度)` | 排节奏/切镜头 |
| `REFERENCE.md` L3 索引 + `shots/shot-XX.md` | 每镜明细：全部实测指标、抽样帧链接、`~`推断理由与备选、人工核对提示 | 只读被怀疑/要复刻的镜 |
| `timeline.json` | 轻量机读时间线：`source/cuts/shots[].start,end,dur,motion,luma,sat,kind_inferred,confidence_level`、`inference`、`routes`、`user_assets`、`evidence_gaps` | 喂剪辑表/脚本 |
| `shots.json` | 完整取证：每镜特征、全局运动、抽样帧文件名、每镜推断（`scores/reasons/alternatives`）、设置、OCR、证据缺口 | 复核/自测/再分析 |
| `frames/sXX_k.png` | 每镜抽样帧（默认 3 张，按 (k+0.5)/samples 时刻取最近分析帧） | 人工看帧复核 |
| `sheet.png` | 每镜首张抽样帧联系表（最多 40 镜） | 快速浏览 |

`~` 约定：凡推断/建议（制作方式、路线、user_assets、L2 的 `~类型`/`~备注`）都带 `~`；
实测数字不带 `~`。缺失指标（抽帧/帧分析降级）写 `-` 并在 `shots.json` 标 `degraded=true`，**不冒充 0**。

## 4. 确定性取证口径（实测项）

| 项 | 口径/公式 | 备注 |
| --- | --- | --- |
| 元数据 | ffprobe `-show_format -show_streams`：时长/帧率/宽高/编码/像素格式/码率/旋转/音频流/标签 | 手机竖拍按 rotation 交换显示宽高 |
| 切点 | ffmpeg `select='gt(scene,THR)',showinfo` 的 `pts_time`；去重间隔 0.2s；默认 THR=0.35（`--scene-threshold` 0.05–0.95） | 0.08s 内碎镜/越界切点并入或忽略；叠化/闪白可能漏检 |
| 镜头 | `[0]+cuts+[duration]`；短于 0.08s 的碎镜并入前一镜；默认最多 40 镜（`--max-shots`），截断时在缺口里明说 | `timeline.json` 的 `shots` 始终连续覆盖 [0, duration]（截断时只覆盖前 N 镜） |
| 帧分析 | 一次 ffmpeg 解码流：`fps=analyze_fps,scale=192:108,format=rgb24`（默认 6 fps，`--analysis-fps` 1–15） | 比"每镜每帧各起一次 ffmpeg"快得多 |
| 动幅 | 分析帧缩略灰度的相邻帧平均绝对差 ×100/255（0–100）；只统计"前一帧也在本镜内"的帧，避免切镜跳变算成运动；单帧不可测记 `null` | 与 refscan 同为 0–100 量级 |
| 亮度/饱和 | 亮度=灰度均值/255×100；饱和=mean((max-min)/max)×100（0–100） | 抽样帧聚合 |
| 平坦块占比 | 8×8 灰度块极差 < 6 的块占比（0–1） | 纯色/卡片/UI 高，自然画面低 |
| 边缘密度 | Sobel 近似梯度幅值 > 24 的像素占比（0–1） | 文字/图形锐边高 |
| 颜色丰富度 | RGB 各取高 4bit 量化后的不同颜色数（`color_count`，上限 4096）；`color_ratio=count/4096` | 生成画面配色克制，实拍丰富 |
| 噪声估计 | Immerkær 3×3 拉普拉斯核：`sqrt(pi/2)*mean(|lap|)/6`（0–255 尺度） | 实拍传感器噪声高；矢量/生成画面低 |
| 镜内相位相关 | 每镜抽样帧降到 96×54 灰度，加 Hann 窗后 FFT 互功率谱（归一化）取峰：coherence、位移 (dx,dy)、对齐残差、原始帧差 | 整镜平移/推拉时 coherence 高、残差远小于原始帧差；`mean_dx/dy` 换算回 192×108 分析帧像素，正=后帧向右/向下 |
| 整镜刚性/静图推拉 | `rigid = coherence>=0.25 且 raw_diff>=0.8 且 residual < max(1.6, 0.55*raw_diff)`；`still_push_suspected = rigid 且 0.5<=motion<=25` | 静图推拉与平稳运镜在像素层同为刚性运动，**需看帧区分** |
| 重复帧规律 | 1 个（≤10s）或 3 个（0.12/0.5/0.88 位置）窗口，原生帧率解 64×36 灰度帧；相邻帧差 > 自适应阈值（`max(1.2, min(4.0, 中位差*0.5+0.8))`）算"更新"；`update_fps=更新数/分析秒数`；`repeated_frames = update_fps < fps*0.85 且中位连续重复>=1.5` | 低帧率动画上采样/静态录屏会重复帧；实拍每帧都变 |
| 音频 | 只取 ffprobe 的流信息（有无/编码/声道/采样率），不做 STFT/节拍/人声分类 | 不伪造"配乐/BGM"结论 |

抽样帧：每镜按 `(k+0.5)/samples`（默认 3 张）取时刻，存 `frames/sXX_k.png`；帧分析失败时指标记 `null`、
`degraded=true`、`inference.label=unknown`；切点与帧分析都失败时返回 `no_evidence`（退出码 2），不产出空成功报告。

## 5. 启发式推断口径（`~`，可调、非鉴定）

阈值在 `refbreak.classify_shot / classify_global`，**经验值**，只用于给"先验证的方向"。
每镜按特征加权打分（`scores` 写进 `shots.json` 与 L3），理由列进 `reasons`，接近的次高分进 `alternatives`：

| 制作方式 | 主要加分证据（摘要） |
| --- | --- |
| `code_render` 代码逐帧 | 平坦块占比 ≥0.45/0.60；颜色量化占比 ≤0.08；边缘密度 0.02–0.30；噪声 ≤2.5；重复帧规律；整镜近乎静止且纯色块为主 |
| `screen_capture` 录屏/界面 | 平坦块占比高；边缘密度 ≥0.03/0.06（文字/界面）；颜色少；重复帧规律；低/中等动幅 |
| `live_action` 实拍 | 噪声 ≥4（≥7 更强）；颜色量化占比 ≥0.15/0.30；边缘 0.07–0.40；动幅 ≥4 且非整镜刚性（局部独立运动）；平坦块 ≤0.30；无重复帧规律 |
| `still_motion` 静图推拉/运镜 | 相位相关刚性/静图推拉疑似；`rigid` 但未达 still_push 阈值；中低动幅 |
| `static_hold` 静态停留 | 动幅 ≤1.0（停留 ≥1s 再加分） |
| `ai_video` AI 生成 | **只作弱提示，置信度上限 low**：颗粒+平滑渐变+连续非刚性运动；边缘稀疏；元数据标签含 AIGC/Sora/Runway 等弱线索；若与次高分差距 < 2.5 不把它当结论 |

置信度：`low/medium/high` + 数值；单镜 `high` 需要 top≥5.0 且领先次高 ≥2.0；整片置信度不超过镜头证据本身
（高占比但镜头都是 medium/low 时，整片最多 medium；high 需 top 占比 ≥0.8、镜头均分 ≥0.68 且至少 2 镜）。
整片按时长加权投票；两类各 ≥30% 且最高 <60% 判 `mixed`（`parts` 列出），路线给 R7 混合并带出分项路线。

**重要**：这些阈值没有在你的片单上标定过，必须人工看 `frames/` 复核；若与推断不符，以人看到的为准，
在 REFERENCE.md L1 记录修正。AI 生成尤其不能只凭特征定性。

## 6. 复刻路线（`~`，R 编号为本项目自定）

| 路线 | 管线 | 适用 |
| --- | --- | --- |
| R1 零素材线：代码逐帧复刻 | `propose.py` + `render.py` | `code_render` |
| R2 信息卡/静态停留 | `render.py` 或 `footage.py`（静图） | `static_hold` |
| R3 静图推拉/平移（Ken Burns） | `footage.py`（图片源 + 推拉）或 `render.py` | `still_motion` |
| R4 录屏/界面演示 | `webengine.py`（自绘页面）或 `footage.py`（录屏素材） | `screen_capture` |
| R5 实拍素材剪辑 | `footage.py` | `live_action` |
| R6 AI 生成素材 + 代码合成 | 外部 AI 生成（用户自选、登记来源/许可）+ `footage.py`/`compose.py` | `ai_video`（默认不调用 AI 服务） |
| R7 混合路线：按镜头分工 | `render.py` + `footage.py`，或 `compose.py`/`hybrid.py` | `mixed` 或占比 ≥15% 的次要类型 |
| R0 人工确认路线 | 先看 `frames/`、`sheet.png` 再选 | `unknown` / 证据不足 |

每条路线在 `REFERENCE.md` L1 给出可照抄的起步命令（占位符按项目改）；路线均带 `inferred=True`。

## 7. user_assets 清单（`~`）

按推断出的制作方式生成，明确**是否阻塞复刻**：

- `live_action` -> 实拍/授权片源（阻塞=true；公有领域/授权素材库/用户自有，逐条写 `license_note`）
- `still_motion`/`static_hold` -> 原始静图/图片素材（授权；still_motion 阻塞）
- `screen_capture` -> 需录屏的软件/网页与录制权限（阻塞；注意账号/水印/隐私脱敏）
- `ai_video` -> AI 生成素材及工具/来源记录（非阻塞；成片保留 AI 生成声明）
- `code_render` -> 品牌 logo/字体/配色规范（如有；没有就用自绘中性设计，不拷原片素材）
- 有音轨 -> 配乐/音效授权或改用程序化配乐（`musicgen`/`sfxkit`）
- 兜底 -> 可选配色/字体参考与音乐偏好

**原则**：不能让模型伪造"真实素材"；复刻时真实素材必须由用户提供或来自可授权来源，并登记出处。

## 8. 可选 OCR 与 VLM 边界

- `--ocr`：只有 PATH 里有 `tesseract` 才执行（对每镜首张抽样帧，最多 24 张；`chi_sim+eng`，失败回退 `eng`）；
  缺 tesseract 时 `evidence.ocr = {requested:true, available:false, skipped:true, reason:"未找到 tesseract..."}`，
  报告 L1 明写"请求了但未执行——不伪造文字内容"。OCR 文本标为"实测（可能误识别）"，不等同语义理解。
- VLM：本模块**不调用** VLM；也不提供"假装看过"的字段。若下游用外部 VLM 补充"看懂了什么"，
  必须把结论标为推断（`~`）并注明模型/版本/输入帧，不能写进确定性取证区。

## 9. 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--video PATH` | 参考片路径（必填；本地文件，不联网） |
| `--work DIR` | 工作目录；`--out` 未给时产物写 `<work>/ref`（默认 `work`） |
| `--out DIR` | 显式输出目录（默认 `<work>/ref`） |
| `--probe` | 只看元数据（需要 ffprobe），不产出任何文件 |
| `--json` | stdout 只输出机读 JSON（警告走 stderr）；错误也输出 `{ok:false,error,message}` |
| `--scene-threshold F` | scene 切点阈值 0.05–0.95，默认 0.35（越小越敏感） |
| `--analysis-fps F` | 帧分析采样帧率（1–15，默认 6） |
| `--samples N` | 每镜抽样帧数 1–5（默认 3） |
| `--max-shots N` | 最多拆多少镜（默认 40）；超出时截断并在缺口里说明 |
| `--ocr` | 可选 OCR（仅 tesseract 存在时执行，缺了记 skipped） |
| `--scene-timeout N` | scene 检测/帧分析超时秒数（默认 900） |

退出码：`0` 成功（含部分抽帧降级，会在 `evidence_gaps` 说明）；`2` 输入缺失/ffmpeg 或 ffprobe 缺失/
ffprobe 解析失败/时长过短/无任何证据（中文指引，不抛 traceback）。`--json` 时 stdout 只有 JSON。

## 10. 集成与接线（给维护者）

- **不需要改 render.py 就能用**：refbreak 是只读分析器，不参与渲染链路。
- 可选接线点：
  1. `make.py auto` / `intake.py --finalize`：已内置参考片分支（只打印 refbreak 引导，不改路由）。
  2. `precheck.py`/交付报告：把 `work/ref/REFERENCE.md` 的 L0 作为参考片证据挂到报告附录（可选）。
  3. 素材线：`footageedit`/剪辑表可消费 `work/ref/timeline.json` 的 `shots[].start/end/dur` 作为节奏参考
     （目前未自动接入；需要时手动填 `lines[].shot.at` 或对照 L2）。
- **收编版说明**：`scripts/refbreak.py` 与 `references/reference-remake.md` 已随本收编版分发并在
  SKILL.md 点名；上游仓库级的 `tools/refbreak_selftest.py` 与 `ci_check` 登记项不随本收编版分发。
- 测试：以 `selfcheck` 为准（其中一条用例守着 refbreak 的请求指纹/契约函数）。

## 11. 已知限制

- 启发式阈值未经真实片单标定；`code_render` 与 `screen_capture` 在"静态信息卡"场景最容易互相混淆
  （无光标/滚动时更像代码渲染），必须人工看帧。
- 静图推拉 vs 平稳运镜无法仅靠像素区分；相位相关只提示"整镜刚性运动"。
- scene 切点对叠化/闪白/快速运动可能漏检/误检；`--max-shots` 截断时后半段不参与统计（已在缺口说明）。
- 音频只做流信息，无节拍/人声/配乐分析；OCR 依赖外部 tesseract，缺了记 skipped。
- 不产出复刻成片、不保证复刻相似度；不做版权判断（材料授权由用户与 `asset_license`/`references/footage.md` F5 负责）。
