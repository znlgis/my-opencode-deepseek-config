# 脚本资产索引（SKILL.md「脚本入口」那段的完整版）

> 长表从 `SKILL.md` 挪到这里：正文只保留"哪个脚本干什么"，参数细节与契约在这里，
> 而**各自的 `--help` 永远比文档新**——两者不一致时以 `--help` 为准，并顺手改这一篇。

约定：所有脚本都在技能目录里按路径直接调用，**不要拷进工程目录**（零拷贝，见 SKILL.md「一条命令」）。
`<SKILL_DIR>` = 本次 `skill` 工具回报的 resourceBase（OpenCode 为 `~/.config/opencode/skills/video-studio`）；本收编版把上游包根的 `tools/` 与 `schemas/` 挪进了技能目录，所以 `<SKILL_DIR>/tools/` 与 `<SKILL_DIR>/schemas/` 都有效。

> **所有脚本都在技能目录里，直接按路径调用即可**（如 `python <SKILL_DIR>/scripts/propose.py`）。
> 不需要拷到工程目录——主路径是零拷贝（§1）。

| 文件 | 作用 |
|---|---|
| `scripts/intake.py` | **出片前问诊**：固定 8 题（题材/制作方式/时长/气质/画幅/声线/配乐/补充）→ `work/intake.json` + `work/intake.brief.txt`。任何题材的气质推荐项都是「明亮活泼」；第 2 题「制作方式」按题材给推荐（`--recommend` / 问诊单的 `recommended`+`recommend_reason`：真实影像→footage、数据/原理→draw、两边都占→hybrid），`auto` 档落地成具体产线并写进 `intake.json` 的 `mode`（chosen/resolved/route）；`--finalize` 按产线打印下一步命令（素材线给 `footage.py`，不走 `propose.py`）。首次 `propose.py` 会因它没答完而拒绝 |
| `scripts/propose.py` | **提案器**：`--brief` 出 N 个候选（各带静帧联系表 + 设计距离）/ `--revise` 重出 / `--diff` 对比 / `--confirm` 冻结 `work/design.json` / `--show` 查看；片间去重台账（`--no-ledger` / `--show-ledger` / `VIDEO_STUDIO_LEDGER`） |
| `scripts/matchstyle.py` | **hybrid 风格对齐**：抽素材帧（有 EDL 就只抽真会用到的镜头）→ 中位色相/饱和度/明度 + 明暗族 → 交给 `designkit._solve_palette` 解出同族调色板 → `--apply` 写 `design.json` 的 `visual.palette` 与 `footage.json` 的 `treatment.letterbox_color`；`--align-bars` 连画幅一起对齐。写盘前过 `theme_lint`，失败零写入退 2。**素材本身不上色**，只让图文段向素材看齐 |
| `scripts/designkit.py` | **设计 DSL**：`sample_designs`（确定性采样、两两 ≥2 维不同、配色色相分叉）/ `validate_design`（fail-closed）/ `design_to_plan` / `design_distance` / `subtitle_of`；CLI：`--sample` / `--lint` / `--list-palettes` |
| `scripts/previewkit.py` | **离线预览**：合成时间轴 + `grammar.plan_scenes` + 场景绘制 + 联系表，不联网、不合成旁白 |
| `scripts/grammar.py` | **场景语法**：按内容从 10 类构图里选 `type`，落 `work/storyboard.json`；`--help` 可查用法 |
| `scripts/voicekit.py` | **旁白声线/语气计划**：裸 edge voice id + 实测响度补偿表 + 6 档 tone；`--list` 查音色表与语气档 |
| `scripts/filmkit.py` | 生产内核：字体/字形自查/缓存排版/字幕安全区（读 `design.visual.subtitle`）/缓动/确定性随机/音频总线/**CueBus 提示点**/**立体声混音 mix_film**/TTS/时间轴/**hold 停留窗口**/FrameSink/合成/质检 |
| `scripts/render.py` | 编排器：**17 个 stage**（`style`/`tts`/`layout`/`beats`/`cues`/`score`/`sfx`/`audio`/`frames`/`mux`/`qa`/`stills`/`review`/`editlist`/`jianying`/`accept`/`explain`/`all`）、两种引擎（`--engine pil|web`）、分块并行（`--jobs`）、断点续跑（`--resume`）、母版预览（`stills`）、`--batch` 批量、`--preview N` 前 N 秒试片、`--run-id` 运行标签、`--vmaf full|sample|off`、`--no-preflight`、`--platform`（G17 显式目标平台）。**`--scenes` 缺省 = 剧本同目录 `scenes.py` → 技能内置 `assets/scenes.py`** |
| `scripts/gates.py` | **门禁账本**：pass / fail / skipped 三档、`out/QC-REPORT.md` 渲染、人工签核（绑内容指纹）、原子写 |
| `tools/asset_license.py` | **外部音频素材授权**：来源/授权/能否商用/是否署名；缺项即不可交付，可生成片尾 CREDITS 与台账 |
| `tools/refscan.py` | **参考片逆向**：scene 切点 + 逐镜时长/动幅/亮度/饱和 + `sheet.png` + `REVERSE.md` 三列表（手法 / 参考片实现 / 要不要抄） |
| `tools/audio_offset.py` | **音轨偏移实测**：交付 mp4 vs 混音母带做短时 RMS 包络互相关 + 抛物线插值，输出 `mux.audio_offset_ms` 建议值（测不出退 2，不瞎填） |
| `scripts/stagewatch.py` | **阶段新鲜度**：每 stage 记录输入/输出指纹到 `work/manifest.json`；上游一改，下游报过时并给出最小重跑命令 |
| `scripts/filmcheck.py` | **film.json 契约校验**：未知键提示「是不是想写 X」（以前静默忽略）、枚举与范围、跨字段（cue 引用的 id 必须存在）。`style` 键现在是 **inert 警告**（已废弃、不参与渲染），不会再误报「找不到 stylekit.py」 |
| `scripts/layoutkit.py` | **画布/安全区单一真源**：横竖屏两套 profile（尺寸、正文区、字幕带、字号档）都在这里，scenes / filmkit / designkit 共用同一份定义（自检 #73 守住"只能有一个真源"） |
| `scripts/critic.py` | **审美质检**：离线启发式 0-100 分（安全边距 / 明暗对比 / 色相分散 / 文字密度 / 重心平衡）+ `--vlm-cmd` 挂钩（prompt 走 stdin、stdout 收 JSON，本脚本不联网）。评 `proposals/rev*/<ID>/_sheet.png`；**不写 `proposal.json`**、不进 `--stage qa` 账本 |
| `scripts/make.py` | **低 token 编排器（推荐主路径）**：`next`（只读：现在到哪一步 + 只该跑的那条命令）/ `new`（生成 film.json 骨架）/ `auto`（问诊→提案→停→确认→出片→质检，一条命令）/ `verify` / `fix` / `report`；只转发给 intake/propose/render，子进程日志落 `work/logs/`，失败才贴尾巴。问诊定稿为 footage/hybrid 后 `next` 给 `step=footage` 或 `hybrid` 的侧线命令（不要求 film.json）：footage→`footage.py`，hybrid 形态 3→`footage.py → compose.py`，仅形态 1（`hybridForm=1`）→`hybrid.py`；`auto --candidate` 与已确认候选不同会停 2 并要求显式重确认 |
| `scripts/series.py` | **视频合集（系列）层**：合集根 `series.json` + 已确认冻结的系列风格锚点 `series/style.json`；`new`（建合集与分集 film.json 骨架）/ `add` / `remove` / `reorder`（维护集序，文件不删）/ `propose`（多集并排的锚点候选与联系表）/ `confirm`（冻结锚点 + anchorHash）/ `plan`（派生每集 design、有效剧本、绑锚点 proposal，校验 override 白名单）/ `render`（全量预检 + 逐集隔离出片 + 增量复用）/ `verify`（S1–S5 系列门禁 + `series/gates.json` / `QC-REPORT.md`，`--review`/`--full-qa` 生成系列评审包）/ `next` / `status` / `report` / `publish`（系列封面/简介/分集索引/播放顺序，本地不上传）。只支持零素材自绘线；详见 [series.md](series.md) |
| `scripts/precheck.py` | **Tier 0 静态预检（0 帧、秒级）**：复用 `filmcheck` 的契约判定（不写第二套规则）+ 三条设计/脚本风险（深色主题 + `wipe` 转场、`dip` 过短、同 `type` 连坐 >3 段）。没有 `design.json` 时记 `design_absent` 明说三项没查；退出码 0/1/2，带 `--json`。另做平台交付规格静态校验（`--platform` / `film.json.platform` / `work/intake.json`，尺寸取 film.video、时长只取 timeline），`--json` 带 `platform` 块。剧本写完先跑它，比出片后靠 G13/G9 发现便宜两个数量级 |
| `scripts/platformcheck.py` | **平台交付规格接入（G17 同源）**：解析 `--platform` > `film.json.platform` > `work/intake.json` 推断（带 `platform_inferred` 警告），调用 `platforms.check_delivery` 判尺寸/比例/时长；无确认项记 skipped、无平台记 n/a（不默认 generic）；保留 observed/inferred 来源与安全区经验值提醒。CLI 可 `--json` / `--out` 生成交付检查单（不联网、不上传，纯标准库） |
| `scripts/seal.py` | **交付材料冻结**：把 `film.mp4 / QC-REPORT.md / work/review/ / film.json / FACTS.md / design.json / gates.json` 拷进 `--dest` 并写带 sha256 的 `MANIFEST.json`（含 contentHash/runId）；`--verify` 逐字节复验，0=一致 1=有差异 2=包不完整。解决「评审期间 QC 报告被重写、结论作废」 |
| `scripts/selfcheck.py` | 回归自检：**150 条**针对真实缺陷的断言，不联网、约 10–25 秒出结论（可选模块缺失标 SKIP）。后半段的重点项：**59 逐 stage 可单独跑 / 60 brief 里的要求真的生效 / 61 字幕样式可定制（`visual.subtitle` 真的生效）/ 62 片内版式轮换（`layout_cycle`：换章即换骨架）/ 63 带约束的 brief 不会高概率采样失败 / 64 已移除 API 的 fail-closed（不许 NameError / 假绿 / 静默回落）/ 65 `design.audio` 的音量/音效参数真的落进 script / 66 片间去重台账（确认记账 / 提案避开 / 可关可查）/ 67 时长要求真的被接住（brief 里的「2 分钟 / 90 秒」→ duration_target：决定候选段落数 + 渲染对账，成片长度仍由实测旁白决定）/ 68 缩放取景的帧间稳定性（改回 NEAREST 直采立刻 fail）/ 69 ASR 掉分可定位（低召回必须给出 lost_top 与最差段落）/ 70 出片前问诊（固定 8 题，没答完首次提案必拦）/ 71 默认设计不画装饰细线（母题层/底纹/HUD 全关，按绘制调用断言）/ 72 前景不随镜头位移（1px 台阶回归）/ 91 hybrid 默认形态 / 92 素材预算与 F8 / 93 配色锚点与气质互斥（采样前点名）/ 94 场景代码进内容指纹 / 95 G7 字幕三态 / 96 G8 黑帧结构化 / 97 intake --check 只读** |
| `scripts/footage.py` | **素材线一条龙**（12 个 stage：`probe/fetch/transcribe/locate/tts/edl/cut/mix/assemble/qa` + `accept/explain`）；契约是 `footage.json`（`schemas/footage.schema.json`），画面治理走 `treatment`，门禁是 F1–F9；素材预算与 F8 见 footage.md §2.1 |
| `scripts/footagekit.py` | 素材线核心 I：`load_footage`（结构硬错误）/ `probe_file` / `fetch_all`（yt-dlp + 直链）/ `transcribe` / `locate` / `build_treatment_filter`（crop→scale→pad→color→fps，切镜与抽帧共用一份，避免"预览和成片不一样"） |
| `scripts/footageedit.py` | 素材线核心 II：`build_edl` / `check_edl`（越界与总长）/ `cut_shots`（按镜切 + 抽原声）/ `mix_tracks`（旁白 + 环境层 + 配乐，采样级叠加）/ `write_ass` + `assemble`（ASS 字幕按 PlayResY=1080 排版） |
| `scripts/footageqa.py` | 素材线门禁 F1–F9：EDL 合法性 / 烧录字幕残留 / 水印残留 / 音画等长 / 溯源与署名 / 旁白主导 / 联系表与签核指纹 / 字幕排版（几何判定，不看"像不像字"） |
| `scripts/preflight.py` | **渲染前资源闸门**：剧本结构 + 全部上屏文本逐字过字形检测（按字段选字重）+ 已有 TTS 音频可解析 + 字体可加载 + web 入口页存在。`render.py` 在 `frames` 之前调用，记门禁 `G0`；也可单独跑 `python preflight.py --script film.json [--json] [--strict]` |
| `scripts/qavmaf.py` | **全片 VMAF/SSIM 门禁**：参考帧由场景函数**实时重渲**（不是成片抽帧），rawvideo 喂 ffmpeg 与成片逐帧比；一次调用同时算 VMAF 与 SSIM；门禁 `G11` |
| `scripts/qaasr.py` | **ASR 回读门禁**：成片音轨转文字与剧本对账（字符级多重集召回 + 每句偏移 + `coverage`/`confidence` 时间戳可信度）；引擎优先 faster-whisper，其次 ffmpeg whisper 滤镜，都不可用记 skipped；门禁 `G12` |
| `scripts/sfxkit.py` | **物理建模音效库**：模态合成/纹理/空间/动力学/母带 + 24 个配方 + `CUE_ALIASES` |
| `scripts/musicgen.py` | **参数化配乐编排器**：和弦进行/动机/鼓型/音色全可传参，现场生成 `music.wav`（**没有风格表**） |
| `scripts/scorekit.py` | **配乐合成原语**：和声/律动/吸气/自动电平/混音/响度测量/24-bit 落盘。它不提供曲风，只提供可复用的底层技术 |
| `scripts/webengine.py` | **浏览器逐帧渲染**：Edge/Chromium + CDP 截图、分块并行、崩溃重开、cue 导出、文字质检 |
| `scripts/qa_frames.py` | **帧级质检**：单帧闪烁/画面空窗/音画同步/亮度与响度曲线（JSON + PNG）；`frame_alignment` 硬契约（观测数必须等于帧数） |
| `scripts/shotcards.py` | **镜头配方卡**：10 张按意图命名的参数组（构图/时长/字幕位/动效/音效+误用）；查卡、按意图检索、只填空值套用 |
| `scripts/editlist.py` | **剪辑交接清单**：逐镜 in/out + 帧号 + 旁白 + 音效提示 -> `editlist.json` / `EDITLIST.md`（时间与成片逐帧一致）；`--format otio|cmx3600` 另导 `.otio` / `.edl` |
| `scripts/jianying.py` | **剪映草稿导出**：秒->微秒整数、字号->画布高百分比；只挂干净画面+文本轨，缺 `pyJianYingDraft` 降级为 `draft_plan.json` |
| `scripts/beatgrid.py` | **节拍网格**：三频段 STFT + onset + 自相关候选 + 等距最小二乘定 BPM/相位；产出 `beat_data.json`（拍/小节/命中/能量段落），纯 numpy |
| `scripts/reviewkit.py` | **验收帧 + 音轨偏移**：每段 enter/settle 帧号算死写进 `timeline.review`；`mux.audio_offset_ms` 解析与总线平移（纯函数，无第三方依赖） |
| `scripts/reviewpacket.py` | **独立终检评审包**：检查清单七组 22 条 + `packet.json` + `PACKET.md` 拼装（不抽帧不写盘，selfcheck 断言清单不许缩水） |
| `scripts/reviewbrief.py` | **评审任务单**：`REVIEWER-BRIEF.md` 唯一真源（评审范围「联系表 + 4 张关键帧」/ 必须回答的 5 问 / 输出格式 / 15 分钟时限）。实测让评审者逐张看 40 帧会 40 分钟不返回，收敛后 15 分钟给结论 |
| `assets/scenes.py` | **技能内置渲染器**（`--scenes` 的默认回退）：10 类构图绘制器 + `draw_frame` + **`cues()` 提示点钩子示范**，含缓存排版与预烘焙背景的正确写法。要改画面就把它拷成你自己的 `scenes.py` 再改，或直接参考它写 |
| `assets/film.json` | **测试夹具**（跑通全链 / 金帧 / 门禁回归用，**不是给用户抄的模板**；里面没有 `style` 字段，外观由 `work/design.json` 决定） |
| `assets/design_fixture.json` | **金帧基准设计**（像素回归绑它，不绑任何内置风格） |
| `assets/voice_loudness.json` | 音色响度补偿实测表（voicekit 与 designkit 共用，避免两处漂移） |
| `<SKILL_DIR>/schemas/design.schema.json` | **设计 DSL 契约**（draft-07 子集）：六块字段、`visual.subtitle` / `layout_cycle`、fail-closed 规则 |
| `<SKILL_DIR>/schemas/proposal.schema.json` | **提案契约**：候选 + 确认状态 + `designHash` / `scriptHash` |
| `<SKILL_DIR>/schemas/film.schema.json` | **film.json 的契约**（JSON Schema draft-07 子集）。校验器见 `scripts/filmcheck.py`；schema 的枚举由 selfcheck 第 54 条与 `filmcheck.SCENE_TYPES` 对账 |
| `schemas/series.schema.json` | **合集清单契约**（`series.json` 的字段/枚举/校验口径；执行校验仍以 `series.py` 的 `validate_series` 为准） |
| `schemas/series-style.schema.json` | **系列风格锚点契约**（`series/style.json`：冻结设计 + `anchorHash` + 确认记录） |
| `<SKILL_DIR>/tools/estimate.py` | **开渲前预演**：帧数 / 各阶段耗时 / 磁盘峰值 / 分块建议，`--json` 可机读。基准常量集中在文件顶部，换机请重测后回填 |
| `<SKILL_DIR>/tools/golden_frames.py` | **金帧像素回归**：渲固定帧号算 SHA-256 与基线 JSON 比对（`--write` 重录 / `--check` 校验）。同环境像素变了是 fail，换了机器（字体指纹不同）是 skipped——跨机不误报。**两组基线**：`--layout landscape\|portrait` 切整片时刻基线（`golden_frames.json` / `golden_frames_portrait.json`）；`--compose` 切构图层基线（`golden_frames_compose*.json`，按 scene_type 逐类渲一帧，覆盖夹具片没有的 `compare`/`process`/`chart`） |
| `<SKILL_DIR>/tools/silhouette_qa.py` | **剪影可区分门禁（S13）**：不同设计渲染出的画面骨架必须两两可区分，防止「换设计只是换色」。S = silhouette 离线检查编号，**不进 render.py 的 gate matrix**（账本里的 `G13` 是版式文字冲突） |
| `assets/web/` | **浏览器页面示例**：原生 Canvas2D 确定性时间轴、场景示范、文字质检脚本。**不是出片模板**：`--engine web` 需要你自己的页面（见 §3） |
| `requirements.txt` | **Python 依赖清单**：必需（numpy/Pillow/edge-tts）/ 强烈建议（cv2）/ 可选（scipy、playwright）三档，带注释说明「缺了会怎样」。`pip install -r requirements.txt` 即可 |

### 关键内置能力

| API | 用途 |
|---|---|
| `K.tts(...)` | 逐句合成；缓存 key = text+voice+rate+pitch 哈希；网络重试 4 次；可选尾静音裁剪 |
| `K.loudnorm_two_pass(...)` | 两遍响度标准化，返回可给 `-af` 的滤镜串 |
| `K.loudness(path)` | 返回 `{I, LRA, TP}`（真峰已开 `ebur128=peak=true`） |
| `K.AudioBus.music_bed(...)` | 连续配乐床（和弦交叉淡化，无接缝爆点） |
| `K.AudioBus.mix()` | 归一化 + 软限幅，打印叠加峰值，>0.97 报警 |
| `K.wrap_cn_cached / text_w_cached` | 场景每帧排版必用（实测单帧 12ms → 4.6ms） |
| `K.glyph_missing_chars / check_glyphs` | 缺字形自查（✓ × ↵ 会画成方块） |
| `K.write_ass(...)` | 直接输出 ASS，头里声明 PlayResX/Y=1920/1080 |
| `K.encode_quality(film, ref_img=...)` | 锐度比；参考帧必须来自场景函数，不能是成片抽帧 |

## 附：SKILL.md 正文迁入（原 10 脚本资产）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 10. 脚本资产

> 全部脚本都在技能目录里按路径调用，**不需要拷进工程目录**（零拷贝，见 §1）。
> 这里只列"哪个脚本干什么"；逐脚本的参数、契约、坑位见 `references/script-index.md` 和各自的 `--help`。

| 你要干的事 | 用哪个 |
|---|---|
| 出片前把 8 个问题问完（含制作方式与产线推荐；hybrid 形态用 `--hybrid-form {3,1}` 显式指定，默认 3） | `scripts/intake.py` |
| 出候选 / 冻结设计 / 换方向重出 / 手改设计后 `--adopt` 重绑指纹 | `scripts/propose.py` |
| 排轴 / 渲染 / 混音 / 质检 / 批量 / 断点续跑 | `scripts/render.py`（17 个 stage） |
| 评候选静帧"好不好看"（离线打分 + 可选 VLM） | `scripts/critic.py` |
| 记不住入口时 | `scripts/make.py next`（只读：现在到哪一步 + 唯一该跑的命令） |
| 设计 DSL / 预览 / 场景语法 / 声线 / 排版内核 | `designkit.py` `previewkit.py` `grammar.py` `voicekit.py` `filmkit.py` |
| 配乐 / 音效 / 混音原语 | `musicgen.py` `sfxkit.py` `scorekit.py` |
| 门禁账本 / 阶段新鲜度 / 契约 / 渲前预检 | `gates.py` `stagewatch.py` `filmcheck.py` `preflight.py` |
| 帧级 / 全片 / ASR 质检 | `qa_frames.py` `qavmaf.py` `qaasr.py` |
| 浏览器逐帧渲染 | `webengine.py` |
| **素材剪辑一条龙**（下载/转写定位/切镜/混音/字幕/门禁） | `scripts/footage.py`（12 个 stage） |
| 素材线核心：取材 / 剪辑 / 专属门禁（`footageqa.py` 的 F1–F9；`footagekit.source_budget` 素材预算） | `footagekit.py` `footageedit.py` `footageqa.py` |
| **hybrid 形态 3 合成**（素材打底 + 小面积叠加 + 强制响度归一） | `scripts/compose.py` |
| **hybrid 风格对齐**（素材画像 -> 图文段配色/画幅；素材本身不上色） | `scripts/matchstyle.py` |
| 回归自检（150 条断言） | `selfcheck.py` |
| **视频合集（系列）：锚点 / 派生 / S1–S5 门禁 / 评审包 / 发布物料** | `scripts/series.py`（详见 [series.md](series.md)） |

内置资产：`assets/scenes.py`（默认渲染器；要改画面就拷成自己的 `scenes.py`）、
`assets/film.json`（测试夹具，不是模板）、`assets/design_fixture.json`（金帧基准）、
`assets/voice_loudness.json`（响度补偿实测表）。

技能工具（在 `<SKILL_DIR>/tools/`）：`estimate.py` 开渲前预演、`golden_frames.py` 金帧像素回归、
`silhouette_qa.py` 剪影可区分（S13，离线检查，不进账本）、`audio_similarity.py` 音频相似度、
`audio_offset.py` 音轨偏移实测、`asset_license.py` 素材授权台账、`refscan.py` 参考片逆向、
`matchstyle_selftest.py` hybrid 风格对齐自检、`footage_selftest.py` 素材线自检、
`scenes_hybrid_selftest.py` 形态 3 模板帧纯度自检。`selfcheck.py` 是唯一可用性判据；
上游仓库级的 `ci_check.py` / `selftest_noscipy.py` / `series_selftest.py` / `plugin_entry_check.mjs` /
`host_contract_check.mjs` 不随本收编版分发。
