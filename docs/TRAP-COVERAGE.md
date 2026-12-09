# 陷阱到检查的覆盖表

由 `node scripts/falsify-validate.js --report --write` 生成；源数据是
`scripts/trap-coverage.json`。`manual` 项不是通过：它有可复现命令与预期输出，
但没有自动证伪；`auto` 项由 `--run` 注入 mutant 并要求 validator 非 0 退出。

| # | 处置 | 检查 | 证据 |
| --- | --- | --- | --- |
| 1 | auto | `thinking` / `temperature` 写在 `settings` 下不生效 — checkModelLayers: settings inert keys | mutant: json-set opencode/opencode.jsonc; expect: `inert key(s) temperature` |
| 2 | auto | `reasoningEffort` 写在 Agent 的 `options` 下不生效 — checkAgentFrontmatter: legacy options key | mutant: frontmatter-insert opencode/agents/explore.md; expect: `v1 frontmatter key "options"` |
| 3 | auto | 变体 body 写 `null` 会覆盖基值 — checkModelLayers: null body paths | mutant: json-set opencode/opencode.jsonc; expect: `is null; mergeOverlay` |
| 4 | auto | v1 键不报错，只会被静默改写 — validate: v1 top-level keys | mutant: json-set opencode/opencode.jsonc; expect: `v1 top-level key(s)` |
| 5 | manual | PATH 上的 `opencode` 是 v1.18.4 — PATH runtime binary | manual: `(Get-Command opencode).Source; opencode --version; & "$env:LOCALAPPDATA\Programs\@opencode-aidesktop\resources\opencode-cli.exe" --version`; expected: WinGet binary prints 1.18.4; the desktop CLI prints 2.5.0. Headless runs must use the latter. |
| 6 | auto | DeepSeek 默认开思考、effort 默认 `high` — checkModelLayers: default thinking disabled | mutant: json-set opencode/opencode.jsonc; expect: `must be "disabled"` |
| 7 | auto | 思考模式下 `temperature` / `presence_penalty` / `frequency_penalty` 被忽略 — checkModelLayers: ignored sampling knobs | mutant: json-set opencode/opencode.jsonc; expect: `body.top_p is ignored` |
| 8 | auto | 带 `tools` 时必须回传历史 `reasoning_content` — checkModelLayers: reasoning replay | mutant: json-set opencode/opencode.jsonc; expect: `requireReasoning is false` |
| 9 | manual | `write` 工具落盘带 UTF-8 BOM — write tool BOM | manual: `python -c "import subprocess; s=subprocess.check_output(['git','log','-1','--format=%s']); print(s[:3].hex())"`; expected: The first three bytes are not efbbbf. If a BOM appears, rewrite the commit message without it. |
| 10 | auto | 技能名册是每轮常驻成本 — lintSkillBudget: roster description cost | mutant: description-pad opencode/skills/code-review/SKILL.md; expect: `skill description budget` |
| 11 | manual | `/releases/latest` 的指向会变 — release pointer | manual: `gh release view -R anomalyco/opencode --json tagName -q .tagName`; expected: v2.5.0. Never infer the version line from /releases/latest; read the release list plus CLI --version. |
| 12 | auto | 插件 bump 的闸门不是字节一致 — checkRepoInvariants: exact plugin pin | mutant: json-set opencode/opencode.jsonc; expect: `not pinned to an exact tag or commit`; note: the release-notes / plugin diff review remains a manual step; this check enforces only the exact pin |
| 13 | auto | `max`/`ultra` 归一到 `max`，`medium`/`xhigh` 归一到 `high` — checkModelLayers: effort values | mutant: json-set opencode/opencode.jsonc; expect: `expected one of low/high/max` |
| 14 | auto | 自建 id 为 `max` 的变体与内置 `deepseekChat` 的同名变体合并 — checkModelLayers: duplicate variant ids | mutant: json-push opencode/opencode.jsonc; expect: `duplicates variant id "low"` |
| 15 | manual | `reasoning_effort` 按输出 token 计费 — reasoning token billing | manual: `node scripts/estimate-cost.js`; expected: $0.0260 for the default scenario; reasoning tokens are billed at the output rate, so a higher tier adds output tokens, not a higher unit price. |
| 16 | manual | v2.3.0 起子代理始终后台运行 — background subagents | manual: `rg -n "OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS" opencode/opencode.jsonc opencode/agents opencode/AGENTS.md`; expected: No hits in opencode.jsonc or agents/*.md. The only AGENTS.md hit must be the sentence saying the switch is obsolete; no config or agent prompt may use it as a fallback. |
| 17 | auto | v2.3.1 起后台压缩默认开启 — checkRepoInvariants: compaction prepay | mutant: json-set opencode/opencode.jsonc; expect: `compaction.background must be false` |
| 18 | auto | v2.3.1 起超时命令转入后台，`timeout: 0` 不再是无限等待 — checkModelLayers: timeout zero | mutant: json-set opencode/opencode.jsonc; expect: `settings.timeout is 0` |
| 19 | auto | v2.3.1 起目录没有 `AGENTS.md` 时会回退读取 `CLAUDE.md` — lintRepoFiles: AGENTS.md exists | mutant: delete-file opencode/AGENTS.md; expect: `missing AGENTS.md` |
| 20 | auto | v2.4.0 的 `browser` 是权限动作，不只是 UI — checkRepoInvariants: browser deny | mutant: json-remove opencode/opencode.jsonc; expect: `must end with deny browser` |
| 21 | auto | v2.4.0 的 automations 默认开启 — checkRepoInvariants: automations off | mutant: json-set opencode/opencode.jsonc; expect: `automations must be false` |
| 22 | auto | v2.4.0 图片工具改名 — checkRepoInvariants: deprecated image action | mutant: json-push opencode/opencode.jsonc; expect: `was renamed to "generate_image"` |
| 23 | auto | v2.4.0 Code Mode session 工具路径改变 — lintRepoFiles: old Code Mode tool paths | mutant: append-text opencode/opencode.jsonc; expect: `obsolete Code Mode session tool path` |
| 24 | auto | `name` / `variant` 不是 `ConfigAgent.Info` 字段，但都有特判 — checkAgentFrontmatter: name/variant convention | mutant: frontmatter-insert opencode/agents/oracle.md; expect: `agent-ID override` |
| 25 | manual | v2.4.0 配置重载范围收窄 — reload scope | manual: `rg -n "reload\|service restart" docs/UPGRADE.md opencode/opencode.jsonc`; expected: Reload only reacts to config-feeding files. A skill edit does not trigger a full config reload; after sync, run reload or service restart deliberately. |
| 26 | manual | `opencode run` 的模型解析优先用所选 agent 的 `model` — model resolution chain | manual: `$docs = "$env:USERPROFILE\.local\share\opencode\repos\github.com\anomalyco\opencode@dev"; & $cli debug agents; rg -n "lastModel\|select\(" "$docs\packages\core\src\session\runner\model.ts"`; expected: Resolution order: session.model -> agent.model -> SessionStore.lastModel -> global fallback. The default orchestrator path is unchanged. |
| 27 | auto | v2.5.0 起 `plugin.use` 对 Git/URL 插件只认精确源 — checkRepoInvariants: plugin.use exact source | mutant: json-set opencode/opencode.jsonc; expect: `requires the exact source` |
| 28 | auto | v2.4.5 新增 `compatibility.requireSignature` — checkModelLayers: requireSignature layer | mutant: json-set opencode/opencode.jsonc; expect: `inert key(s) requireSignature` |
| 29 | auto | v2.4.6 新增 `experimental.server.pair` managed policy — checkRepoInvariants: server.pair policy shape | mutant: json-set opencode/opencode.jsonc; expect: `server.pair policy resource must be` |
| 30 | auto | v2.5.0 的 `Config.Patch.experimental.mcp_apps` 不是静态配置键 — checkRepoInvariants: patch-only experimental key | mutant: json-set opencode/opencode.jsonc; expect: `experimental.mcp_apps is not a static config key` |

## Validator 既有检查的额外 mutant

| ID | 检查 | mutant |
| --- | --- | --- |
| E01 | lintReadmeLineEndings | crlf-to-lf README.md |
| E02 | lintReadmeHeadings | text-replace README.en-US.md |
| E03 | checkSkillFrontmatter: name matches directory | text-replace opencode/skills/code-review/SKILL.md |
| E04 | checkAgentFrontmatter: skill allow resolves | frontmatter-insert opencode/agents/deep-worker.md |
| E05 | checkAgentFrontmatter: model resolves | text-replace opencode/agents/deep-worker.md |
| E06 | lintConfigReferences: command agent resolves | json-set opencode/opencode.jsonc |
| E07 | checkInlineAgents: allow/deny overlap | json-set opencode/opencode.jsonc |
| E08 | checkAgentFrontmatter: unparseable permission rule | frontmatter-insert opencode/agents/explore.md |
| E09 | lintSkillFrontmatter: SKILL.md exists | delete-file opencode/skills/code-review/SKILL.md |
| E10 | validate: unknown top-level key | json-set opencode/opencode.jsonc |
| E11 | checkAgentFrontmatter: v1 agent key | frontmatter-insert opencode/agents/explore.md |
| E12 | checkAgentFrontmatter: permissions flow list | frontmatter-insert opencode/agents/explore.md |
| E13 | lintConfigReferences: top-level model resolves | json-set opencode/opencode.jsonc |
| E14 | lintConfigReferences: default_agent resolves | json-set opencode/opencode.jsonc |
| E15 | checkRepoInvariants: browser deny is last-match-wins | json-push opencode/opencode.jsonc |
