# 升级指南

本文件是本仓库升级流程的唯一事实源。仓库根的 `AGENTS.md` 指向它；两份 README 只描述**当前状态**，不记录历史。

升级时按下面的顺序执行，不要凭记忆改配置。

## 1. 不变量

任何一次升级都必须保住这八条。破坏其中一条，就不算升级完成：

1. **单模型**：只有 `deepseek/deepseek-flash`，四个 thinking 档位——默认（thinking 关）、`#low`、`#high`、`#max`。
2. **thinking 参数只在模型层**：toggle 进 `providers.deepseek.models.<id>.body`，effort 进同名节点的 `settings.reasoningEffort`；Agent frontmatter 不出现任何思考参数。
3. **只写 v2 原生键**：v2 的配置正常化器会把 v1 键逐项迁移后与原生键合并，`logLevel`/`server`/`layout`/顶层 `subagent_depth` 则丢弃并记诊断——不报错，但实际生效的配置与本文描述不一致。
4. **`$schema` 固定为** `https://opencode.ai/config.json`。
5. **插件固定 pin**（当前 `#v7.1.0`），不跟 `latest`。
6. **零 npm 依赖**：能力只来自 `opencode.jsonc` + `agents/*.md` + `skills/*/SKILL.md` + `AGENTS.md`；压缩只用内置 compaction。三个技能自带 Python 脚本，运行期依赖 Python 包（不引入 npm 依赖）：`video-studio`（ffmpeg + numpy/Pillow/edge-tts）、`office-docs`（python-docx/openpyxl）、`vision-prep`（PyMuPDF/Pillow）。
7. **README 不当变更记录**：历史在 `git log`，理由在 commit message。
8. **agent 级 permissions 不得放宽全局 deny**：`agents/*.md` frontmatter 与 `opencode.jsonc` 内 inline agent 的 `edit`/`shell`/`read`/`external_directory` allow 规则，不得命中全局 `permissions` 的 deny 模式；由 `scripts/validate-jsonc.js` 静态检查。

## 2. 基线

升级只改这张表的数字，以及 README 中引用这些数字的句子；两者不一致就是缺陷。

| 项 | 当前值 | 最近核验 |
| --- | --- | --- |
| 运行时 CLI | `opencode-cli.exe` **2.7.0**（桌面版自带） | 2026-12-31 |
| PATH 上的 `opencode` | PATH 上没有 `opencode`（`Get-Command opencode` 为空；此前记为 WinGet 装的 1.18.4 v1，不要用） | 2026-12-31 |
| superpowers pin | `#v7.1.0`（当前最新 tag） | 2026-12-31 |
| DeepSeek 定价（USD / 1M，off-peak） | in 0.15 / out 0.60 / cache_read 0.003 / cache_write 0.15 | 2026-12-31 |
| thinking 语义 | 默认**开**、effort 默认 `high`；思考模式忽略 `temperature` | 2026-12-31 |
| 结构 | 1 模型 / 4 档 / 12 agents / 18 commands / 24 skills | 2026-12-31 |
| 压缩窗口 | `limit.input` 616000 − `compaction.buffer` 65536 = 550,464（`keep.tokens` 98560；公式取自 deepseek-harness v0.3.0-rc.4 compaction-basic；W/O 按 DeepSeek API 文档上限（1M 上下文 / 最大 384K 输出），harness 默认请求与 opencode 2.7.0 输出钳制均为 256,000（`limit.output` 超出部分不生效）） | 2026-12-31 |

桌面版已更新到 2.7.0（2026-12-31 复核：本地参考仓已取到 tag v2.7.0（`0bca64a0`），`$cli --version` = `opencode v2.7.0`；releases 最新为 v2.7.0（2026-12-29），此前是 v2.6.6（2026-12-20）与 v2.6.7（2026-12-22）；另有一条 `opencode-native` 的 `cli-rs-v0.1.0-preview.*` 预发布线（Rust TUI），不是稳定线）。2.6.6 / 2.6.7 / 2.7.0 变化（按 v2.6.7 / v2.7.0 tag 核对）：2.7.0 移除 `webfetch` 工具——取 URL 改走 Code Mode 的 `fetch()`，仍由 `webfetch` 权限门控；内置 `explore` 默认允许 `execute`，自定义 agent 若 deny `execute` 就不能直接取 URL（本仓库 `opencode/agents/explore.md` 没有 `execute` 规则，无需改动）。新增权限动作 `opencode_api` 管 `fetch("opencode:///api/...")`（以前按 shell 的 `opencode api` 检查）：内置 `plan` 默认 deny，跨目录目标还会查 `external_directory`；本仓库已全局 deny。experimental flag 在 2.6.7 与 2.7.0 分两次移除，共十个：2.6.7 移除 `codemode_wait`、`idle_compaction`、`identity_status`、`env_secrets`（并新增 `litellm_gateways`）；2.7.0 移除 `subagent_join`、`codemode_shell_timeout`、`opencode_api`、`compaction_jobs`、`litellm_gateways`、`no_project`，新增 `tool_updates`、`side_threads`——残留的 `experimental.<flag>` 条目被静默忽略（写 `false` 也不再生效，见 #30）。v2.7.0 的 flag registry：`todo, media_blob, session_asset, artifacts, console_watches, model_promotions, model_speeds, tool_updates, full_codemode, codemode_repl, codemode_agents, machines, home_memory, project_overlay, sqlite_fts, portkey, bifrost, browser_stream_tunnel, rich_media, mcp_apps, sidebar_multi_select, side_threads`（`tool_updates` 只在 tag 上存在、dev 分支 registry 已无），`ui = ["full_codemode","mcp_apps","sidebar_multi_select","side_threads"]`、`optInOnly = ["todo","model_speeds"]`、`localOnly = {}`。顶层 v2 原生键 2.6.5→2.7.0 完全一致（32 个，含 `$schema`）；`packages/schema/src/permission.ts` 与 `packages/schema/src/config/{agent,command,compaction,experimental,model,plugin,policy,provider}.ts` 逐字节相同。schema 侧 2.6.5→2.7.0 共改 12 个文件（+46/−117）：`config/flag.ts`（+7/−26，registry 29→26→22 个键）、`config.ts`（`Config.Patch` 去掉 `experimental.env_secrets`，−1 行）、`env-secret.ts` 整文件删除（−79）、`event-manifest.ts` 与 `index.ts` 去掉 `EnvSecret` 引用、`model-compatibility.ts` 新增 `Model.ToolUpdate` 与 `compatibility.supportsToolUpdates`、`plugin.ts` 新增 `Plugin.GuiFile` 与 `GuiBundle.files`、`identifier.ts` 修 ID 计数器，`automation.ts` / `config/warming.ts` / `shell-persistent.ts` 只改描述措辞，`schema.ts` 的 `DateTimeUtcFromMillis` 改用 `SchemaGetter.dateTimeUtcFromInput()`。core 侧 `packages/core/src/permission.ts` +202/−86（`aliases` / `pathAliases` 求值接线；`opencode_api` 权限检查在 `codemode/fetch.ts`，`plugin/plan.ts` 默认 deny），`packages/core/src/config/plugin/{agent,command,policy,provider}.ts` 也有改动；本仓库的 `experimental.subagent_depth: 2` 仍在（`subagent_depth` / `policies` 不在 `registry` 里，是单独允许的，validator 白名单保持原样）。压缩符号在 v2.7.0 复核仍为 `compaction.ts` 的 `RESERVE_SHARE = 0.15`、`keep: 15_000` 默认、`inputWindow(limit)` 与 `model-request.ts` 的 `OUTPUT_TOKEN_MAX = 256_000` / `OUTPUT_TOKEN_FALLBACK = 32_000`（`requested = min(limit.output > 0 ? limit.output : FALLBACK, MAX)`），550,464 / 98,560 / 256,000 的推导不变。2.6.0 是 breaking 版本：Desktop 从 Electron 迁到 Rust/Rune，GUI 插件入口从 `@opencode/plugin/gui*` 改为 `@opencode/plugin/gui-experimental/*`；Web UI 需要 JSPI 与新 cookie 配对；移除多个 `OPENCODE_DESKTOP_*` 环境变量；Claude/OpenAI 直连 provider 增加 context caps（DeepSeek 不受影响）；Console workspace 可下发 `model` / `default_agent` / `compaction` / `tool_output` / `media` / `warming` / `agents`；Code automation 不再默认 30 秒超时；前台 shell 运行 10 分钟后转后台；Code Mode catalog 更新致升级后首次请求一次 prompt-cache miss；`tools.shell()` 不再返回 shellID/pid；SQLite 迁移仅向前；SDK `@opencode/ai` 破坏性重命名。2.6.0 其它变动：默认 `subagent_depth` 从 1 改为 2（本仓库已显式 2）；新增 `providers.<id>.discovery`、provider `identity` 与顶层 `identities`；`automations: false` 不再抢 leader lease；`generate_image` 参考图上限 8→16 并支持 aspect/resolution；TUI Scripts→Jobs；新增若干 experimental flags。2.6.3 含 `/goal` 压缩后前缀稳定、MCP Apps 恢复、主题目录等；2.6.4 / 2.6.5 变更集中在 Desktop GUI 插件 SDK、侧栏/快捷键/模型选择器/Web 兼容、配置与技能 watcher 修复、工具描述与转写请求 schema 可选 `images`、Code Mode 原生 `llm()` 无状态化与性能修复。对本仓库无破坏性差异：`inputWindow`（`limit.input`/`limit.context` 取小）、buffer 回退 `window - max(15%, 16000)`、`OUTPUT_TOKEN_MAX = 256,000`、`settings.reasoningEffort` → `reasoning_effort`、`body.thinking`、`plugin.use` 精确源规则、自动更新只对浮动引用生效（`follows`）、`select()` 模型解析链顺序、agent 与 plugin 配置形状均未变（2026-12-20 在 v2.6.5 复核）；schema 2.5.0→2.6.5 的静态顶层键只新增 `identities`（2.6.0，本仓库不用），`ConfigProvider.Info` 新增 `identity`/`discovery`（未用），`validate-jsonc.js` 的 `EXPERIMENTAL_KEYS` 白名单仍为 `subagent_depth`/`policies`（experimental flag 键本身是 2.6.x 合法静态键，见陷阱 #30）。插件 pin 从 `#v7.0.2` 升到 `#v7.1.0`（2026-12-12 发布，v7.0.2 后唯一 tag）：`superpowers.js` 405→406 行、19280→19575 字节，唯一实质变化在注入的 tool-mapping 文本常量（V1/V2 映射、todowrite 仅 `experimental.todo` 可用、V2 subagent 去掉 background 参数）；钩子集合（V1 `config` + `experimental.chat.messages.transform`；V2 `ctx.skill.transform` + `ctx.session.hook ['context','compaction','generate']`）、`BOOTSTRAP_MARKER`、注入位置、子会话与缓存逻辑均不变；升级后首次请求一次性 prompt-cache miss（2026-12-18 核对；2026-12-20 复核仍为最新 tag 且三层证据齐全）。插件加载证据用 `debug config` 的 `plugins` 字段、缓存 `package.json` 版本与 `opencode.log` 最新 `loading plugin ... role=server`，验收项是 `& $cli plugin list` 显示 `superpowers 522986d superpowers@git+https://github.com/obra/superpowers.git#v7.1.0`（server 插件异步激活，`reload` 后立刻查询可能瞬时为空，见陷阱 #31 的三层证据复核）。`update: notify` 保留，避免未来静默跨版本。若桌面版再次落后于目标版本，用独立 CLI 的 `--standalone debug config` / `debug agents` 校验同一份 `~/.config/opencode`（见 3.3）。

定价附注：peak 时段 = off-peak ×2（UTC 01–04 与 06–10 的周一至周五，不含中国法定节假日）；`cache_write` 无独立官方价，按 cache-miss 输入价映射。2026-12-20 复核官方英文页：off-peak USD 缓存命中 0.003 / 输入 0.15 / 输出 0.60，与本表逐项一致（中文页以 CNY 标价：0.02 / 1 / 4 元，换算口径相同）。模型版本页标称 DeepSeek-V4.1-Flash-1214（模型 id 仍为 `deepseek-flash`，价格不变）。

运行时 CLI 的路径：

```powershell
$cli = "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe"
& $cli --version
```

## 3. 升级步骤

### 3.0 定目标

先写清三件事：升什么（CLI / 插件 / 模型与定价 / 配置 schema）、从哪个版本到哪个版本、为什么升。目标不明确就不动手——顺手升级通常只带来前缀漂移。

### 3.1 读上游，不凭记忆

按升级对象选读。行号会随上游漂移，用符号名检索：

| 升级对象 | 读哪里 |
| --- | --- |
| CLI 行为 / 配置 schema | opencode 源码仓库 `anomalyco/opencode` 的 `packages/core/src/config/`，并对照 `& $cli debug config` 的实际输出 |
| CLI 版本 / 发布说明 | 同仓库 GitHub 的 `/releases` 列表（**不要用 `/releases/latest`**：它的指向会变，2026-11-29 还指 v1 线，2026-12-04 指 v2.4.4，2026-12-09 已指 v2.5.0；2026-12-20 releases 最新为 v2.6.5；v2.6.4 / v2.6.5 无 Upgrade notes；2026-12-31 releases 最新为 v2.7.0（v2.6.6 2026-12-20、v2.6.7 2026-12-22、v2.7.0 2026-12-29；另有 cli-rs 的 opencode-native 0.1.0-preview.* 预发布线，不是稳定线））；同时读每个 tag 的 `Upgrade notes`，2.4.x–2.6.x 的权限动作、工具名与插件更新语义都有变化 |
| v2.4.x–v2.6.x 新键 / 权限动作 | `releases/tag/v2.4.0` 的 Upgrade notes、`packages/schema/src/config.ts`（`automations`、`update`）与 `packages/schema/src/permission.ts`（动作是开放字符串，`browser` 是新增动作）；2.4.3 新增 agent `name`（见第 4 节 #24）；2.4.4 新增 `experimental.tool.auto` / `experimental.permission.save`；2.4.5 新增 provider `compatibility.requireSignature`；2.4.6 新增 `experimental.server.pair` managed policy；2.5.0 收紧 `plugin.use`；2.6.x 的 experimental flag（`mcp_apps`、`env_secrets` 等）经 `ConfigFlag.registry` 是合法静态配置键，本仓库仍按白名单只启用 `subagent_depth` / `policies`，其它 experimental 键由 `validate-jsonc.js` 约定拒绝；2.6.0 新增静态顶层键 `identities`（本仓库不用），`ConfigProvider.Info` 新增 `identity` / `discovery`（未用）；2.5.0–2.6.5 其余顶层键未变（2026-12-20 比对；2.6.4 / 2.6.5 未新增）；2.6.6 / 2.6.7 / 2.7.0 的配置侧变化（2026-12-31 在 v2.6.5 / v2.6.7 / v2.7.0 tag 核对）：2.6.7 移除 `codemode_wait` / `idle_compaction` / `identity_status` / `env_secrets`，新增 `litellm_gateways`，`ui` 去掉 `env_secrets`，`optInOnly = ["todo","model_speeds"]`；2.7.0 移除 `webfetch` 工具（取 URL 改走 Code Mode `fetch()`，仍受 `webfetch` 权限门控；内置 `explore` 默认允许 `execute`，自定义 agent deny `execute` 就不能取 URL），新增 `opencode_api` 权限动作（`fetch("opencode:///api/...")`；内置 `plan` 默认 deny，跨目录另查 `external_directory`），移除 `subagent_join` / `codemode_shell_timeout` / `opencode_api` / `compaction_jobs` / `litellm_gateways` / `no_project`，新增 `tool_updates` / `side_threads`，`ui = ["full_codemode","mcp_apps","sidebar_multi_select","side_threads"]`、`localOnly = {}`（残留键静默忽略）；顶层静态键与 2.6.5 完全一致（32 个，含 `$schema`），schema 侧 2.6.5→2.7.0 共改 12 个文件（`config/flag.ts`、`config.ts` 的 `Config.Patch` 去掉 `env_secrets`、删除 `env-secret.ts`，另有 `model-compatibility.ts` / `plugin.ts` / `identifier.ts` / `event-manifest.ts` / `index.ts`，以及 `automation.ts` / `config/warming.ts` / `schema.ts` / `shell-persistent.ts` 的单行改动），`packages/schema/src/permission.ts` 不变；对照 `debug config` 的实际 `info` |
| v1 键的处理方式 | 同仓库 `packages/core/src/config/normalize.ts` 的 `unsupportedTopLevel`（丢弃并记诊断）与 legacy 键分支（逐键迁移后与原生键合并）；转换函数在 `packages/core/src/v1/config/migrate.ts` |
| 模型合并语义 | 同仓库 `packages/core/src/provider.ts` 的 `mergeOverlay` |
| 请求体如何上线路 | 同仓库 `packages/core/src/aisdk.ts`（`settings` → provider 选项）与 `packages/ai/src/protocols/openai-chat.ts`（选项 → 请求 body） |
| 模型解析链 | 同仓库 `packages/core/src/session/runner/model.ts` 的 `select()`：v2.4.5 起顺序为 `session.model → agent.model → SessionStore.lastModel → 全局 fallback`（2026-12-20 在 v2.6.5 复核，链顺序不变） |
| AGENTS.md 加载范围 | 同仓库 `packages/core/src/config/plugin/instruction.ts` |
| DeepSeek 定价 | <https://platform.deepseek.com/> 的定价页 |
| DeepSeek thinking 语义 | <https://api-docs.deepseek.com/zh-cn/guides/thinking_mode> |
| 插件 | 目标 tag 的 release notes，以及 `.opencode/plugins/superpowers.js` 在两 tag 间的 diff |

### 3.2 改配置

| 改什么 | 改哪里 |
| --- | --- |
| 模型、价格、thinking、上下文窗口 | `opencode/opencode.jsonc` 的 `providers.deepseek.models` |
| Agent 的模型引用、工具、skill 白名单 | `opencode/agents/<name>.md` 的 frontmatter 与正文 |
| 浏览器 / 定时任务策略 | `opencode/opencode.jsonc` 的 `permissions`（`browser: deny`）与顶层 `automations` |
| 路由、拒绝契约、缓存纪律 | `opencode/AGENTS.md` |
| 快捷命令模板 | `opencode/opencode.jsonc` 的 `commands` |

变体 body 只写实际要覆盖的字段：`mergeOverlay` 只在基值为 `undefined` 时保留基值，写 `null` 会原样出现在请求体里。

### 3.3 校验

`$cli` 见第 2 节。

```powershell
node scripts/validate-jsonc.js        # 退出码 0
node scripts/estimate-cost.js         # 默认参数合计约 $0.026
node scripts/falsify-validate.js --run          # 32/32 陷阱有归属，所有自动检查被 mutant 打红
node scripts/falsify-validate.js --check-report # docs/TRAP-COVERAGE.md 与矩阵一致
& $cli debug config                   # 键名与模型清单符合预期（无 unsupported / conflict 诊断）
& $cli debug agents                   # 12 个自定义 Agent，模型引用全部可解析
& $cli plugin list                    # 期望显示 superpowers：VERSION 522986d、SOURCE superpowers@git+https://github.com/obra/superpowers.git#v7.1.0；若瞬时 No plugins found，见陷阱 #31：稍后重试并用三层证据复核（debug config 的 plugins 字段 / 缓存 package.json 版本 / opencode.log 最新 loading plugin）
```

桌面版落后于目标版本时（例如目标版本刚发布、桌面版尚未更新），下载对应平台的 standalone 包，用**同一份** `~/.config/opencode` 校验目标版本：

```powershell
& .\opencode.exe --version                         # 目标版本，例如 v2.7.0
& .\opencode.exe --standalone debug config         # 2.7.0 loader 看到的配置（含新键）
& .\opencode.exe --standalone debug agents         # 12 个 Agent + 权限展开
```

再确认没有 v1 触发键——清单以 `packages/core/src/config/normalize.ts` 的 `unsupportedTopLevel` 与 legacy 键分支为准（`scripts/validate-jsonc.js` 的 `V1_TOP_LEVEL_KEYS` 只是手工镜像，以 `normalize.ts` 为准），尤其是顶层别出现 `provider` / `agent` / `command` / `plugin` / `permission` / `tools` / `attachment`。`validate-jsonc.js` 现在还会拒绝**未知顶层键**（loader 会静默丢弃；`NATIVE_TOP_LEVEL_KEYS` 已含 2.6.0 新增的 `identities`），并检查 variant 的 thinking toggle、agent 的 `model` 引用、command/`default_agent` 的 agent 名、skill allow 是否存在，以及两份 README 的标题层级；所以 `automation` / `permission` 这类拼写错误会直接变红，而不是看起来生效。它还检查白名单嵌套对象的未知键（`compaction` / `compaction.keep` / `tool_output` / `media` / `media.image` / 各模型 `limit` / `variants[i]`；`settings`/`body` 是开放 JSON，不查）与容器类型（这些白名单容器存在时必须是对象，`variants` 必须是数组且元素是对象）、`limit` 正整数与 `input <= context`、`compaction.buffer` 为数字或 `1%`–`99%` 百分比且换算后 `bufferTokens < window`、`compaction.keep.tokens` 为非负整数且 `< window − bufferTokens`、基础模型层 `thinking: disabled` 与 `settings.reasoningEffort` 互斥（effort 仅限 `low`/`high`/`max`），以及 `opencode/AGENTS.md` 的码点预算（去 BOM、含 CRLF，ceiling = 定稿码点 ×1.05 上取整）；其中 limit 正整数、`input <= context`、`keep.tokens < ceiling` 是本仓库约定（loader 不拒绝；runtime 在未设置 buffer 或 buffer 超过窗口时回退；`keep.tokens` 缺省为 15000，见 `session/compaction.ts:306`，本仓库显式设 98560）。新增检查对应 extra mutant E16–E32，自动检查共 55 条（23 auto + 32 extra）；32 条陷阱的归属（23 auto / 9 manual）与 manual 证据见 `docs/TRAP-COVERAGE.md`。每条自动检查都必须能被 `falsify-validate.js` 的 mutant 打红。

### 3.4 同步与重载

```powershell
.\scripts\sync-config.ps1             # ~/.config/opencode 是独立副本，不是符号链接
& $cli reload                         # 或重启 opencode
```

`sync-config.ps1` 只同步 `opencode/` 目录；仓库根的 `AGENTS.md` 与 `docs/` 不会被同步。

### 3.5 文档对齐

- `README.md` 与 `README.en-US.md` 逐节同步：标题层级、顺序、数量一致
- 全文件 CRLF：`LF` 计数必须等于 `CRLF` 计数
- 交叉引用（`见「…」` / `see "…"`）必须落到现存标题
- README 中的版本号、定价、结构计数与第 2 节基线一致

### 3.6 记录

- commit message 写**为什么**与影响面，不逐行复述 diff
- 只暂存本次意图内的文件
- 不新增 changelog：历史看 `git log`

## 4. 已知陷阱

一行一条，都实测或核对过：

1. **`thinking` / `temperature` 写在 `settings` 下不生效** —— `settings` 只承载 provider option（`timeout` / `chunkTimeout` / `reasoningEffort`），其余被静默丢弃（2026-10-16 实测）。
2. **`reasoningEffort` 写在 Agent 的 `options` 下不生效** —— `options` 只落 `request.body`，且 camelCase 不是 API 认的 `reasoning_effort`。
3. **变体 body 写 `null` 会覆盖基值** —— `mergeRecord` 只把 `undefined` 当"未设置"；`null` 是合法 JSON 值，会原样出现在请求体里。
4. **v1 键不报错，只会被静默改写** —— v2.4.0 把 `provider`/`agent`/`command`/`plugin`/`permission`/`tools`/`attachment` 等 legacy 键逐键迁移后与原生键合并，`logLevel`/`server`/`layout`/顶层 `subagent_depth` 记 `unsupported` 诊断后丢弃；文件不会被整体拒绝（只有 JSONC 语法错误或归一化后无法解码才会拒绝，见 `config.ts`）。「看起来生效」不是写对了的证据，以 `scripts/validate-jsonc.js` 的键白名单为准。
5. **PATH 上的 `opencode` 已不存在（此前 WinGet 装的是 v1.18.4，不要用）** —— headless 运行必须用桌面版自带 CLI。
6. **DeepSeek 默认开思考、effort 默认 `high`** —— 不显式写 `disabled` 就一直在付 reasoning token。
7. **思考模式下 `temperature` / `presence_penalty` / `frequency_penalty` 被忽略**；`top_p` 只在思考模式生效（有效范围 0.95–1.0），非思考模式恒为 1.0。所以这些参数只在默认档有意义。
8. **带 `tools` 时必须回传历史 `reasoning_content`**，否则 API 返回 400；opencode 对所有 deepseek 模型强制回传（`openai-chat.ts` 的 `requireReasoning`），无需额外配置。
9. **`write` 工具落盘带 UTF-8 BOM** —— 用作 commit message 前先剥掉，否则 subject 首字符是 U+FEFF。
10. **技能名册是每轮常驻成本** —— 新增 skill 或加长 `description` 直接抬高每轮 token；不再使用的 skill 应当合并或删除。
11. **`/releases/latest` 的指向会变** —— 2026-11-29 它仍指向 v1 线（v1.19.6），2026-12-04 指向 v2.4.4，2026-12-09 已指向 v2.5.0，2026-12-18 已指向 v2.6.3，2026-12-20 已指向 v2.6.5，2026-12-31 指向 v2.7.0（releases 最新同为 v2.7.0）；不要把它当作版本线判断依据。判断版本只认 `/releases` 列表 + CLI `--version`，也不要用 PATH 上的 1.18.4。
12. **插件 bump 的闸门不是字节一致** —— 要读目标 tag 的 release notes，并 diff `.opencode/plugins/superpowers.js` 在两个 tag 间的变化；该文件是整套 opencode 集成。v7.0.1→v7.0.2 为 +61/−39（BOOTSTRAP_MARKER、startsWith 守卫、钩子扩到 context/compaction/generate、裸 skill id），注入请求类型变化会改变 compaction payload（2026-11-09 核对）。v7.0.2→v7.1.0：405→406 行、19280→19575 字节，唯一实质变化在注入的 tool-mapping 文本常量（V1/V2 映射、todowrite 仅 `experimental.todo` 可用、V2 subagent 去掉 background 参数）；钩子集合（V1 `config` + `experimental.chat.messages.transform`；V2 `ctx.skill.transform` + `ctx.session.hook ['context','compaction','generate']`）、`BOOTSTRAP_MARKER`、注入位置、子会话与缓存逻辑均不变；升级后首次请求一次性 prompt-cache miss（2026-12-18 核对；2026-12-20 复核仍为最新 tag 且三层证据齐全）。v2.4.0 起只有浮动引用（`@latest`、版本范围、分支、`semver:`）会自动更新；**精确 tag / commit 仍只手动更新**——本仓库的 `#v7.1.0` 不受自动更新影响。
13. **`max`/`ultra` 归一到 `max`，`medium`/`xhigh` 归一到 `high`** —— 上游模型有四个真实等级，`#max` 与 `#high` 有实质差别。
14. **自建 id 为 `max` 的变体与内置 `deepseekChat` 的同名变体合并** —— `mergeOverlay` 是合并，不会多出一条。
15. **reasoning token 按输出价估算，不是官方计费条款** —— DeepSeek 官方 thinking / pricing 页只列输入、输出、缓存三档，没有单列 `reasoning_effort` / 思考 token 的计费说明。本仓库按 reasoning token 计入输出 token、用 `scripts/estimate-cost.js` 估算（默认参数 $0.0260）；`#max` 只增加 reasoning token 数，不改变单价。
16. **v2.3.0 起子代理始终后台运行** —— 委派立即返回 `sessionID`，子会话空闲时向父会话上报（#63382）；`OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS` 不再是开关，「未设置则退回前台」在 2.3.0 上不成立。父会话按 `sessionID` 收集结果，不要轮询。
17. **v2.3.1 起后台压缩默认开启** —— `compaction.background` 默认 `true`，会在触发压缩前预写摘要以减少停顿；未被使用的摘要仍按 token 计费。本仓库显式设为 `false`（成本优先），需要交互低延迟时才改回 `true`。
18. **v2.3.1 起超时命令转入后台，`timeout: 0` 不再是无限等待** —— 前台命令超时后继续在后台运行并回报结果；前台 `timeout: 0` 现在套用默认 120 秒。脚本需要长任务时显式给大值，不要用 0 表达「不超时」。
19. **v2.3.1 起目录没有 `AGENTS.md` 时会回退读取 `CLAUDE.md`** —— 全局 `AGENTS.md` 缺失时还会回退 `~/.claude/CLAUDE.md`。本仓库有 `AGENTS.md`，不受影响；但复制配置到只带 `CLAUDE.md` 的目录时，旧规则会被重新加载。
20. **v2.4.0 的 `browser` 是权限动作，不只是 UI** —— 桌面内置浏览器可读取/操作已登录页面；全局 `{action: browser, resource: "*", effect: deny}` 会拒绝**所有 agent** 的浏览器调用，手动使用浏览器面板不受影响。没有这条 deny 时，browser 工具集会进入每个 agent 的工具列表。
21. **v2.4.0 的 automations 默认开启** —— 可定时跑 prompt / shell / Code Mode；顶层 `automations: false` 才是关闭开关。`experimental.automations` 与 `experimental.schedules` 在 2.4.0 被标为 removed（只认顶层键）。
22. **v2.4.0 图片工具改名** —— `experimental_image_generate` → `generate_image`；旧权限规则会自动映射，但用户点过的 "always allow" 不映射，会重新问一次。本仓库没有旧规则，无需改。
23. **v2.4.0 Code Mode session 工具路径改变** —— `tools.opencode.session_rename` / `session_move` → `tools.opencode.session.rename` / `.move`；直接工具名与权限动作不变。仓库内没有硬编码这些路径。
24. **`name` / `variant` 不是 `ConfigAgent.Info` 字段，但都有特判** —— 2.4.3 起 `plugin/agent.ts` 把顶层 `name` 当作 agent ID 覆盖键（不再触发 v1 迁移）；`joinLegacyVariant` 把顶层 `variant` 拼进 `model` 后缀。本仓库仍以文件名为 ID、用 `#low`/`#high`/`#max` 后缀表达档位，所以 `agents/*.md` 不写这两个键；`validate-jsonc.js` 按约定拒绝它们。
25. **v2.4.0 配置重载范围收窄** —— 只有喂给配置的文件变化才触发重载；改 `skills/` 下的文件不再触发整份配置重载。改完仍按 3.4 跑 `sync-config.ps1` + `reload`，强制重启用 `service restart`。
26. **`opencode run` 的模型解析优先用所选 agent 的 `model`** —— 没有 `-m`/已存模型时，主会话按 `session.model → agent.model → SessionStore.lastModel → 全局 fallback` 解析（v2.7.0 `packages/core/src/session/runner/model.ts` 的 `select()`；v2.4.5 起在 agent model 与全局 fallback 之间增加「本会话上次运行模型」，`packages/cli/src/session-target.ts` 的 `-m` 缺省路径不变）。默认 agent `orchestrator` 恰好是 flash，所以旧文档「主会话只读全局 model」在默认路径上看起来成立；换 `--agent` 或改 default agent 后会暴露（2026-12-31 复核）。
27. **v2.5.0 起 `plugin.use` 对 Git/URL 插件只认精确源** —— allow 通配（如 `acme-*`）不再匹配 Git/URL 源；存在任何 `plugin.use` deny 时，npm 解析不了的 spec 一律拦截；别名按真实包名检查。本仓库没有 `plugin.use` 规则，`#v7.1.0` 的加载不受影响；以后若加规则，allow 必须写精确 spec，并用 `debug config` + 缓存 `package.json` 版本 + `opencode.log` 复核（见 #31）。
28. **v2.4.5 新增 `compatibility.requireSignature`** —— 只对 Anthropic 兼容端点的思考签名行为生效；本仓库走 OpenAI 兼容的 DeepSeek，不用。
29. **v2.4.6 新增 `experimental.server.pair` managed policy** —— `deny` 会关闭配对、已配对设备与非 loopback 访问；本仓库未采用，远程访问行为保持默认。
30. **experimental flag 是合法静态键，本仓库只按白名单启用 `subagent_depth` / `policies`** —— `experimental.mcp_apps` / `side_threads` 等在 2.7.0 经 `ConfigFlag.registry` 展开进 `ConfigExperimental.Info`，是合法静态配置键。2.6.7 与 2.7.0 分两次收缩了 registry：2.6.7 移除 `codemode_wait`、`idle_compaction`、`identity_status`、`env_secrets`（并新增 `litellm_gateways`），2.7.0 移除 `subagent_join`、`codemode_shell_timeout`、`opencode_api`、`compaction_jobs`、`litellm_gateways`、`no_project`（并新增 `tool_updates`、`side_threads`），残留的 `experimental.<removed>` 键被静默忽略——写 `false` 想 opt-out 也静默失效。本仓库仍按更窄的白名单只启用 `subagent_depth` / `policies`（这两个不在 `registry` 里，是单独允许的），其它 experimental 键由 `validate-jsonc.js` 约定拒绝。
31. **`plugin list` 在插件激活完成前可能为空，不代表插件未加载** —— `plugin list` 的输出由两部分合并：server 已激活插件的 inventory，以及配置中带 `tui` 入口（`Host.resolve(installed).tui`）的项；superpowers 的 `package.json`（v7.0.2 与 v7.1.0 一致）只有 `main`、没有 `exports` / `./tui`，不走配置分支，只能在 server 激活完成后由 server inventory 列出。server 插件是异步激活的（v2.4.x 起 `plugin.list` 可能返回空或部分结果，应重试或等 `*.updated`），所以 `reload` 后立刻运行可能得到 `No plugins found`；稍后重试应显示 `superpowers 522986d superpowers@git+https://github.com/obra/superpowers.git#v7.1.0`（`VERSION` 是 tag 对应的短 commit）。若仍为空，用三层证据复核：`debug config` 的 `plugins` 字段原样含 pin、缓存 `node_modules\superpowers\package.json` 的 `version`、`opencode.log` 最新 `loading plugin ... role=server` 且无 `failed to load plugin` / `disabled plugin`（2026-12-18 实测；2026-12-20 复核）。
32. **v2.7.0 移除 `webfetch` 工具、新增 `opencode_api` 权限动作；experimental flag 由 2.6.7/2.7.0 分两次共移除十个** —— 取 URL 改走 Code Mode 的 `fetch()`，仍由 `webfetch` 权限门控；内置 `explore` 默认允许 `execute`，自定义 agent 若 deny `execute` 就不能直接取 URL（本仓库 `agents/*.md` 没有 `execute` deny，无需改动）。`opencode_api` 管 `fetch("opencode:///api/...")`：内置 `plan` 默认 deny，跨目录目标另查 `external_directory`；本仓库全局 deny（见 `opencode.jsonc` 的 `permissions`）。2.6.7 移除 `codemode_wait` / `idle_compaction` / `identity_status` / `env_secrets`，2.7.0 移除 `subagent_join` / `codemode_shell_timeout` / `opencode_api` / `compaction_jobs` / `litellm_gateways` / `no_project`；残留键静默忽略（`experimental.env_secrets: false` 自 2.6.7 起不再生效——见 #30）。

## 5. 验收清单

全部勾上方可宣告升级完成：

- [ ] `node scripts/validate-jsonc.js` 退出码 0（配置 + 12 个 agent frontmatter + 24 个 skill frontmatter + 权限放宽 + 模型/命令/技能引用 + README 标题层级 + AGENTS.md 字符预算均无报错）
- [ ] `node scripts/estimate-cost.js` 退出码 0，且输出成本估算（默认参数应约 $0.026）
- [ ] `node scripts/falsify-validate.js --run` 退出码 0：32/32 陷阱有归属（23 auto / 9 manual / 0 uncovered），55/55 自动检查被 mutant 打红（23 auto + 32 extra），9 条 manual 不计通过
- [ ] `node scripts/falsify-validate.js --check-report` 退出码 0（`docs/TRAP-COVERAGE.md` 与 `scripts/trap-coverage.json` 一致）
- [ ] `& $cli --version` 是目标版本（当前 2.7.0）
- [ ] `& $cli debug config` 输出中没有 unsupported / conflict 诊断；模型只有 `deepseek-flash` 四档（默认 / `#low` / `#high` / `#max`）
- [ ] `& $cli debug agents` 列出 12 个自定义 Agent，模型引用全部可解析
- [ ] 插件三层证据齐全（陷阱 #31）：`& $cli debug config` 的 `plugins` 字段原样含 `superpowers@git+https://github.com/obra/superpowers.git#v7.1.0`；缓存 `node_modules\superpowers\package.json` 的 `version` = 7.1.0；`opencode.log` 最新 `loading plugin` 是 `#v7.1.0` 且无 `failed to load plugin` / `disabled plugin`；`& $cli plugin list` 显示 `superpowers` 在 `#v7.1.0`（`VERSION` 522986d、`SOURCE superpowers@git+https://github.com/obra/superpowers.git#v7.1.0`）；若瞬时 `No plugins found`，按陷阱 #31 稍后重试并用三层证据复核（`debug config` plugins 字段 / 缓存 `package.json` version / 日志 entrypoint）
- [ ] `automations: false` 出现在 `debug config` 的 `info` 中；权限列表含 `browser: deny`
- [ ] `.\scripts\sync-config.ps1` 成功，`& $cli reload` 后 `/models` 与 Agent 列表符合预期
- [ ] 两份 README 标题逐条对齐，`LF = CRLF`
- [ ] 交叉引用全部可达
- [ ] 第 2 节基线表与 README 中的版本号 / 日期 / 计数一致
- [ ] `git status` 只含本次意图内的文件

## 6. 本文件何时改

- **基线数字变了** → 只改第 2 节，以及 README 中引用它的句子
- **踩到新坑** → 追加到第 4 节，一条一行，带日期或出处
- **流程本身变了** → 才改第 3 节

一次性排查过程不写进来，它不是规则。
