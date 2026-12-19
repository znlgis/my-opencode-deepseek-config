# 审片回执闭环与只读证据包（review-loop）

> 审片回执绑定、复算、跨轮问题台账与只读证据索引的闭环规则。

> 适用：`<SKILL_DIR>/scripts/reviewloop.py`、`<SKILL_DIR>/scripts/evidencepack.py`、`<SKILL_DIR>/schemas/review.schema.json`。
> 定位：**不改** `reviewscore.py` 的评分/加权/阈值规则与 `issueledger.py` 的台账迁移规则，只在它们外面把「评审包 → 回执 → 复算 → 问题台账 → 下一轮」接成可复核闭环，并给只读入口/评审者提供有界证据索引；reviewscore 只补齐了与 schema 对齐的 `issue.id` 必填校验。
> 纯标准库、Python 3.9 语法兼容、兼容 Windows 路径；**不调用任何模型 API、不读取密钥**；评审仍由调用方派独立评审者（人或另一个 agent）完成。

## 1. 为什么需要

`reviewscore.evaluate()` 只复算回执内容，抓不出三类事：

1. 回执是上一版片子的（材料已换、帧已换、内容指纹已变）；
2. 视觉项打了高分，但评审包里一张验收帧都没有（或没附证据）；
3. 上轮 CRITICAL 被本轮评审漏提、或本轮自己把问题写成 `VERIFIED` 想直接放行。

`reviewloop` 在 reviewscore 结果之外再叠一层保守判定：**任何一层不通过，`passed` 都为 false**；它不会把 reviewscore 的 false 改成 true。

## 2. 产物与位置

默认项目根 = 当前工作目录；`--work` 默认 `work`（相对 cwd）；评审目录默认 `<work>/review`；台账默认 `<work>/issues.json`。

| 路径 | 谁写 | 说明 |
|---|---|---|
| `work/review/REVIEW.json` | `prepare` 发模板；评审者填写 | 带 `loop` 绑定块的回执；人工/agent 只填 `dimensions`/`issues`/`claimed`，不动 `loop` |
| `work/review/SCORE.json` | `score`（也兼容旧流程） | 顶层含 `ok/passed/weighted_score/blocking/codes/score/ledger/binding/round/receiptSha256/...`；原始 reviewscore 结果完整保存在 `score` 键 |
| `work/review/LOOP.json` | `prepare`/`score` | 发放记录 `issued`、已评轮次 `history`、`lastRound`（状态文件；损坏时失败关闭） |
| `work/review/history/round-NNNN/` | `score` | 归档 `REVIEW.json`、`SCORE.json`、`META.json`，以及 `LEDGER.prev.json` / 写回后的 `LEDGER.json` |
| `work/review/history/superseded/<时间戳>/` | `prepare` | 已经评分/已过期/旧式回执被新模板替换前的原件 |
| `work/review/EVIDENCE.json` / `EVIDENCE.md` | `evidencepack.build`（`prepare` 会自动刷新） | 只读证据索引与摘要；**不是评审结论** |
| `work/issues.json` | `score` 仅在合规时经 `issueledger.save` 原子写回 | 跨轮问题台账（`version: 1, issues: [...]`） |

其余原产物（film.json、timeline.json、gates.json、qa/*、packet.json、帧、成片）**一律不改**。

## 3. CLI

以下命令均 `python <SKILL_DIR>/scripts/<脚本>`（Windows 用 `py -3` 亦可）；加 `--json` 时 stdout 只有一个 JSON 对象。

### 3.1 reviewloop.py

```text
prepare --work work [--review-dir DIR] [--ledger JSON] [--film film.json] [--out out/film.mp4] [--json]
score   --work work [--revisions '{"visual":"r2","audio":"a3"}'] [--ledger JSON] [--review-dir DIR] [--json]
status  --work work [--review-dir DIR] [--ledger JSON] [--json]      # 只读
history --work work [--review-dir DIR] [--json]                      # 只读
```

退出码：`0` 通过/命令成功；`1` 不通过或回执不可信（`score` 的 `passed=false`）；`2` 输入不合法/缺评审包/坏台账/写盘失败（没查 ≠ 通过）。`status`/`history` 只要读取成功即 `0`（即使作品未通过）。

#### prepare —— 发/刷新模板

- 读取 `packet.json` 与评审目录内**实际存在**的材料（`packet.json`、`PACKET.md`、`REVIEWER-BRIEF.md`、`_source.json`、`_sheet.png`、`frames/` 下图像文件），逐个 sha256，合成 `bundleSha256`；再叠加 `contentHash`，以及两个 QA 状态摘要：`gatesStateSha256`（`work/gates.json` 的 items `id/status/detail` + `bypassed` 规范化后的 sha256，不含时间戳等易变字段）与 `qcReportSha256`（实际 `QC-REPORT.md` 的字节 sha256）；文件当时不存在记空串。三者都写进回执 `loop.binding` 与发放记录。
- 先调用 `evidencepack.build` 刷新 `EVIDENCE.json` / `EVIDENCE.md`（失败写入 `evidence.error`，不阻断发模板）。
- 已有 `REVIEW.json` 且：是本工具发放的、绑定仍等于当前材料、未评分、轮次 = `lastRound+1` → **原样保留**（`created=false, kept=true`，不覆盖评审者正在写的内容）。
- 否则（已评分、已过期、旧式/损坏、或当前没有回执）→ 把现有 `REVIEW.json`/`SCORE.json` 归档到 `history/superseded/`，发放新 `receiptId`、新轮次 `lastRound+1` 的模板。
- 模板 `issues` 会**带入上轮台账未闭合项**（`carried=true`，保留 id/severity/status/dimension/evidence；RESOLVED 带 `fix_revision`）作为下一轮评审必须逐条回应的种子。它们不是本轮验证过的结论。
- 返回（JSON）主要字段：`ok, created, kept, round, receiptId, receipt, binding, visual, evidence, carriedForward, superseded, message, next`。

#### score —— 复算 + 台账 + 归档

顺序与判定：

1. 严格读 `LOOP.json` 与 `work/issues.json`（结构不对 → 退出 2，不写任何东西）。
2. 校验回执身份：尚未填写的模板（全部维度 `score=null`、`claimed=null`，且 `issues` 为空或只有 `carried=true` 的带入种子——首轮与第 2 轮起同样适用）→ `RECEIPT_TEMPLATE_UNSCORED`（不归档、不消耗轮次）；没有 `loop` 块 → `RECEIPT_BINDING_MISSING`；`receiptId` 不是本工具发放 → `RECEIPT_NOT_ISSUED`；同一回执已评过且字节相同 → **幂等重放**返回归档结果（`replay=true`，不改台账/状态）；同一 `receiptId` 但内容已改 → `RECEIPT_ALREADY_SCORED`（不复评、不消耗新轮次）；轮次不是当前应评轮 → `RECEIPT_ROUND_STALE`。以上都 `passed=false`、不写台账、不归档。
3. 绑定校验：`issued.bundleSha256` 与当前材料不一致 → `RECEIPT_STALE`；回执 `loop` 的 `bundleSha256`/`contentHash` 被改 → `RECEIPT_BINDING_MISMATCH` / `RECEIPT_CONTENT_HASH_MISMATCH`；`gates.json` 的 `contentHash` 与 `packet.json` 不一致 → `CONTENT_HASH_MISMATCH`；`packet.contentHash` 为空 → `CONTENT_HASH_MISSING`；**同一 contentHash 下门禁条目状态/详情或 `bypassed` 变了**（`gates.json` 重跑 QA）→ `GATES_STATE_CHANGED`；QC-REPORT.md 内容变了 → `QC_REPORT_CHANGED`；回执 `loop.binding` 里的这两个摘要与发放记录被改 → `RECEIPT_BINDING_MISMATCH`。三者均置 `stale=true`、不写台账。旧版发放记录没有这两个摘要字段时跳过对应比对（兼容旧模板）。仅时间戳/统计汇总变化不让摘要变，避免 QA 重跑虚报过期。QC 摘要的归一化规则：自动生成的分节/结论行只有在与当前 `gates.json` 可推导的结论类别（未通过 / 未判定 / 有条件通过 / 通过）一致时才归一为带类别的占位；把结论原地改成与账本不一致的类别会改变摘要 → `QC_REPORT_CHANGED`。
4. 视觉证据：`packet.reviewFrameCount`（缺失时 `shotCount*2`）必须 > 0 且实际帧数不少于它 → 否则 `PACKET_FRAME_COUNT_INVALID` / `REVIEW_FRAMES_INCOMPLETE`；`frames/` 无图且无 `_sheet.png` → `VISUAL_EVIDENCE_UNAVAILABLE`；此时若回执还给 visual 打了分 → 追加 `VISUAL_CLAIM_WITHOUT_EVIDENCE`。缺 `_sheet.png` 只记 `warnings: ["REVIEW_SHEET_MISSING"]`（不阻断）；缺 `PACKET.md` 等只入 `warnings`。
5. `reviewscore.evaluate(body)` **原样复算**（不改规则、不改字段）。`errors`（如 `MISSING_EVIDENCE:<dim>`、`REVIEW_CORE_DIMENSION_UNSCORED`）与 `mismatches`（如 `REVIEW_SCORE_MISMATCH`）使 `score.ok=false`。
6. 台账适配 `apply_review_to_ledger`（见 §4）。任何 `violations` 都不写回。
7. 写回条件：`score.ok` 为真 **且** 无上述闭环 codes **且** 台账 transition `ok`（无违规）。只把通过 `issueledger._validate_for_write` 的新台账经 `IL.save` 原子写入。注意：评审结论是 fail 但回执自洽（`score.ok=true, passed=false`）时仍会更新台账——新问题要入库、已修问题要留痕。
8. 最终判定：

```text
trusted         = reviewscore.ok 且 codes 为空
ledger_compliant= carry_forward.ok 且无违规
ok              = reviewscore.ok 且 trusted 且 ledger_compliant      # 这份结果是否可信可用
passed          = reviewscore.passed 且 trusted 且 ledger_compliant 且台账无未验证阻断项
delivery_allowed= reviewscore.delivery_allowed 且 trusted 且 ledger_compliant 且台账无未验证阻断项
```

9. 无论通过与否，只要进入了本轮评分就归档到 `history/round-NNNN/`，`lastRound` 置为本轮；**每份发放的回执只评一次**。本轮因篡改/违规失败后，修改内容需重新 `prepare` 进入下一轮（旧台账不变，被带入的未闭合项仍在）。

`SCORE.json` 顶层字段：`schema, kind, generatedAt, round, receiptId, receiptSha256, bundleSha256, contentHash, ok, passed, delivery_allowed, weighted_score, threshold, blocking, stale, codes, warnings, score, binding, visual, ledger, replay, message`。`score` 为 reviewscore 原始结果（`errors/mismatches/blocking_issue_ids/dimension_rows/...`）；`ledger` 为 `{written, path?, violations, violationDetails, summary, openBlocking, carriedForward, reason}`。`codes` 是闭环级阻断代码（台账违规码如 `UNRESOLVED_ISSUE_OMITTED:C1` 也会并入）。

闭环 codes 速查：`RECEIPT_BINDING_MISSING`、`RECEIPT_NOT_ISSUED`、`RECEIPT_ALREADY_SCORED`、`RECEIPT_ROUND_STALE`、`RECEIPT_STALE`、`RECEIPT_BINDING_MISMATCH`、`RECEIPT_CONTENT_HASH_MISMATCH`、`CONTENT_HASH_MISMATCH`、`CONTENT_HASH_MISSING`、`GATES_STATE_CHANGED`、`QC_REPORT_CHANGED`、`REVIEW_FRAMES_INCOMPLETE`、`PACKET_FRAME_COUNT_INVALID`、`VISUAL_EVIDENCE_UNAVAILABLE`、`VISUAL_CLAIM_WITHOUT_EVIDENCE`、`LEDGER_OPEN_BLOCKERS`、`LEDGER_INPUT_INVALID`、`LEDGER_WRITE_REJECTED`、`RECEIPT_INVALID_PAYLOAD`。

#### status —— 只读状态（供只读入口）

顶层：`schema, kind, ok(=读取成功), state, stale, project{work,reviewDir,receipt,score,ledger}, round, binding{bundleSha256,contentHash,matches}, review{present,template,passed,weightedScore,problems}, ledger{present,total,openCritical,openMajor,openBlocking,carriedForward,error}, codes, warnings, next{step,reason,command}, message`。

`state` 枚举：`no-packet`（评审包缺失/不可读）、`no-receipt`（有包无回执）、`template`（已发模板未评分）、`stale`（绑定过期/回执被改/SCORE 缺失、损坏或与归档原件/复算结论不一致/LOOP 损坏）、`scored-pass`、`scored-fail`。已评分时 `status` 将当前 `SCORE.json` 与 `history.archive` 归档原件逐字段核对并要求顶层判定与复算子结果自洽，不符给 `SCORE_MISMATCH` 并置 stale（不信任被改写的顶层 `passed`/`weighted_score`，与 `score()` 重放同口径）。`next.step` ∈ `render-review` / `prepare` / `review` / `fix` / `signoff`。`ok` 只表示读取成功，**是否通过看 `state` 或 `review.passed`**。

#### history —— 只读历史

`{ok, schema, kind, lastRound, rounds:[{round, at, passed, ok, weightedScore, receiptId, receiptSha256, bundleSha256, ledgerWritten, codes, archive}], message}`。

### 3.2 evidencepack.py

```text
build --work work [--review-dir DIR] [--out out/film.mp4] --json   # 唯一写入子命令：写 EVIDENCE.json/.md
query --work work [--scene <场景id>] [--at <秒>] [--json]          # 只读（不写 EVIDENCE）
```

退出码：`0` `ready`/`partial` 且未过期、查询命中；`1` `missing`/`stale`/`invalid`/`empty`/查询无匹配；`2` 参数不合法或写盘失败。`--json` 时 stdout 总是 JSON（含错误）。

## 4. 问题台账适配（issueledger）

`review_issues_to_current(issues, prev_ledger=None)` 把 reviewscore 的 `issues` 数组转成 `issueledger.carry_forward` 的 `current` 对象行：

| 评审回执字段 | 台账字段 | 规则 |
|---|---|---|
| `id` | `id` | 必填、唯一；缺失/重复 → 整轮 `LEDGER_INPUT_INVALID`，不写回 |
| `severity` | `severity` | `CRITICAL/MAJOR/MINOR`；不可降级（`SEVERITY_DOWNGRADE`） |
| `status` | `status` | `OPEN/IN_PROGRESS/RESOLVED/VERIFIED/WONT_FIX`；状态迁移由 issueledger 判 |
| `owner_stage`（或按 `dimension` 默认映射） | `owner_stage` | 新问题必须有；映射：story→script、visual→visual、audio→audio、pace→editing、subtitle→subtitle、consistency→design、platform→platform、delivery→delivery。老问题没给就沿用，显式改了 → `OWNER_CHANGED` |
| `fix_revision` | `revision` | RESOLVED 必须有 revision（`fix_revision` 或 `--revisions` 里 owner_stage 的值），且要**不同于台账里上一次记录的 revision**；VERIFIED 必须上轮已是 `RESOLVED` 且当前 revision 与修复版本一致（否则 `VERIFY_BEFORE_FIX`） |
| `evidence`, `closed_by` | 同名 | 原样保留 |

`apply_review_to_ledger(prev_ledger, issues, round_no, stage_revisions)` 只是 `IL.carry_forward` 的适配器，返回 `{ok, ledger, violations, violation_details}`，**本身不写盘**；`score` 只在可信且 `ok` 时 `IL.save`。

跨轮流程（与 `issueledger` 原规则一致）：

- 上轮未闭合的阻断项（issueledger 的 omitted 判据：severity ∈ CRITICAL/MAJOR 且 status ∉ {VERIFIED, WONT_FIX}）→ 本轮 `issues` 里必须出现；**漏提 → `UNRESOLVED_ISSUE_OMITTED:<id>`**，不写回，下轮 `prepare` 继续带入。
- 想把问题关掉：本轮标 `RESOLVED` + `fix_revision`（或 `--revisions owner_stage`）且版本与上轮不同 → 台账更新为 RESOLVED（但 reviewscore 口径下 RESOLVED 仍阻断）；下一轮同版本标 `VERIFIED` → 台账更新为 VERIFIED，不再阻断。
- 首次出现就标 VERIFIED / RESOLVED 缺版本 → 违规，台账不写回（不可自证放行）。
- 口径差异提醒：`issueledger` 把 `WONT_FIX` 视为有理由关闭；`reviewscore` 却规定阻断级 `WONT_FIX` 仍阻断（`status != VERIFIED`）。闭环的 `passed` **同时要求 reviewscore.passed**，所以遗留的阻断级 `WONT_FIX` 仍会让本轮 `passed=false`（`LEDGER_OPEN_BLOCKERS`）；要最终通过必须按 RESOLVED → VERIFIED 的正规路径验证，或经人工明确改判（不在本工具内自动处理）。`ledger.openBlocking` 正是按 reviewscore 口径统计。
- `ledger.openCritical/openMajor` 来自 `IL.summary`（WONT_FIX 不计）；`ledger.openBlocking` 按 reviewscore 口径。

## 5. 证据包 `evidencepack.py`

### 5.1 来源（存在才用；缺失标 skipped，不编造）

| id | 路径 | 提取 |
|---|---|---|
| `timeline` | `work/timeline.json` | scenes → id/index/start/end/dur/timecode；用 `reviewkit.review_marks(timeline)` 现算每段 enter/settle 帧号、秒、时间码 |
| `review`（frames） | `<review>/frames/*.png`、`_sheet.png` | 按 render.py 的 `%02d_<段id>_<enter|settle>_<秒>s.png` 实际存在才引用；不存在的 mark 写 `path:null, exists:false` |
| `packet` | `<review>/packet.json` | 标题、contentHash、frameSource、预期帧数；与 timeline 预期不符记 `PACKET_FRAME_COUNT_MISMATCH` 警告 |
| `source_meta` | `<review>/_source.json` | 成片 `size/mtime` 与当前 mp4 对账；变了/不存在 → `staleHints` + `STALE_SOURCE:mp4`；query 时判 `stale` |
| `gates` | `work/gates.json` | `items[].status` 汇总 `gateCounts{pass,fail,skipped}`；fail → `GATE_FAIL:<id>` (error)、skipped → `GATE_SKIPPED:<id>` (skipped)；写 `gates[]`（只列非 pass，≤60） |
| `deep` | `work/qa/deep.json` | `errors` → `deep.error`，`warnings` → `deep.warning`；从文本里尽力取 `t=…`/`@…`/`…s` 时间点并映射场景；不用 luma/loudness 大数组 |
| `text_layout` | `work/qa/text_layout.json` | `errors`→`text_layout.error`、`warnings`→`text_layout.warning`、`skipped/failed`→`skipped` 级；`段id@秒s` 前缀能对上真实场景才挂场景 |
| `precheck` | `precheck.json`（根目录，其次 `work/precheck.json`） | `errors`→`precheck.error`、`warnings`→`precheck.warning`；`ok=false` 无 errors 时补 `precheck.not_ok` |
| `qc_report` | 成片同目录 `QC-REPORT.md`（其次 `out/`、`work/`） | 只索引 sha256；`gates.json` 不可用时从「门禁矩阵」表兜底 `QC_GATE_FAIL:<id>`/`QC_GATE_SKIPPED:<id>`；摘录「绕过的门禁」→`qc.bypassed` warning |

每个源隔离异常：坏 JSON / 结构不合法 → `extractors[id].status="failed"` + `EXTRACTION_FAILED:<id>` (error)，其余源照常提取，状态降为 `partial`，不会整个崩。

### 5.2 有界常量

`MAX_EVIDENCE=100`（总条目）、每 `(source, level)` 20 条、`MAX_SCENES=300`、`MAX_GATES=60`、消息默认 300 字符（`truncated:true`）、每份源最多 3000 个帧文件、QC 报告最多读 4 MB。`truncated: {evidence: bool, scenes: bool, dropped: {source: 被丢弃条数}}`。

### 5.3 `EVIDENCE.json` 主要字段

`schema(=1), kind("video-studio.evidence"), generator, generatedAt, project{work,reviewDir,film,qcReport}, title, state, complete, fingerprint, snapshotSha256, contentHash, sources[], extractors[], visual, scenes[], gates[], gateCounts, evidence[], counts{error,warning,skipped,total}, truncated, stale(false), staleHints[], message, hint`。

- `state`：`ready`（timeline/gates/deep/text_layout/source_meta 全部 ok、无提取失败、无可信指纹冲突、视觉 ready=逐镜帧齐全且联系表在、成片对账未变）、`partial`（有证据但不全/有失败/有缺帧）、`empty`（没有任何有效证据）。
- `sources[]`：`{id, role, path, present, bytes, sha256}`（id 如 `timeline/gates/deep/text_layout/precheck/qc_report/packet/source_meta/film/sheet/frame:<文件名>`）；`path` 项目相对正斜杠，项目外才绝对路径。
- `fingerprint` = 对 sources 的 `[id, role, path, present, bytes, sha256]` 列表规范化 JSON 的 sha256；任何源/帧内容变化或增删 → 指纹变。
- `snapshotSha256` = 对除自身外的整个快照做 `sort_keys` 规范化 sha256，用于抓「源没变但 EVIDENCE.json 被改」。两者任一不符：`invalid`。
- `visual`：`{available, status(ready|partial|missing), expectedFrames, foundFrames, frameFiles, sheet{path,exists}, unmatched[], unmatchedCount, frameSource?}`。`foundFrames` 只数**实际对上帧号的现有文件**；不存在的图不会出现在 `frames[]`/`mark.path`。
- `scenes[]`：`{id, index, start, end, dur, timecode, marks[{kind,frame,sec,timecode,path,exists}], frames[{path,kind,frame,sec}]}`。
- `evidence[]`：`{id:"EV-0001", source, level(error|warning|skipped), code, message, scene|null, at|null, timecode|null, truncated?}`。`scene=null` 表示全局信号（门禁/预检等），切片时归入每个查询。`at` 来自显式数据或文本时间点启发式，只作定位线索。
- `extractors[]`：`{id, status(ok|skipped|failed), detail}`。

### 5.4 `query` 只读查询

读 `EVIDENCE.json` 前先校验 `kind/schema`、`snapshotSha256`；再重新清点源文件与 `_source.json` 登记的成片大小/mtime 对账：

- 源/帧变化或成片变了 → `state="stale"`, `stale=true`, `ok=false`, `changedSources=[...]`（成片变化用 `"mp4"`），`staleHints` 给原因，**返回的是旧快照供对照**。重新 `build` 即可刷新；成片变了要先重跑 `render.py --stage review` 重抽帧，再 `build`。
- `EVIDENCE.json` 不存在 → `state="missing"`；损坏/自校验失败 → `invalid`；`ok=false`、退出码 1。
- 无 `--scene`/`--at`：返回全片索引（同快照）。
- `--scene <id>`：`scenes` 只留目标场景；`evidence` 只留 `scene==id` 或 `scene==null` 的条目；`counts` 重算为切片计数；`query.sceneId` 给目标。
- `--at <秒>`：按 `[start, end)` 归属（片尾整点归最后一段）；同上切片；`query.atTimecode` 给查询时刻时间码。同时给 `--scene` 与 `--at` 时二者必须一致。
- 无匹配：`ok=false`, `error` ∈ `QUERY_SCENE_NOT_FOUND` / `QUERY_TIME_OUT_OF_RANGE` / `QUERY_TIME_NOT_IN_SCENE`，`query.matched=false`，退出码 1；非法 `--at` → `INVALID_ARGUMENT`，退出码 2。
- 输出 = 快照字段 + `ok, changedSources[], query{scene,at,matched,sceneId,start?,end?,atTimecode?}, hint`；`build` 额外返回 `written{json,markdown}`。

限制：`MAX_SCENES=300` 之外的片段不进入索引，`--at` 查它们会得到 `QUERY_TIME_OUT_OF_RANGE`（诚实报找不到，不猜）；长片请用 `lookrange.py`/`reviewkit` 自行扩展或调大常量。

## 6. 稳定库 API

```python
# <SKILL_DIR>/scripts/reviewloop.py
prepare(work="work", film=None, review_dir=None, out=None, ledger_path=None) -> dict
score(work="work", film=None, review_dir=None, out=None, revisions=None, ledger_path=None) -> dict
status(work="work", film=None, review_dir=None, out=None, ledger_path=None) -> dict   # 只读、缺失不抛
history(work="work", film=None, review_dir=None, out=None, ledger_path=None) -> dict
collect_bundle(work="work", ...) -> dict            # binding dict；无 packet.json 抛 ValueError
review_issues_to_current(issues, prev_ledger=None) -> list
apply_review_to_ledger(prev_ledger, issues, round_no, stage_revisions) -> dict   # 不写盘
carry_forward_ids(ledger) -> list[str]
main(argv=None) -> int

# <SKILL_DIR>/scripts/evidencepack.py
build(work="work", film=None, review_dir=None, out=None) -> dict      # 写 EVIDENCE.json/.md
query(work="work", scene=None, at=None, film=None, review_dir=None, out=None) -> dict
collect(work="work", film=None, review_dir=None, out=None) -> dict    # 只读快照
render_summary(snapshot) -> str
timecode(seconds) -> str|None
main(argv=None) -> int
```

`score` 输入不合法/缺文件/台账损坏抛 `ValueError`，写盘失败抛 `OSError`；CLI 统一转退出码 2。`revisions` 是 dict（如 `{"visual": "r2"}`）。

## 7. 与 render.py / make.py 的接线建议（主线程决定，本轮未改现有文件）

1. **render.py `st_review`（现约 L3227–3490）**
   - 在写完 `packet.json` / `PACKET.md` / `REVIEWER-BRIEF.md` 之后、现有回执复算（现约 L3379）之前：调用 `evidencepack.build(work=work, out=out_mp4)`（或 `reviewloop.prepare(work=work, out=out_mp4)`）刷新证据包与模板；`prepare` 在同一材料且未评分时是 no-op，不会覆盖评审者进度。
   - 回执复算改为优先走闭环：若 `REVIEW.json` 带 `loop` 块或存在 `LOOP.json` → 调 `reviewloop.score(work=work, out=out_mp4)` 并把其结果作为 `score_payload`（其顶层仍保留 `passed/weighted_score/blocking`，现有 R1 的 `score_payload.get("passed")` / `blocking` / `weighted_score` 读取点兼容；`errors` 在 `score_payload["score"]["errors"]`，`codes` 在顶层）。不要再让 `render` 直接 `RS.evaluate` 写 `SCORE.json` 覆盖闭环结果；它看不到 `loop` 绑定、过期与台账规则。
   - 若没有回执：现有逻辑是 skipped（不写 SCORE）。建议仍保持 skipped，但改为调用 `reviewloop.prepare(...)` 发模板/刷新证据，并在 `score_note` 写明“回执模板已发放，待评审”。旧式不带 `loop` 的回执：可继续原 `RS.evaluate` 兼容路径，或统一 `reviewloop.score`（会判 `RECEIPT_BINDING_MISSING` 并拒放行，需要先 `prepare` 重发—评审要重填，属破坏性迁移，请主线程权衡）。
   - R1 门禁（现约 L3447–3489）已按 `score_payload.passed` 与 `warn_payload.verdict` 记账；闭环下 `passed` 为最终值，无需改规则。可在 `detail` 追加 `codes`。
   - 注意：`render.py --stage review` 重跑会重写 `packet.json` 的 `generatedAt` 与 `_source.json` 等；`bundleSha256` 只对评审材料内容哈希，若材料字节变化（重抽帧/重写 packet 内容）旧回执自动 `stale`。
2. **make.py `_state`（现约 L319–390）**
   - 在现有 `step == "review"` 分支（成片、QC、timeline 都在且签核未齐）前，先只读调用 `reviewloop.status(work=work)`：
     - `state == "no-packet"`：`step="review"`，`cmd` 建议 `python <SKILL_DIR>/scripts/render.py --stage review --script film.json --work work --out out/film.mp4`；
     - `no-receipt` / `stale`：`step="review"`，`cmd = python <SKILL_DIR>/scripts/reviewloop.py prepare --work <work> --json`；
     - `template`：`step="review"`，`why` 指到 `work/review/REVIEW.json` 已发模板待独立评审填写；`cmd = python <SKILL_DIR>/scripts/reviewloop.py score --work <work> --json`；
     - `scored-fail`：明确说明“审片回执闭环不通过（见 work/review/SCORE.json）”，`cmd` 指向 `make.py fix` / 修完重跑 review；
     - `scored-pass`：继续原有签核路径（`make.py verify --review` / `render.py --stage accept --gate review` 等），不要把“审片通过”当整个交付签核齐。
   - `cmd_verify(a.review)`（现约 L886）：`render --stage review` 返回 0 后追加 `reviewloop.status`，打印 `state` 与 `next.command`；若 `scored-pass` 才提示签核。
   - **只读约束**：`make.py next/fix` 不得调用 `prepare/score`（会写盘）。只调 `reviewloop.status` / `evidencepack.query`。`make.py verify --review` 才允许触发 `prepare`（或交给已改造的 render）。
3. **只读入口**：只调 `reviewloop.py status/history --json` 与 `evidencepack.py query --work work [--scene|--at] --json`；不要调 `build/prepare/score`。把子进程 cwd 设为用户项目目录；看 `state`/`next.step`/`ok`，不要用 `status.ok` 当通过。
4. **自检**：本收编版不分发上游的 `tools/reviewloop_selftest.py`（仓库回归工具）；`schemas/review.schema.json` 可作为合法 JSON 与枚举一致性检查对象（draft-07 http 方言，与现有 schemas 相同风格）。

## 8. 已知边界与保守取舍

- 不是独立评审本身：评审质量仍取决于干净上下文评审者是否真的看了证据；本工具只保证“没证据/过期/自相矛盾/台账违规不能放行”。`--json` 返回中的所有 `ok` 都不等于作品通过。
- 每份发放的回执**只评一次**：篡改后想重评必须 `prepare` 发新轮；同字节重放幂等。这是为了防止“同轮改口 VERIFIED”的自证。多评审者并行时请用不同的 `--review-dir`，或串行由主线程合并回执。
- 闭环绑定评审目录内的材料（packet/PACKET/brief/_source/帧/联系表）、`gates.json` 的 contentHash 与**门禁结论摘要**（items 的 id/status/detail + bypassed），以及 `QC-REPORT.md` 的内容摘要；同内容指纹下重跑 QA 改结论或改 QC 报告都会令回执 stale。`work/qa/deep.json`、`qa/text_layout.json` 等外部证据的实时新鲜度仍看 `evidencepack.query` 的 `stale`（未纳入绑定以避免无关细节变化令回执无谓失效）。
- 台账 `revision` 只比较值；阶段版本由调用方通过 `fix_revision` 或 `--revisions` 如实提供。默认 `owner_stage` 是角色默认，老问题换角色会被判违规，请在新问题里直接写 `owner_stage`。
- Windows 下 JSON 输出用 UTF-8；重定向/管道时脚本会切 stdout/stderr 编码（与仓库其它脚本同口径）；终端显示乱码时加 `-X utf8`。路径用 `os.path.join` 与正斜杠输出。
- Python 3.9 语法（用 `from __future__ import annotations`，未用 3.10+ 语法）。

## 9. `schemas/review.schema.json`

draft-07（http 方言）；`examples` 内含模板态与最小已填回执两个用例（后者 `claimed.weighted_score=87.41` 与 reviewscore 复算一致）。schema 只写结构硬约束与字段说明，加权/阈值/自证一致性/台账迁移仍分别以 `reviewscore.py` 与 `reviewloop.py` 为准。

口径（与执行器一致）：`definitions.dimension.required` 只有 `evidence`；**`score` 可省略**（等价于 `null`/未评，执行器记入 `skipped_dimensions`；全维未评或核心维 `story`/`visual` 未评仍报错）。`issues[].id` 必须是非空字符串——缺 id / 空白 / 非字符串时 `reviewscore` 报 `ISSUE_ID_REQUIRED:issues[i]` 且 `ok=false`，不再用 `issues[i]` 兜底放行。
