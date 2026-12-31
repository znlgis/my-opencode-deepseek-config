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
| 5 | manual | PATH 上的 `opencode` 已不存在（此前 WinGet 装的是 v1.18.4，不要用） — PATH runtime binary | manual: `(Get-Command opencode).Source; opencode --version; & "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe" --version`; expected: Get-Command opencode returns nothing on this host (opencode is no longer on PATH; the former WinGet binary was the v1 1.18.4 and must not be used); the desktop CLI prints 2.7.0. Headless runs must use the latter. |
| 6 | auto | DeepSeek 默认开思考、effort 默认 `high` — checkModelLayers: default thinking disabled | mutant: json-set opencode/opencode.jsonc; expect: `must be "disabled"` |
| 7 | auto | 思考模式下 `temperature` / `presence_penalty` / `frequency_penalty` 被忽略 — checkModelLayers: ignored sampling knobs | mutant: json-set opencode/opencode.jsonc; expect: `body.top_p is ignored` |
| 8 | auto | 带 `tools` 时必须回传历史 `reasoning_content` — checkModelLayers: reasoning replay | mutant: json-set opencode/opencode.jsonc; expect: `requireReasoning is false` |
| 9 | manual | `write` 工具落盘带 UTF-8 BOM — write tool BOM | manual: `python -c "import subprocess; s=subprocess.check_output(['git','log','-1','--format=%s']); print(s[:3].hex())"`; expected: The first three bytes are not efbbbf. If a BOM appears, rewrite the commit message without it. |
| 10 | auto | 技能名册是每轮常驻成本 — lintSkillBudget: roster description cost | mutant: description-pad opencode/skills/code-review/SKILL.md; expect: `skill description budget` |
| 11 | manual | `/releases/latest` 的指向会变 — release pointer | manual: `gh release view -R anomalyco/opencode --json tagName -q .tagName`; expected: v2.7.0 (releases as of 2026-12-31). Never infer the version line from /releases/latest; read the release list plus CLI --version. |
| 12 | auto | 插件 bump 的闸门不是字节一致 — checkRepoInvariants: exact plugin pin | mutant: json-set opencode/opencode.jsonc; expect: `not pinned to an exact tag or commit`; note: the release-notes / plugin diff review remains a manual step; this check enforces only the exact pin |
| 13 | auto | `max`/`ultra` 归一到 `max`，`medium`/`xhigh` 归一到 `high` — checkModelLayers: effort values | mutant: json-set opencode/opencode.jsonc; expect: `expected one of low/high/max` |
| 14 | auto | 自建 id 为 `max` 的变体与内置 `deepseekChat` 的同名变体合并 — checkModelLayers: duplicate variant ids | mutant: json-push opencode/opencode.jsonc; expect: `duplicates variant id "low"` |
| 15 | manual | reasoning token 按输出价估算，不是官方计费条款 — reasoning token cost estimate (not an official billing term) | manual: `node scripts/estimate-cost.js`; expected: $0.0260 for the default scenario. Reasoning tokens are estimated at the output rate by scripts/estimate-cost.js; DeepSeek's official thinking/pricing pages list only input/output/cache tiers and no separate reasoning_effort billing. A higher tier adds reasoning tokens, not a higher unit price. |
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
| 26 | manual | `opencode run` 的模型解析优先用所选 agent 的 `model` — model resolution chain | manual: `$cli = "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe"; $docs = "$env:USERPROFILE\.local\share\opencode\repos\github.com\anomalyco\opencode@dev"; & $cli debug agents; rg -n "lastModel\|select\(" "$docs\packages\core\src\session\runner\model.ts"`; expected: Resolution order: session.model -> agent.model -> SessionStore.lastModel -> global fallback. The default orchestrator path is unchanged. |
| 27 | auto | v2.5.0 起 `plugin.use` 对 Git/URL 插件只认精确源 — checkRepoInvariants: plugin.use exact source | mutant: json-set opencode/opencode.jsonc; expect: `requires the exact source` |
| 28 | auto | v2.4.5 新增 `compatibility.requireSignature` — checkModelLayers: requireSignature layer | mutant: json-set opencode/opencode.jsonc; expect: `inert key(s) requireSignature` |
| 29 | auto | v2.4.6 新增 `experimental.server.pair` managed policy — checkRepoInvariants: server.pair policy shape | mutant: json-set opencode/opencode.jsonc; expect: `server.pair policy resource must be` |
| 30 | auto | experimental flag 是合法静态键，本仓库只按白名单启用 `subagent_depth` / `policies` — checkRepoInvariants: experimental key allowlist | mutant: json-set opencode/opencode.jsonc; expect: `experimental.mcp_apps is not enabled by this repo` |
| 31 | manual | `plugin list` 在插件激活完成前可能为空，不代表插件未加载 — plugin load evidence (plugin list merges server inventory with tui-entry config items) | manual: `$cli = "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe"; & $cli plugin list; (& $cli debug config \| Out-String) -match 'superpowers@git\+https://github\.com/obra/superpowers\.git#v7\.1\.0'; Get-ChildItem "$env:USERPROFILE\.cache\opencode\npm" -Recurse -Filter package.json \| Where-Object FullName -match 'node_modules\\superpowers\\package\.json$' \| ForEach-Object { (Get-Content $_.FullName -Raw \| ConvertFrom-Json).version }; Select-String "$env:USERPROFILE\.local\share\opencode\log\opencode.log" -Pattern 'loading plugin.*#v7\.1\.0\|failed to load plugin\|disabled plugin' \| Select-Object -Last 5`; expected: plugin list shows superpowers 522986d superpowers@git+https://github.com/obra/superpowers.git#v7.1.0 (VERSION is the short commit of the tag; SOURCE is the pinned spec). It merges the server-activated plugin inventory with config items that carry a tui entry (Host.resolve(installed).tui); the superpowers package has no exports/./tui entry, so it appears only through the server inventory once async activation finishes. Right after reload the list can be empty or partial (v2.4.x plugin.list; retry later or wait for *.updated): No plugins found at that moment does not mean the plugin is not loaded. If it stays empty, three evidence layers decide: debug config's plugins field still contains superpowers@git+https://github.com/obra/superpowers.git#v7.1.0; cached node_modules\superpowers\package.json version is 7.1.0; the latest opencode.log loading plugin line is #v7.1.0 with no failed to load plugin or disabled plugin. |
| 32 | manual | v2.7.0 移除 `webfetch` 工具、新增 `opencode_api` 权限动作；experimental flag 由 2.6.7/2.7.0 分两次共移除十个 — v2.7.0 webfetch removal / opencode_api action / experimental flags removed by 2.6.7 and 2.7.0 | manual: `$cli = "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe"; $ref = "$env:USERPROFILE\.local\share\opencode\repos\github.com\anomalyco\opencode@dev"; & $cli --version; (& $cli debug agents \| Out-String) -split "`n" \| Select-String '"action": "(webfetch\|opencode_api)"'; Select-String -Path opencode\opencode.jsonc -Pattern '"action": "opencode_api"'; git -C $ref show v2.7.0:packages/schema/src/config/flag.ts \| Select-String 'tool_updates:\|side_threads:'; git -C $ref show v2.7.0:packages/schema/src/config/flag.ts \| Select-String 'env_secrets' \| Measure-Object \| ForEach-Object Count`; expected: opencode v2.7.0. webfetch and opencode_api both appear as permission actions in debug agents: the webfetch tool is gone in 2.7.0 (URL fetching goes through Code Mode fetch(), still gated by the webfetch permission), built-in explore allows execute, and this repo's agents/*.md has no execute deny so nothing needs changing. The repo's opencode.jsonc denies opencode_api globally (built-in plan denies it by default; the action covers fetch("opencode:///api/..."), and cross-directory targets also check external_directory). At the v2.7.0 tag config/flag.ts still has tool_updates and side_threads while env_secrets (removed in 2.6.7) is gone (0 matches): experimental flags removed by 2.6.7/2.7.0 are silently ignored, so a leftover experimental.env_secrets: false no longer takes effect (trap 30). |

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
| E16 | checkNestedKeys: compaction key whitelist | json-set opencode/opencode.jsonc |
| E17 | checkNestedKeys: compaction.keep key whitelist | json-set opencode/opencode.jsonc |
| E18 | checkNestedKeys: tool_output key whitelist | json-set opencode/opencode.jsonc |
| E19 | checkNestedKeys: media key whitelist | json-set opencode/opencode.jsonc |
| E20 | checkNestedKeys: media.image key whitelist | json-set opencode/opencode.jsonc |
| E21 | checkNestedKeys: variant key whitelist | json-set opencode/opencode.jsonc |
| E22 | checkLimitsAndCompaction: positive limit | json-set opencode/opencode.jsonc |
| E23 | checkLimitsAndCompaction: input <= context | json-set opencode/opencode.jsonc |
| E24 | checkLimitsAndCompaction: buffer format | json-set opencode/opencode.jsonc |
| E25 | checkLimitsAndCompaction: buffer below window | json-set opencode/opencode.jsonc |
| E26 | checkLimitsAndCompaction: keep.tokens sign | json-set opencode/opencode.jsonc |
| E27 | checkLimitsAndCompaction: keep.tokens below ceiling | json-set opencode/opencode.jsonc |
| E28 | checkModelLayers: base effort with thinking off | json-set opencode/opencode.jsonc |
| E29 | checkModelLayers: base effort values | json-set opencode/opencode.jsonc |
| E30 | lintAgentsBudget: AGENTS.md code point budget | append-pad opencode/AGENTS.md |
| E31 | checkNestedKeys: limit key whitelist | json-set opencode/opencode.jsonc |
| E32 | checkNestedKeys: compaction.keep must be an object | json-set opencode/opencode.jsonc |
