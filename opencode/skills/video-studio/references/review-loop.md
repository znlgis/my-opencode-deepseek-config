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
score   --work work [--revisions '{"visual":"r2","audio":"a3"}'] [--refresh-r1] [--amend] [--ledger JSON] [--review-dir DIR] [--json]
check   --work work [--revisions JSON] [--json]                       # 只读预检：不写台账、不消耗轮次
status  --work work [--review-dir DIR] [--ledger JSON] [--json]      # 只读
history --work work [--review-dir DIR] [--json]                      # 只读
```

退出码：`0` 通过/命令成功；`1` 不通过或回执不可信（`score` 的 `passed=false`）；`2` 输入不合法/缺评审包/坏台账/写盘失败（没查 ≠ 通过）。`status`/`history` 只要读取成功即 `0`（即使作品未通过）。

### 3.1.1 避免无效轮次（4.4.0 新增）

- **先 `check` 再 `score`**：`reviewloop.py check --work work --json` 只读模拟回执填写与台账迁移，列出每条既有问题的合法目标状态与违规原因（如 `VERIFY_BEFORE_FIX`、`ISSUE_REPAIR_ARTIFACT_REQUIRED`），不写盘、不算一轮。模板里每条 `carried=true` 的 issue 带 `legal_next`：上轮 OPEN 本轮即使修好也只能先 RESOLVED，不能直接 VERIFIED；上轮 RESOLVED 且同一 fix_revision 未变的，本轮可 VERIFIED。
- **不要让评审员在预检前提交**：`score` 会把已进入评分的回执归档并拒绝修改后的同一回执复评。`check` 未过时应先让评审员修正回执，而不是评分后作废重开一轮。
- **未写账失败回执的受控纠错**：若已 `score` 但本轮 `ok/passed/ledgerWritten` 全为假（例如填错状态触发 `VERIFY_BEFORE_FIX`、字段/证据格式错误），修正回执后可用 `score --amend` 就地重算，不新增轮次；旧归档保留，历史追加 `amended:true`。只有最近一轮且未写账的失败回执可 amend；已通过、已写账、非最近一轮仍拒绝（`RECEIPT_ALREADY_SCORED`）。不传 `--amend` 时行为不变。
- **可选自动刷新 R1**：`score --refresh-r1` 在本轮 `passed=true` 时自动调用 `render.py --stage review` 刷新派生门禁 R1 与 QC 报告（未通过不刷新）。不传该选项时行为与旧版相同（只复算，不触碰报告）。
- **外部签核不应用来阻断作品复算**：`work/signoff.json` 记录的是“结论已回收/用户验收”等人工或自动验收事实，不是独立评审的评分项；评审回执的 issues 不应因“制作代理未用户亲签”重复开单。无人值守自动验收见 `gates.py` 的 `signer_kind=policy`（`by=policy:auto`），它明确不是用户本人签名。

### 3.1.2 帧级深检（G9）的片头/片尾淡变窗口

- 默认 PIL 渲染器无条件在片头 0.5 s 淡入、片尾 0.8 s 淡出，这会形成连续的亮度二阶差分；G9 的闪烁检测现已把这两个窗口并入转场窗口，按原符号一致度门槛降级为 warning（计入 `flicker` / `flicker_transition`），不修改 `FLICKER_THRESH`。窗口内的真实单帧闪也会被降级为 warning，报告会保留数值供复核。

### 3.1.3 自动评审与事实核查的编排契约（宿主 agent，无人工参与时）

`reviewloop.py` / `factcheck.py` 本身不调用模型，也不替代独立评审；无人工参与时由运行它们的宿主 agent（例如 OpenCode 的 subagent 工具）自动派发**干净上下文、非制作者**的评审员/事实核查员。推荐固定流程与上限：

1. `python make.py auto --unattended --brief "..."`：问诊按推荐值、首个候选自动确认、全量 QA；QA 成功后以 `policy:auto` 签 `style/stills/release`（不签 facts/review），并自动生成 `work/FACTS-AUTO.md`（事实草表）与 `work/review/PACKET.md` 第 1 轮模板。
2. **事实核查**：派一个只读 `work/FACTS-AUTO.md`、`film.json` 与来源（`SOURCES.md`/README/CHANGELOG 等）的事实核查 subagent，让它对每条 claim 写 `work/factcheck.review.json`（schema 1：`reviewer` 写核查者名、`filmSha256` 照抄草表、`decisions` 每条 `{id, verdict: verified|unverified, evidence}`）。随后运行 `python factcheck.py finalize --work work --json`：只有全部 claim 为 verified、来源与 film 自 draft 后未变、且带有 evidence（机器未命中出处时必须写），才写 `FACTS.md` 并以 `signer_kind=agent`、`by=<reviewer>` 签 facts；任一未核实返回 exit 2 且不签，报告如实记 facts 未通过。**不要用 `policy:auto` 签 facts，也不要手填 `by=user`。**
3. **独立评审**：`reviewloop.py prepare --work work` 发放新轮次后，派一个干净上下文的评审 subagent 只读审阅包与列明文件，填 `REVIEW.json` 的 `dimensions/issues/claimed`（保留 `loop`，不改 `carried` 项）；评审员先跑 `reviewloop.py check --work work --json`，未过不得 `score`。制作主 agent 不得替评审员填回执。
4. **评分与 R1**：由编排器运行 `python reviewloop.py score --work work --refresh-r1 --json`。通过时该命令自动刷新 R1/QC；若 `passed=false` 且阻断项 > 0，只修阻断项后重新 `render --stage review`、`reviewloop.py prepare`、派新的干净评审员。`RESOLVED` 只能下轮 `VERIFIED`；未写账的失败回执可用 `score --amend` 纠错，通过或已写账的不得 amend。
5. **自动修订轮数上限（推荐硬上限）**：自动修订 + 重评最多 **3 轮**；同一阻断项最多 2 次自动返修。超过上限仍未通过（`passed=false` 或仍有开放阻断），停止自动循环，在报告列出阻断编号、评审证据与已做改动交用户决定——不得自动把阻断改 VERIFIED、不得调低阈值。MINOR 只入台账，不触发返修轮次。
6. **收口**：评审通过后由 lead/编排器如实签 `--stage accept --gate review --by <代理名> --signer-kind agent`（签名只表示结论已回收）；所有证据齐全后 `python seal.py --work work --out out --dest <外部快照目录>` 冻结 `FINAL.json`/`FINAL-REPORT.md` 并 `--verify`。`FINAL.json.userReleaseSignoff` 只有 release 由 `by=user` 且 `signerKind=user` 签署时才为真；自动验收路径为 false，这是如实记录而非失败。
7. **听感/真机等无法验证项**：评审员只可标 `null` 或写“无法验证”，它们保持为已知限制；自动流程不能据此伪造通过。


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
- **2026-12-24 修复（多轮审片复盘）**：① `_normalize_qc_report` 对自动结论统一归一化并豁免 R1 fail→pass 的回声，评审通过后刷新 `--stage review` 不再触发 `QC_REPORT_CHANGED`；② 调用方显式传 `--revisions '{owner: 当前版本}'` 时，`RESOLVED→RESOLVED` 可把 revision 刷新到当前版本、`RESOLVED→VERIFIED` 可绑到当前版本（不再要求先重开 OPEN），无当前版本证据的 VERIFIED 仍报 `VERIFY_BEFORE_FIX`；③ review 闸语义是“结论已回收”不是“评审通过”，模板与 `status` 的唯一阻断提示已写明；④ `status` 的 stale 提示区分仅 QC 摘要变化与门禁结论变化。
- Windows 下 JSON 输出用 UTF-8；重定向/管道时脚本会切 stdout/stderr 编码（与仓库其它脚本同口径）；终端显示乱码时加 `-X utf8`。路径用 `os.path.join` 与正斜杠输出。
- Python 3.9 语法（用 `from __future__ import annotations`，未用 3.10+ 语法）。

## 8.5 签核与闭环终态（防自伤 stale，2026-12-30 课程线实测）

签核（accept）会写 gates.json 的 `signoff` 行并刷新 QC 报告文本——而当前回执绑定里的
`gatesStateSha256` / `qcReportSha256` 恰好哈希这些内容。顺序没排好会让刚通过的回执
立刻 `GATES_STATE_CHANGED` / `QC_REPORT_CHANGED` stale。两条被实测验证的纪律：

- **收口序**：完整 QA → `--stage review` 发包 → `prepare` 发模板 → 独立评审填回执 →
  `score` → **accept 五闸** → `status` 终态核对。签核放在 score 之后（与 §3.1.3 第 4/6 步一致）。
  如果先签了核再评分，QC 报告的 G2 静帧目检行会从 skipped 翻 pass → 回执过期。
- **已 stale 的正规收口（不重评、不改分数）**：status 显示 `state=stale`、codes 只有
  `QC_REPORT_CHANGED`（且 contentHash 没变、gates 结论没变，纯签核回声）时——
  `prepare --reset-loop` 重发绑定**终态**的模板 → 把旧轮已评回执 body 原样回填
  （dimensions/issues/claimed/threeQuestions/budget/unverified 逐字不动；`loop` 块用新模板的）→
  `score` 复算 → `status` 应见 `scored-pass / matches=True / verifiedAfterMutation=True`。
  回填只是把同一份独立结论绑到新发放记录上，不是制作方自证：评审内容一个字节没改；
  旧模板/旧回执会归档到 `history/`，审计链完整。
- **封装脚本的 `score --refresh-r1` 陷阱**：refresh 内部用**裸默认参数**重跑
  `render.py --stage review`（不带 `--scenes/--script/--layout/--platform`）。项目线这些参数
  是硬口径（见课程 DELIVERY_SOP 的 1-02 教训：漏 `--scenes` 会把内容指纹和账本整体打翻）。
  所以**封装层默认不要开 refresh_r1**；需要刷新 R1 时显式跑带全参数的 `--stage review`
  再按上一条回填。同理，reviewloop 的 `film` 路径要与发放时同源（默认解析
  `<root>/film.json`，派生剧本在 `work/` 下时封装必须显式传，否则 `_mutation_state`
  与 prepare 算出的不是同一文件 → 假报 `INPUTS_CHANGED_AFTER_REVIEW`）。
- **内容真变了就全部重来**：改过剧本/场景/设计（contentHash 变）后旧结论一律作废——重跑 QA →
  review → prepare → **派新的干净评审员**（或原样回收其书面结论到新轮次，若评审员本人复核确认
  改动不影响其结论），再 score → accept。不要复用旧轮 VERIFIED 状态跳步。

## 9. `schemas/review.schema.json`

draft-07（http 方言）；`examples` 内含模板态与最小已填回执两个用例（后者 `claimed.weighted_score=87.41` 与 reviewscore 复算一致）。schema 只写结构硬约束与字段说明，加权/阈值/自证一致性/台账迁移仍分别以 `reviewscore.py` 与 `reviewloop.py` 为准。

口径（与执行器一致）：`definitions.dimension.required` 只有 `evidence`；**`score` 可省略**（等价于 `null`/未评，执行器记入 `skipped_dimensions`；全维未评或核心维 `story`/`visual` 未评仍报错）。`issues[].id` 必须是非空字符串——缺 id / 空白 / 非字符串时 `reviewscore` 报 `ISSUE_ID_REQUIRED:issues[i]` 且 `ok=false`，不再用 `issues[i]` 兜底放行。

---

## 10. 2026-12 新增：审片真实性 / 定位式反馈 / 人工覆盖层 / 失鲜与缓存 / 评分台账（P0-6、P1-1、P1-2、P1-10）

> 全部为**只增字段/可选开关**：旧回执、旧 SCORE、旧 prompt 模板与既有测试口径不变；新增硬判据默认 advisory，只有显式 `--strict-claims` / `--enforce-budget` / `--pairwise` / 回执 `loop.claimPolicy=strict` / `budget.enforce=true` 才升级为阻断码。

### 10.1 采帧与证据（reviewkit.py / evidencepack.py / reviewpacket.py）

- `reviewkit.review_marks` 追加 `beats[]`（每段起点后 0.3s 的 beat 帧）与 `seams[]`（相邻场景切点 ±0.2/±0.1/0s 的接缝条）；`marks[]` 与 `expect_frames` 旧口径不变。纯函数：`beat_frame_for_scene`、`beat_marks`、`seam_times_for_cut`、`seam_marks`。
- 手机宽缩略图：`reviewkit.phone_thumbnail(src, dst=None, width=360)`、`phone_sheet(images, out, width=360, cols=4)`；参考 vs 输出对照表：`reviewkit.compare_sheet(pairs, out, width=480)`（pairs 为 `(ref, out)` 或 `{reference, output}`）。
- FAIL 抽帧：`reviewkit.fail_frame_plan(issues, timeline)`（未验证的阻断项 → 有界/去重的秒点）与 `extract_fail_frames(mp4, plan, outdir)`；`reviewloop.score` 在未通过时自动抽到 `work/review/_failframes/` 并记录 `failFrames{dir,attempted,extracted,failed,skipped}`（假片/缺 ffmpeg 如实 skipped，不伪造帧）。
- `evidencepack` 每张验收帧的 `scenes[].marks[]` / `scenes[].frames[]` / `scenes[].beat` / `visual.seams.cuts[].frames[]` 追加 `sha256`、`bytes`、`generation`；快照追加 `generation`、`protocolVersion`、`ruleVersion`、`evaluatorVersion`、`protocol{...}`、`issues[]`、`locators[]`、`overrides`、`degradations`、`reviewManifest`；`visual` 追加 `generation`、`beats{expected,found}`、`seams{expected,found,cuts[]}`、`manifest{present,valid,count,generation,mismatches[]}`。
- `evidencepack` 支持 `<review>/MANIFEST.json`（files 的 sha256+size 三种写法）：存在即对账（不匹配记 `EVIDENCE_MANIFEST_MISMATCH`，ready=false）；缺失是旧流程正常态。
- 定位式查询：`evidencepack.py query --work work --frame <帧号|文件名> | --object <objectId> | --bbox x0,y0,x1,y1 | --source-ref <ref> [--crop-dir DIR] --json`（可组合；新增 `--scene/--at` 之外的定位维度）。返回 `issues[]`/`locators[]`/`context{comments,locators,evidence,mark,cut,crop,sceneId}`；`--crop-dir` 时用 `evidencepack.crop_region(src, bbox, out, zoom=2.0)`（PIL）裁切放大指认区域到该目录（只读原图）。无匹配 → `QUERY_NO_MATCH`（exit 1）。
- `work/issues.json`、`work/overrides.json`、`work/degradations.json`、`review/MANIFEST.json` 作为**可选上下文源**进 `sources`（带 `optional:true`），只索引/查询，不进证据指纹与 stale 判定（否则评分写台账会让证据立刻过期）。
- `reviewpacket`：`DEFAULT_BUDGET = {visualRounds:3, audioSegments:6, rerenders:2, exports:1}`；`budget_block(limits, used, enforce)`；`THREE_QUESTIONS`（runs/quality/after_edits）；`unverified_items()`；`normalize_evidence()`。`packet_manifest(..., budget_limit=None, unverified=None, evidence=None, reference_compare=None, frame_hashes=None)` 追加 `protocolVersion/ruleVersion/budget/unverified/threeQuestions/evidence/evidenceGeneration/referenceCompare`；`REVIEW_GROUPS` 的 Q 组追加 Q4/Q5（7 组、24 项，仍 ≥22）；`packet_markdown` 增加预算表、未验证项、三问、参考对照表。
- `reviewbrief`：`BRIEF_BUDGET_BLOCK`、`BRIEF_UNVERIFIED_BLOCK`、`RULE_VERSION`；`brief_markdown(manifest)` 追加预算/未验证/规则版本段（旧调用兼容）。

### 10.2 reviewloop.py 扩展（全部可选）

```text
prepare --work work [--budget-limits '{"visualRounds":3,"audioSegments":6,"rerenders":2,"exports":1}'] [--json]
score   --work work [--strict-claims] [--enforce-budget] [--pairwise] [--revisions JSON] [--refresh-r1] [--amend] [--json]
check   --work work [--strict-claims] [--json]
```

- **模板追加**：`ruleVersion`、`evaluatorVersion`、`loop.claimPolicy`（默认 `advisory`）、`unverified: []`、`threeQuestions{runs/quality/after_edits}`、`budget{limits,used,remaining,over,exhausted,enforce,ok,policy}`。
- **绑定追加**（`loop.binding` / 发放记录 / SCORE.binding）：`mutationSha256`（film.json/timeline.json/design.json/overrides.json/_source.json 的指纹）、`evidenceGeneration`（证据代次）。不一致 → `INPUTS_CHANGED_AFTER_REVIEW` / `EVIDENCE_GENERATION_CHANGED`（stale=true，旧回执不能结项）；`status`/`SCORE` 给出 `verifiedAfterMutation`（True 才表示评审后材料未被改动）。旧发放记录缺这些键时跳过比对（兼容）。
- **预算**：`used.visualRounds` 至少为已评轮数；超限默认 `warnings: REVIEW_BUDGET_OVER:<keys>`；`--enforce-budget` 或回执 `budget.enforce=true` 才追加阻断码 `REVIEW_BUDGET_EXCEEDED`。
- **未验证维度**：`dimensions` 写 null 并按 `prepare` 模板填 `unverified[]`；显式 `unverified` 非空 → `REVIEW_UNVERIFIED_DIMENSIONS`（不放行；未验证维度不得计为通过）；`reviewscore` 对“既 unverified 又打数字分”的维度报 `UNVERIFIED_DIMENSION_SCORED:<dim>`（error）。
- **三问分开判**：`threeQuestions` 中任意一问 `verdict` 为 `FAIL/no/false` → `REVIEW_THREE_QUESTIONS_FAIL`。
- **评审声称核验**（默认 advisory，`--strict-claims` / `loop.claimPolicy=strict` 才升级为阻断码）：每条打分证据需含帧号/时间码/帧文件名锚点（缺 → `CLAIM_ANCHOR_MISSING`）；引号内引用上屏文字需在 film/timeline/design/overrides/tts/sub/PACKET 文本里**至少命中 2 次**（否则 `REVIEW_CLAIM_QUOTE_UNVERIFIED`）；回执可填 `observedDuration`（或 `duration`/`claimedDuration`），与 ffprobe 成片时长（缺则 packet.duration / timeline.total）偏差 ≤3.0s（超差 `CLAIM_DURATION_MISMATCH`，缺 `CLAIM_DURATION_MISSING`）。结果写 `claimChecks{anchorsMissing,quotes[],duration{expected,source,claimed,tolerance,status,ok,delta},strict,policy}`。
- **pairwise**（默认 off）：回执可带 `pairwise{candidate,baseline,raters:[{order:'AB',preference:'A'},{order:'BA',preference:'A'}]}`；`--pairwise` 要求两次换位评审顺序为 AB/BA 且选中同一非 TIE 候选才采纳（否则 `PAIRWISE_MISSING` / `PAIRWISE_NOT_AGREED` / `PAIRWISE_BUDGET_EXCEEDED`，上限 2 次）。结果写 `pairwise{requested,agree,adopted,orders,preferences,reason,budgetOk,used,limit}`。
- **JSON schema 校验**：回执先经 `schemas/review.schema.json`（jsonschema 惰性导入；缺则内置结构校验）；不合格第 1 次只记 `schemaValidation.status=retryable`（`REVIEW_SCHEMA_INVALID`，不归档、不消耗轮次、可改后重试 1 次），第 2 次记 `status=invalid` 并归档、不写台账。`SCORE.json`/`history` 追加 `ruleVersion`、`evaluatorVersion`、`verifiedAfterMutation`、`budgetOver`、`evidenceGeneration`。
- **问题台账**：`score` 把 `bundle.contentHash` 传给 `issueledger.carry_forward(..., content_hash=...)`，问题行绑定 `contentHash`，内容变且本轮未重新结论（`reconfirm:true` 或推进到 RESOLVED/VERIFIED）时自动 `stale=true, staleReason=content_changed`；`issues` 可带 `locator{sceneId,frame,at,objectId,bbox,sourceRef,expectedChange}` 与 `root_cause_id` 原样进台账。

### 10.3 issueledger.py / reviewscore.py（P1-1、P1-10）

- `issueledger` 行结构追加可选字段 `locator`、`contentHash`、`stale`、`staleReason`、`root_cause_id`（只在实际出现时写入，旧台账往返逐字段相等）。`carry_forward(prev, current, round_no, revisions, content_hash=None)` 返回追加 `stale: [ids]`。
- 工具函数：`normalize_locator(raw)`、`penalty_table(overrides=None)`、`penalty_for(sev, table)`、`dedupe_issues(issues, table=None)`、`penalty_summary(ledger, table=None)`；严重度扣分表 `PENALTY_TABLE = {CRITICAL:45, MAJOR:25, MINOR:5}`（五档刻度 `PENALTY_SCALE` 2/5/12/25/45）。
- `reviewscore.evaluate(payload, penalty_table=None)` 只增字段：`rule_version`、`evaluator_version`、`hard_gates{ok,errors,mismatches,blocking,blocking_issue_count,unverified_dimensions,gates_run}`、`quality{score,threshold,passed_by_score,severity_penalty,penalty_table,root_cause_groups,duplicates}`、`root_cause_groups[]`、`severity_penalty`、`penalty_table`、`unverified[]`、`unverified_dimensions[]`；`from_files` 增 `rule_version`/`evaluator_version`。旧 `passed`/`weighted_score`/`blocking` 口径不变；`root_cause_id` 缺省按 issue id 成组。

### 10.4 定位式修改与人工覆盖层（P1-1）

- `changekit.patch(project, eid, ops, locator=None, source='experiment')`：给了 `locator` 就限定作用域（`path/paths`、`sourceRef`（如 `film.json#/lines/0/text`）、`objectId`/`sceneId`（文档里 id 命中的对象）、`field/fields`）；越界 op 抛 ValueError（CLI ok=false），locator 解析不到同样拒绝。每次成功 patch 记入 `work/changes.json`（`id, at, target, path, op, old, new, source, experimentId, changeId, locator`），返回 `changeId/changeIds/scope`。`apply()` 把 baseline→candidate 的逐字段差异记入流水（source=agent）。
- 新增 `changekit.changes/diff/revert`（库函数 `list_changes`、`diff`、`revert(project, change_id, confirm=False)`、`record_changes`、`append_changes`）与 CLI `changes | diff | revert --change-id ID --confirm`：`revert` 要求目标当前值仍等于该变更写入的 new（否则 `conflict`），写前备份到 `work/changes-backup/`，回滚本身作为 `origin=revert` 记录追加；`make.py diff/revert` 可直接调这些库函数（lead 接线）。
- `overrides.py`（新脚本）：`work/overrides.json` 人工覆盖层。格式 `{schema:1, overrides:[{id,target:'design'|'film'|'scenes',path:'/json/pointer',value,note?,source?,at?,base?}]}`（兼容 `{design:{...}}` 简写）。优先级从低到高：缺省 < design.json/film.json（提案/重生成输出） < overrides 条目（同 path 列表后者胜；显式 changekit 实验仍属基础层，不越过 overrides）。纯函数：`load/normalize/apply_target/apply_to_design/apply_to_film/apply_to_scenes/cleanup/save/add/remove/hash_entries/fingerprint/check/apply_all`；no-op（值等于基础层）、路径不存在、base 过期的条目在 cleanup/save 时自动清理，条目删空自动删除文件；`fingerprint(project)` 返回 64 位覆盖层哈希（空覆盖为空串），供 lead 接入 `gates.content_hash` / `render` 的 design 加载与 `seal`；改动经 `save(record=True)` 以 `source=human` 记入 `work/changes.json`。CLI：`overrides.py --project . list|set --target design --path /visual/layout --value '"center"' [--note] [--base]|remove --id|check|apply|hash|clean [--json]`。
- `seal.py`：`SEAL_ITEMS` 可选收 `work/overrides.json`；`FINAL.json` 追加 `overrides{present,sha256,count,fingerprint}`、`review.ruleVersion/evaluatorVersion/verifiedAfterMutation`；`FINAL-REPORT.md` 列出人工覆盖层。

### 10.5 失鲜原因 / 降级账本 / 检查缓存（P1-2）

- `stagewatch`：`explain()` 每行追加 `stale_reasons[]`；`stale_reasons(work, ...)` 返回 `[{stage,kind,file,changed,invalidates,minimalStages,minimalRerun,soft,reason,segmentsHint?}]`；`MINIMAL_STAGES`/`invalidation_closure(stage)`/`minimal_rerun(stage)` 给出精确最小重做集；CLI 非 JSON 输出追加「失鲜原因 / 最小重做集 / 分段提示」。旧 `RERUN_HINT` / `STAGE_IO` / `manifest.json` 语义与 strict 判定不变。
- `degradations.py`（新脚本）：`work/degradations.json` 降级账本（`{schema:1, updatedAt, events:[{id,at,category,label,stage,code,message,source,fallback?,impact?,replaces?}]}`）。`record(work, category, message, stage='', code='', fallback=None, impact=None, source='', replaces=None, **extra)` 原子追加（上限 200，连续重复去重）；`load/summary/count/report_lines(work)`（给 QC 报告用）/`clear(work, confirm=True)`/`event_row`；CLI `--list | --record --category ... --message ... | --summary | --clear --confirm [--json]`。**不改变门禁三态**；lead 可把 `report_lines()` 写进 QC 报告/交付摘要。
- `checkcache.py`（新脚本）：昂贵检查结果缓存。`input_fingerprint(inputs)`（文件内容 sha256/参数规范化）、`tool_identity(name,version,extra)`、`cache_key(check_id, fingerprint, tool, params)`、`load_pass`、`save_pass`（**只保存 pass**；fail/skip/error 永不缓存）、`get_or_compute(work, check_id, fingerprint, compute, tool=None, params=None)`、`invalidate/clear/stats`；缓存目录 `work/.cache/checks/`（POSIX 0700/0600）；键=检查 id+输入指纹+工具身份+参数，任一变化即不命中。分段续渲：`plan_segment_reruns(n_segments, dirty_indices, merge_gap=1, max_group=4)` 合并相邻失效段、`estimate_rerun_cost(groups, startup_cost_s=0.8, per_segment_cost_s=3.0)`。CLI `--work work --status|--clear --confirm [--json]`。

### 10.6 critic.py（证据锚定 VLM + FAIL 收帧）

- `--vlm-cmd` 输出加 schema 校验（`cite` 必须命中候选；`margin/hierarchy/contrast/crowding` 为 0-10 数字；`worst` 非空；`verdict` ∈ PASS/FAIL；`framesSeen` 只能引用真实候选；`imageSha256` 若给出必须等于实际哈希；`durationS` 与期望时长偏差 >3s 或 `at` 越界判 invalid）；不合格重试 1 次后 `status=invalid`（`ok=false`，`attempts=2`）。`_run_vlm(cmd, paths, targets=None, expect_duration=None, attempts=2)` 仍兼容旧返回 `ok/items/error`。
- `--expect-duration`（缺省读 `work/timeline.json.total` 或 `review/packet.json.duration`）；payload 追加 `ruleVersion/evaluatorVersion/inputs[]/framesSeen[]/expectDuration/durationToleranceS/failScore/failFrames[]`。FAIL 候选（启发式 error、分数 < `--fail-score` 默认 60、VLM verdict=FAIL）复制到 `--failframes-dir`（默认 `<out 目录>/_failframes` 或 `work/_failframes`）。

### 10.7 接线清单（main 线程 / lead 负责）

1. `render.py st_review`：`packet_manifest(...)` 增加 `budget_limit`、`unverified`、`evidence=ev`（来自 `_EP.build`/query）、`reference_compare`、`frame_hashes`；抽 beat/seam 帧与 360px 手机缩略图（`RK.beat_marks`/`RK.seam_marks`/`RK.phone_thumbnail`/`RK.phone_sheet`），接缝帧命名需含 `_seam` 与 `%05.2fs`（如 `01_s1_seam_04.00s.png`）、beat 帧按 `%02d_<段id>_beat_%05.2fs.png`，供 `evidencepack._attach_frames` 识别；`body` 里的 `observedDuration/unverified/threeQuestions/budget` 透传给 `reviewloop.score`（当前 CLI 已支持 `--strict-claims/--enforce-budget/--pairwise`，`score()` 同步有同名关键字参数）。
2. `gates.py content_hash`：把 `overrides.fingerprint(work)` 拼进内容指纹（非空时），并在 `st_style`/`st_frames`/`propose confirm` 读取 design 后调用 `overrides.apply_to_design(design, overrides.load(work))`；`work/overrides.json` 改动即使签核/回执失效。
3. `render._qa_gates`/`st_qa`：昂贵检查用 `checkcache.get_or_compute` 包裹（只缓存 pass；把 `cached` 写进 gate detail）；`st_tts`/`st_frames`/`preflight` 的降级事件调 `degradations.record(work, ...)`；`gates.write_report` 用 `degradations.report_lines(work)` 追加降级段。
4. `render.py --segments/--only-stale`：可用 `checkcache.plan_segment_reruns(len(plan), stale_idx, merge_gap=1, max_group=4)` 生成批次并合并启动开销。
5. `make.py`：`diff` 子命令可同时输出 `changekit.diff(project)`（变更流水）；新增 `revert --change-id ID --confirm` 调 `changekit.revert`；`next` 可读取 `reviewloop.status` 新增字段 `verifiedAfterMutation`/`budget`。
6. 新测试入口：本收编版不分发上游的 `tools/wg_review_selftest.py`、`tools/reviewloop_selftest.py`、
   `tools/review_integration_selftest.py`、`tools/changekit_selftest.py`（仓库级回归工具）；
   新脚本 `overrides` / `degradations` / `checkcache` 随技能分发，行为由 `selfcheck` 覆盖。
