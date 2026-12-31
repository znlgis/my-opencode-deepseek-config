# 生成前剧本评审（scriptjudge.py）

> 生成前剧本评审：四维规则对抗，只出结论与改写建议。

> 适用：`<SKILL_DIR>/scripts/scriptjudge.py`（规则评审）与 `propose.py` 的可选预检。
> 定位：在 **propose 花钱采样设计之前**，对 `film.json` 的台词做一轮确定性的四维对抗评审——**只出结论与改写建议，绝不自动改稿、不替代门禁**。

## 0. 为什么需要它

`sublint.py` 管字幕可读性，`critic.py` 管成片审美，`filmcheck.py` 管字段契约——它们都在「剧本已定」或「成片已出」之后。
如果第一句是「大家好，今天给大家介绍……」，后面配音、渲染、QA 全跑完才发现开场没钩子，返工成本是整条片。
`scriptjudge.py` 把「台词层面能提前看出来的问题」前移到生成前：四维各守一件事，先批再给改写建议，由作者/人决定是否采纳（与 clipforge 的「生成前四评委」思路同源，规则为净室重写，不引入外部依赖、不联网）。

## 1. 四维与规则 id

| 维度 | 守什么 | 规则 id（稳定可判） |
|---|---|---|
| `rhythm` 节奏官 | 开场钩子（第一句是「死亡检查点」）、前 2 句窗口、句长与平均句长 | `opening_too_short` · `opening_no_hook` · `opening_window_too_long` · `line_too_long` · `line_too_short` · `avg_line_long` · `many_long_lines` |
| `colloquial` 口语官 | 寒暄/预告套话（一票否决档）、书面连接词堆叠、提纲腔 | `greeting_dajiahao` · `intro_today_introduce` · `subscribe_please` · `template_phrase` · `template_phrase_many` · `outline_connectors` |
| `freshness` 新鲜度官 | 时效锚点（最近/今年/年份）、绝对化断言、数字断言 | `time_recent` · `time_year` · `claim_superlative` · `claim_stat` · `freshness_dated` |
| `structure` 结构官 | 句数上下限、首句 hook / 末句 outro、重复句、章节缺失、字幕长度、片名复述 | `too_few_lines` · `too_many_lines` · `first_not_hook` · `last_not_outro` · `unknown_kind` · `duplicate_line` · `chapter_missing` · `sub_too_long` · `title_echo_opening` |

严重度：`high`（寒暄/预告套话，或非首尾句的套话）→ 该维度 `fail`；`medium` / `low` / `info` 依次降档。
汇总：`verdict` 有 `high` 为 `fail`，有 `medium` 为 `warn`，否则 `pass`；`score = max(0, 100 - 25*high - 10*medium - 3*low)` **只作排序参考，不作硬门禁**；`confidence` 为各 finding 置信度均值（无 finding 为 0.95）。
每条 finding 带 `dimension / rule_id / severity / line_id / line_no / message / suggestion / evidence / confidence`；`rewrite_suggestions[]` 带 `line_id / dimension / action / before / after_hint`（只给改写方向，不生成替换稿）。

## 2. 阈值（与脚本 `THRESHOLDS` 同源，改动请同批改两处）

| 键 | 默认 | 含义 |
|---|---|---|
| `min_lines` / `max_lines` | 3 / 40 | 句数过少（缺展开）/ 过多（信息过载或该拆系列） |
| `opening_min_chars` / `opening_max_chars` | 8 / 42 | 第一句可见字数下限/参考上限 |
| `long_line_chars` / `short_line_chars` | 46 / 6 | 单句过长（口播赶、字幕折行）/ 过短（节奏散，hook/outro 豁免） |
| `sub_max_chars_horizontal` / `sub_max_chars_portrait` | 24 / 14 | 字幕可见字数上限提示（横屏 / 竖屏，按 film.video 判断） |
| `open_hook_window` | 2 | 开场窗口句数（前 2 句合计 >70 可见字判拖沓） |
| `template_phrase_medium_at` | 2 | 全文书面/演讲腔短语命中 ≥2 处升 medium |
| `freshness_medium_at` | 2 | 时效表述命中 ≥2 句升 medium |

## 3. 用法与退出码

```bash
python scriptjudge.py --script film.json
python scriptjudge.py --script film.json --json
python scriptjudge.py --script film.json --json --out work/script-judge.json
python scriptjudge.py --script film.json --strict          # 有 high 级发现时退出码 1（可选）
python scriptjudge.py --selftest
```

- 退出码：`0` 完成评审（默认只建议）；`1` `--strict` 且有 high 级发现；`2` 输入错误（缺/坏 `film.json`、无 `lines`、`--llm-record` 不合法）。
- `--json` 时 stdout 仅输出一个 JSON；`--out` 额外落盘（原子写：临时文件 + `os.replace`），**绝不写回 `film.json`**，结果里 `applied` 恒为 `false`。
- 输入不合法时 `--json` 输出 `{"ok": false, "error": "script_missing|script_invalid_json|...", "message": ...}`。
- 确定性：同输入两次运行结果逐字节一致（无随机、无时间戳、无网络）。

## 4. 与 propose.py 的集成（默认关闭、默认 advisory）

```bash
python propose.py --work work --script film.json --brief "..." --script-judge            # 评审 + 写 work/script-judge.json，advisory 不阻断
python propose.py --work work --script film.json --brief "..." --script-judge-strict     # 有 high 级发现时退出码 1，不写提案
python propose.py --work work --script film.json --brief "..." --script-judge --script-judge-llm-record work/llm-review.json
```

- **不加 `--script-judge` / `--script-judge-llm-record` 时 propose 行为与以前完全一致**（不跑评审、不写文件、payload 不变）。
- 开启时：评审在采样设计之前执行；结果写 `work/script-judge.json`（`kind="script-judge"`），并在 `work/proposal.json` 的 `scriptJudge` 字段留痕；**不参与 `designHash` / `scriptHash`**，不改变候选/确认流程。
- `--script-judge-strict` 是唯一阻断开关（`verdict=fail` 才退出 1，并在 stderr 说明修法）；`--revise` 同样透传这三个参数。
- **可选 LLM 记录契约（`--llm-record` / `--script-judge-llm-record`）**：只接受离线 JSON 文件，结构 `{"schema": 1, "model": "<模型名>", "at": "<时间>", "findings": [{"dimension": "rhythm|colloquial|freshness|structure", "severity": "high|medium|low|info", "rule_id": "...", "line_id": "...", "line_no": 1, "message": "...", "suggestion": "..."}], "note": "..."}`。脚本**不调用任何模型/网络**；记录并入 `result.llm`（`advisory: true`，finding 标 `source="llm"`），**不替代规则结论、不作为门禁依据**；schema/必填不全退出码 2（`llm_record_invalid`）。如未来用 `llmroute.py` 调模型，落盘记录后可经此入口并入。

## 5. 边界与已知限制

- 这是**启发式规则评审**，不是语义理解：「为什么/其实/被忽略」等钩子信号词表有限；识别不了的表达会漏报（`opening_no_hook` 只是 low 提示）。
- 正则会误伤引用/反讽（如引用别人的套话做反例）；finding 是建议，最终由作者判断。
- 不检查事实真伪与素材授权：数字/绝对化只提醒「需可追溯来源」，来源核查仍由 `factcheck.py` 与授权台账负责。
- 不跨集去重（合集去重由 series S5 的 `duplicate_line_max` / `opening_similarity_max` 负责）；本脚本只看单份剧本。
- 不改稿：`applied` 永远 `false`；要改请作者按 `rewrite_suggestions` 手动改，或显式走 `changekit.py` 的受控实验流程。
- **行为评测答案键不在本收编版**：上游的行为评测（答案键）文档 `docs/EVAL.md` 与 `references/evals.md` 不随本收编版分发。

## 6. 自测

```bash
python scriptjudge.py --selftest                # 17 项规则/CLI/LLM 记录契约
```

## 7. 仓库级回归与故障注入（不分发）

本收编版不分发上游的仓库回归工具 `tools/script_judge_selftest.py`（模块自检 + propose 集成的 5 项用例）
与 `tools/fault_inject.py`（对 G7/G8/G9/G11/G13/G14/G15 注入合成故障、断言目标门禁必须 fail）。
可用性判据以 `selfcheck` 为准：其中一条用例覆盖 scriptjudge 的 advisory/不改稿与四维契约。

