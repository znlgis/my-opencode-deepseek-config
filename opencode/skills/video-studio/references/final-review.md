# 独立终检（final review）

> 制作者对自己的产出有确认偏差。所有自查（selfcheck / 门禁 / 签核）都在同一个上下文里完成，
> 最容易漏的恰恰是「我以为我做了」的那部分。独立终检就是把评审这件事**外包给一个不参与制作、
> 看不到辩解的人**——通常是一个干净上下文的 subagent。

## 一、谁评、评什么

- **评审者**：干净上下文。不读制作过程、不看修改历史、不接收"我们原本想…"这类说明。
- **评审对象**：`work/review/` 整个目录 + 成片 MP4。评审者只看这些。
- **评审输入**（都已在包里，或按包里的路径去取）：
  - `work/review/PACKET.md`：这一版是什么 + 门禁现状 + 逐条清单 + 输出格式；
  - `work/review/frames/`：每段 enter / settle 各一张（帧号来自 `timeline.review`，不是随手抽的）；
  - `work/review/_sheet.png`：联系表，一眼看完全片节奏；
  - `out/QC-REPORT.md`：机器生成的交付凭据（响度、真峰、锐度比、门禁矩阵）；
  - `work/gates.json`：门禁原始条目（`skipped` 必须逐条说明为什么没跑）；
  - 项目侧输入：`FACTS.md`（数字出处）、`film.json`、素材清单的许可字段。

包里没有的输入，**评审判「无法验证」，不许自己猜制作基准**。

## 二、怎么出包

```bash
python <SKILL_DIR>/scripts/render.py --script film.json --work work --out out/film.mp4 --stage review
```

- 只读成片与账本：不重渲、不改任何既有产物，可以随时重跑；
- 成片不存在直接报错（不降级重渲——评审必须对着交付的那一版）；
- 帧抽失败逐条列出，缺证据的段在 R1 门禁里记 fail。

## 二·五、派评审：用 REVIEWER-BRIEF.md，别让它逐张看 40 帧

`--stage review` 还会产出 `work/review/REVIEWER-BRIEF.md`——那是**给派评审的人**看的操作单：
范围（联系表 + 4 张关键帧，不是 40 张）、必须回答的 5 问、输出格式、15 分钟时限。
把 `PACKET.md` 和它一起发给评审者，只给它 `work/review/` 这一个目录。

为什么要有这一份（实测）：

| 派法 | 结果 |
| --- | --- |
| 让它逐张看完 40 张验收帧 | 45 分钟零输出，被迫中断 |
| 收敛成「联系表 + 4 张关键帧 + 5 问 + 15 分钟」 | 15 分钟给出完整结论（含 2 条阻断项） |

评审要的是**证据够用的判断**，不是把所有像素看一遍。超时就先交结论，没看的项写进
「无法验证」——比拖着不返回有用。

## 二·六、评审结论必须落成签核（`--gate review`）

生成评审包 ≠ 评审发生过。v3.1.0 起独立终检结论是一道**人工签核闸**：

```bash
python <SKILL_DIR>/scripts/render.py --script film.json --work work --out out/film.mp4 \
  --stage accept --gate review --by <谁> --note "几条阻断项 / 每条怎么处置"
```

- 签核要求 `work/review/PACKET.md` 真的存在（证据不在就拒绝签）；
- `--by` 必须显式署名（不再缺省成 `user`）：用户本人确认写 `--by user`；制作代理写 `--by lead`（自动记 `signer_kind=agent`）；无人值守自动验收写 `--signer-kind policy --by policy:auto --basis <推荐值依据>`，绝不冒充用户；
- 签核绑内容指纹：改了剧本 / `scenes.py` / 设计，旧签核自动失效，**改完必须重评再签**；
- `GATE_ORDER` 变成 `style → stills → facts → review → release`，
  `--strict-gates` 下五道闸缺一不可。

> 评审包里「门禁现状」那一节是**生成本包那一刻**的快照，不是现状。签核或重跑 qa 之后它
> 就过期了——以 `out/QC-REPORT.md` 为准，必要时重跑 `--stage qa` 并重新生成评审包。

## 三、评审者的输出格式（必须照抄）

```text
结论：通过 / 不通过（二选一，不许写「基本可以」）
阻断项（必须修的）：
  - [R3] 第 4 段落定只停了 0.4s · 证据 work/review/frames/03_l04_settle_0.00s.png
建议项（可改可不改的）：
  - [V3] 全片 5 个色相，超出 4 个的上限，但主色只有两种，建议确认是否接受
无法验证的项：
  - [D1] FACTS.md 不存在，上屏数字的出处无法核对
```

- 每条 `✓ / ✗ / 无法验证` 都要落到**帧号或文件名**；
- **不许**写「整体感觉不错」「画面很有质感」这类没有证据的话；
- **不许**把没查的写成通过（`skipped` 门禁 = 没查）；
- 与制作方给的理由冲突时，报告冲突本身，不替制作方挑一个当真相。

## 四、清单从哪来

清单不写死在本文件里，由 `scripts/reviewpacket.py` 的 `REVIEW_GROUPS` 生成，分七组：

| 组 | 主题 | 典型条目 |
|---|---|---|
| P | 产品与叙事 | 信息讲清楚了吗、有没有说两遍、有没有夸大 |
| B | 分镜与时长 | 每句都有画面、落定是否留得住、有没有太赶 |
| V | 视觉 | 是否符合 design.json、字幕安全区、色相数、白闪/空窗 |
| S | 声音 | 配乐盖人声、音效钉帧、该响的地方、响度真峰 |
| D | 数据与素材安全 | 数字出处、敏感信息、素材许可 |
| A | 音画同步 | cues 与画面对拍、音轨偏移是否实测过 |
| Q | 交付与可复现 | skipped 是否解释、签核是否仍有效、重跑命令 |

为什么放在代码里：**清单最容易腐化的方式是越改越短，而没人发现**。
写成函数后 `selfcheck` 可以直接断言「组数 = 7、条目数 ≥ 22」，删条目会立刻红。

## 五、评审之后

1. 阻断项逐条修，再重出评审包（`--stage review` 幂等，帧会按新帧号重抽）；
2. 修完之后**必须重跑一遍评审**——改了画面不重评，等于拿旧结论交付新片；
3. 评审结论与 QC-REPORT 一起交付；`--stage accept --gate release` 是人工签核，和独立评审是两道闸，不能互相替代。

## 六、和签核的区别

| | 独立终检（本文件） | 人工签核（`--stage accept`） |
|---|---|---|
| 谁做 | 干净上下文评审者 | 用户/交付负责人 |
| 看什么 | 成片 + 逐镜帧 + 门禁 + 清单 | 一遍成片 + 报告 |
| 绑什么 | 内容指纹（review 包） | 内容指纹（signoff.json，改了内容自动失效） |
| 不能替代 | 人工签核（要人负责） | 独立评审（要独立视角） |

## 七、合集（系列）的独立终检

多集系列除逐集评审外还有**系列级评审包**：`python series.py verify --strict --full-qa --review` 生成 `series/review/{PACKET.md,packet.json,frames/,_sheet.png}`，覆盖 X1–X10（风格身份、声音身份、节奏统一、有变化不过界、开场/收尾与下集预告、跨集去重、单集质量、每集画面亲眼看、发布物料一致、可复现与指纹）及逐集画面项。`--full-qa` 默认生成评审包（`--no-review` 可关）；验收未通过也会生成，供评审对照。

- **生成包 ≠ 评审完成**：评审者应是未参与制作的干净上下文，只读 `series/review/` 与其中引用的证据，逐条写「✓ / ✗ / 无法验证」并附证据（集 id + 帧文件名 / 报告行 / 实测数值），回执写入 `series/review/REVIEW.md`；格式见 PACKET 第五节。
- 评审帧优先复用 `work/review/frames` 或 `work/stills`，其次 ffmpeg 从成片抽 3 帧；本机无 ffmpeg 且无既有帧时记 `framesMissing`，PACKET 标「无抽帧→无法验证」，**不会伪造抽帧**。
- 单集独立终检（`--stage review` + `--stage accept --gate review`）与系列评审包各自独立；系列 `verify` 通过只代表机器门禁通过，不能替代干净上下文评审。完整规则与清单见 [series.md](series.md) §8。

---

## 八、2026-12 增补：证据真实性、预算与定位式反馈（P0-6 / P1-1）

- **采帧更全**：除每段 enter/settle，可加 `beat` 帧（场景起点后 0.3s，`reviewkit.beat_marks`）、切点接缝条（相邻场景 cut ±0.2/±0.1/0s，`reviewkit.seam_marks`）与 360px 手机宽缩略图（`reviewkit.phone_thumbnail` / `phone_sheet`）；旧两帧口径与 `reviewFrameCount` 不变。
- **旧图不得审新内容**：`EVIDENCE.json` 每张帧有 `sha256` 与 `generation`（代次）；`packet.json` 附证据代次与帧哈希；`reviewloop` 把 `mutationSha256`（film/timeline/design/overrides/_source）与 `evidenceGeneration` 写进回执绑定；评分/状态不一致 → `INPUTS_CHANGED_AFTER_REVIEW` / `EVIDENCE_GENERATION_CHANGED`，SCORE 与 status 的 `verifiedAfterMutation=false`（改过内容后旧评审结论不能结项，必须重新 prepare + 独立评审）。
- **审片预算**：默认 `visualRounds≤3 / audioSegments≤6 / rerenders≤2 / exports≤1`（`reviewpacket.DEFAULT_BUDGET`）。PACKET/REVIEWER-BRIEF 都会写预算块；超限只警告，显式 `score --enforce-budget` 或回执 `budget.enforce=true` 才阻断（`REVIEW_BUDGET_EXCEEDED`）。
- **未验证项**：看不到/缺证据的维度在回执 `dimensions` 写 `score:null`，并在 `unverified[]` 写 `{dimension, reason}`；未验证维度不得打数字分（`UNVERIFIED_DIMENSION_SCORED`），显式 `unverified` 非空时本轮不放行（`REVIEW_UNVERIFIED_DIMENSIONS`）；`skipped ≠ 通过`。
- **三问分开答**：`threeQuestions` 分 `runs`（工程能跑通）/ `quality`（视觉质量）/ `after_edits`（改完后仍正确），任一判 `FAIL` → `REVIEW_THREE_QUESTIONS_FAIL`。
- **声称可核验**：每条打分证据需带帧号/时间码/帧文件名锚点；引号引用的上屏文字须在 film/timeline/design/overrides/tts/sub/PACKET 原文命中 ≥2 次；可填 `observedDuration`，与 ffprobe 成片时长（缺则 packet/timeline）偏差 ≤3s。默认只警告（`claimChecks` 字段可见），`--strict-claims` 或回执 `loop.claimPolicy=strict` 才升级为阻断码。
- **JSON schema**：回执先过 `schemas/review.schema.json`（jsonschema 惰性导入）；不合格第 1 次不消耗轮次（`schemaValidation.status=retryable`），第 2 次记 `invalid` 并归档、不写台账。
- **FAIL 自动抽帧**：评分未通过时，按未验证阻断问题的 locator（`at/frame/sceneId`）或 evidence 里的秒/时间码/帧文件名抽帧到 `work/review/_failframes/`（`failFrames` 字段；假片/缺 ffmpeg 如实 skipped/failed）；对应 `critic.py --failframes-dir` 把低分/VLM FAIL 候选图收进 `_failframes`。
- **pairwise（可选）**：回执 `pairwise{candidate,baseline,raters:[{order:'AB',preference},{order:'BA',preference}]}`，`score --pairwise` 要求 AB/BA 换位双跑且选中同一非 TIE 候选才采纳（`PAIRWISE_NOT_AGREED` / `PAIRWISE_MISSING`）；默认关闭。
- **定位式反馈**：问题带 `locator{sceneId,frame,at,objectId,bbox,sourceRef,expectedChange}` 写入 `work/issues.json`；用 `evidencepack.py query --work work --frame|--object|--bbox|--source-ref [--crop-dir DIR] --json` 按帧/对象/区域/源码定位取评论上下文与局部放大图（PIL）；`changekit patch --locator` 只允许改被指认对象/字段，每次改动记入 `work/changes.json`（`changekit changes/diff/revert --change-id ID --confirm`）。
- **人工覆盖层**：`work/overrides.json` 由 `overrides.py` 管理，优先级 design.json < overrides 条目（列表后者胜）；空覆盖/失效项自动清理，条目删空自动删文件；覆盖层指纹进签核/内容指纹；`seal` 快照会收 `work/overrides.json` 并在 `FINAL.json.overrides` 留证。
- **降级账本**：`degradations.py --work work --record --category tts_retry --message "..."` 写入 `work/degradations.json`；`--list` / `--summary` 只读；不改门禁三态但应在 QC 报告暴露。
