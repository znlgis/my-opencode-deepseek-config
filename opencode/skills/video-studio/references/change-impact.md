# 改了东西要重跑什么（改动影响表）

> 这张表的存在理由：**"我就改一句台词，要重渲全片吗？"** ——别靠猜。
> 有两个依据：`render.py --stage explain`（机器判断哪些阶段过时）与本表（人读的因果）。
> 两者不一致时**以 `--stage explain` 为准**——它看的是文件的真实指纹，不是经验。

## 0. 先记住三条

1. **时间轴是唯一的地基**：凡改了影响"每句多长"的东西（台词、语速、停留），
   下游 `score → beats → cues → sfx → audio → frames → mux → qa` 全部要重跑（score 在前：cues 解拍要用这一版的音乐）。
   改字幕文案（`sub`）不影响语音时长，但会改字幕窗口 → 也要重跑 layout 及之后。
2. **画面代码（scenes.py）变了，音轨可以复用**，但 `frames` 与 `qa` 必重跑
   （qa 的锐度参考帧是场景函数重新渲染的，画面一变参考帧就失效）。
3. **分块缓存会自己拒绝复用**：改过剧本/时长/分块参数后再 `--resume`，
   `_frames_plan_stamp` 会发现指纹不符并拒绝拼接——**别手工删 `_plan.json` 绕过它**，
   按提示 `rm -rf work/segments` 重渲。

## 1. 影响表（本机 1080p30 口径）

| 改了什么 | 失效产物 | 最小重跑 | 成本量级 |
|---|---|---|---|
| `lines[].text`（台词） | tts(该句) / timeline / cues / sfx / audio / frames / mux / qa | `tts → layout → cues → sfx → audio → frames → mux → qa` | 秒级(TTS) + 帧数÷40 s |
| `lines[].sub`（字幕文案） | sub.srt / sub.ass / timeline 的字幕窗口 / frames / mux / qa | `layout → frames → mux → qa`（TTS 可复用） | 帧数÷40 s |
| `lines[].hold` / `lead` / `tail` / `bar` | timeline / cues / frames / mux / qa | 同上 | 帧数÷40 s |
| `lines[].kind` | 声线计划 / 配乐分段 / 画面版式（scenes 按 kind 选绘制函数） | `style → tts → layout → …` 全链 | 全片 |
| `lines[].type` / `items` / `stats` / `steps` / `series` / `sides` / `big` / `kicker` / `sub` / `chapter` / `quote` / `by`（**只影响画面的字段**） | timeline / storyboard / frames / mux / qa | `layout → frames → mux → qa`（**TTS 可复用**：layout 会把这批字段从剧本合并进 `work/tts.json` 的 line 快照，并打印合并了哪些行） | 帧数÷40 s |
| `lines[].hold` / `lead` / `tail` / `bar` 之外的节奏（`pacing.*`） | timeline / cues / frames / mux / qa | `layout → cues → frames → mux → qa` | 帧数÷40 s |
| `design.structure.target_sec`（时长下限） | G15 判定（qa） | `qa`（改的是门禁判据，不影响画面） | 秒级 |
| `work/design.json`（设计变了：配色/字体/母题/版式/字幕/配乐/声线） | style.json / storyboard / voice_plan / tts(换声线时) / score / audio / frames / qa | 看 `--stage explain`：通常是全链 | 全片 |
| `bpm` / `music.*` | score / audio / mux | `score → audio → mux → qa` | 秒级 |
| `sfx.cues` / `scenes.py 的 cues()` | cues.json / sfx.wav / audio.wav / mux | `cues → sfx → audio → mux → qa` | 秒级 |
| `scenes.py`（画面代码） | frames / qa（参考帧失效） | `frames → mux → qa`（音轨可复用） | 帧数÷40 s |
| `overlay.json` / `compose.py` 的叠加层与预算（图层、面积、时间窗、`role=cover`） | `work/overlay_audit.json` / `work/silent.mp4` / `work/audio_norm.wav` / 成片 / `qa` | `compose.py --stage all`（只想看时间窗就先 `--stage overlay`；底片不用重切） | 一次编码，数十秒 |
| `crf` / `preset` | 只影响 mux | `mux → qa` | 1–3 s |
| `engine`（pil ↔ web） | frames / qa / 分块（两条渲染路径不留复用） | `frames → mux → qa` | 帧数×(1÷fps 或 0.08–0.13 s) |
| `tts_workers` / `chunk_frames` / `--jobs` | 只影响调度 | 无需重跑 | — |

## 2. 三个常见错误（都真的发生过）

| 错误做法 | 后果 | 正确做法 |
|---|---|---|
| 改了 `text` 只重跑 `tts` | 新语音配旧时间轴 → 字幕漂移、音效错位 | 跑 `--stage explain`，按它给的最小重跑命令 |
| 改了 `design.json`（或重新 `--confirm` 了另一份）只重跑 `frames` | 画风换了但配乐/声线还是旧的（或反之） | 设计是所有下游的上游，通常整链重跑；`--stage style` 先看解析结果 |
| 手工删 `work/segments/_plan.json` 绕过指纹 | 拼接出的片子画面和旁白对不上，且**不报错** | 删 `work/segments` 整目录重渲 |

## 3. 一条命令代替这张表

```bash
python render.py --stage explain          # 哪些阶段过时了、为什么、最小重跑命令
python render.py --stage qa --strict-stale  # 有过时就失败（CI / 交付前）
python scripts/stagewatch.py --work work --json   # 机读（给脚本/agent 用；render.py 没有 --json）
```

## 4. 和人工签核的关系

签核（`--stage accept`）绑的是**内容指纹**（剧本 + scenes.py + 引擎）。
所以：**改了上面表里任何一项，之前的签核都会自动失效**，需要重新看、重新签。
这不是麻烦，是这套机制存在的意义——否则"我签过了"会变成一张永远有效的空头支票。

## 5. 两版剧本改动清单（只读）

```bash
python <SKILL_DIR>/scripts/make.py diff old.json new.json --work work
```
输出新增/删除 id、影响语音或结构的行、仅画面变化行、章节标签变化。它只是提示问题范围；真实哪些阶段需要重跑，以上文 `--stage explain` 的指纹结论为准。

## 6. 合集（系列）改动影响（`series.py`）

合集在单集之上多了一层锚点/派生/系列门禁，单集阶段影响仍同上表；合集层的最小重跑原则：

| 改了什么 | 失效产物 | 最小重跑 |
|---|---|---|
| `series.json` 的 `level` / `format` | 旧锚点 `anchorHash` 过期（`stale`） | `propose` → `confirm` → `plan` → `render` → `verify --strict --full-qa --review` → `publish` |
| `series.json` 的 `templates` / `qa` / 标题 / 集序 / `publish` | 系列快照变化：旧验收、评审包、发布物料过期；集序变化还会改配乐 seed 与版式轮换 | `plan` → `render`（受影响集）→ `verify --strict --full-qa --review` → `publish` |
| `series-overrides.json`（`episodes/<id>/` 下） | 该集派生 design（白名单/取值不合规会停 2） | `plan` → `render --episodes <id>` → `verify` → `publish` |
| 锚点 `series/style.json` 或重新 `confirm` 另一候选 | 全部集派生 design / 有效剧本 / 单集 QA | `plan` → `render` → `verify --strict --full-qa --review` → `publish` |
| 某集 `film.json`（台词/画面字段） | 该集有效剧本哈希；仅该集成片与 QA 过期 | `plan` → `render --episodes <id>` → `verify` → `publish` |
| 某集 `work/design.json` 手改 | 与锚点派生结果不一致（S1 fail） | **禁止**：改 `series-overrides.json` 后 `plan`（见 [series.md](series.md) §5） |
| 合集根/单集 `scenes.py` | 各集画面与单集 QA；各集 scenes 必须一致 | 统一放合集根后 `render`（受影响集）→ `verify` |

`next` 会按当前快照给出唯一下一步；完整的锚点指纹、快照覆盖范围与系列门禁判据见 [series.md](series.md)。

---

## 7. 2026-12 增补：依赖级失鲜解释、检查缓存与分段续渲（P1-2）

- **失鲜原因说人话**：`python scripts/stagewatch.py --work work --json` 的每行新增 `stale_reasons[]`，逐条说明「改了什么 → 哪些资产/阶段失效 → 最小重做集」，例如：改台词（`script`）→ TTS/时间轴/字幕/配乐分段/音效/混音/画面/成片/QA；改声线（`design`/`style`）→ TTS 与整链；改 `words`/字幕 → `sub.srt/sub.ass` 与画面；改设计 → 画面全量重渲（分段续渲时按段指纹只补失效段，改全片输入需重渲；具体开关见 render.py 的 `--stage frames` 说明）。`minimalStages` 是按 `STAGE_IO` 依赖图算出的最小重做集，`minimalRerun` 是对应 `render.py --stage ...` 命令；`segmentsHint` 给出分段续渲建议。原有 `issues[].rerun`/`RERUN_HINT` 与 strict 语义不变。
- **检查缓存**：`checkcache.py` 只缓存 **pass** 结果（fail/skip/error 永不缓存），键 = 检查 id + 输入指纹 + 工具/浏览器身份 + 参数，放在 `work/.cache/checks/` 私有目录；指纹或工具身份变化自动失效。`--status` 只读统计，`--clear --confirm` 清空。
- **分段续渲启动开销**：`checkcache.plan_segment_reruns(n_segments, dirty_indices, merge_gap=1, max_group=4)` 把相邻失效段合并成最少启动批次；`estimate_rerun_cost(groups)` 粗估启动/渲染秒数。`--segments` 仍是"只重渲选定段、其余必须可复用"，`--only-stale` 只补"已证明过时"的段，`--reset-segments` 全量。
- **降级账本**：`degradations.py --work work --list --json` 查看 `work/degradations.json`（TTS 重试、字体回退、素材替代、渲染器回退等）；降级不改变门禁三态，但 QC 报告/交付摘要应逐条列出（`degradations.report_lines(work)`）。
- **人工覆盖层**：改 `work/overrides.json`（`overrides.py --project . set --target design --path /visual/layout --value '"center"'`）等于改内容：覆盖层指纹进内容指纹 → 旧签核/旧评审回执自动失效；重生成 design.json 不会冲掉覆盖（优先级：design.json < overrides 条目，同 path 列表后者胜）；no-op/失效条目自动清理，删空自动删除文件。
- **定位式修改**：`changekit patch --id <实验> --locator '{"objectId":"s2"}' --ops '[...]'` 只允许改被指认对象/字段（越界拒绝）；所有改动进入 `work/changes.json`，用 `changekit changes | diff --change-id ID | revert --change-id ID --confirm` 查看/按条回滚（回滚前要求目标当前值仍等于该变更写入的新值，且自动备份到 `work/changes-backup/`）。
