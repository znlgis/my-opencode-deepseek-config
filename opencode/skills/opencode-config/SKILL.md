---
name: opencode-config
description: Author and modify this repository's OpenCode v2 config — opencode.jsonc, agents, skills, commands, permissions. Use when editing opencode.jsonc, adding or changing an agent, writing a skill or command, adjusting model routing/permissions, or the task mentions "opencode config", "agent prompt", "SKILL.md", "command", or "permission".
---

# OpenCode Config Authoring (v2)
For the authoritative v2 shapes, read the schema in the local docs repo rather
than reconstructing them from memory — `packages/schema/src/config*.ts` is the
loader's own contract:
`C:\Users\Administrator\.local\share\opencode\repos\github.com\anomalyco\opencode@dev`.
This file only covers this repository's local conventions plus the traps already
paid for.

## Repository layout
| Path | Role |
| --- | --- |
| `opencode.jsonc` | Global config: model, permissions, plugins, agents, commands, compaction |
| `AGENTS.md` | Global rules auto-loaded into every agent's context |
| `agents/<name>.md` | One custom agent per file (frontmatter + system prompt) |
| `skills/<name>/SKILL.md` | On-demand skills, auto-discovered from the config dir |

## Hard constraints
- Only the natively multimodal `deepseek/deepseek-flash`, with its thinking variants `#low` / `#high` / `#max`. Never another model; the one model handles both text and visual input. A **variant** (`deepseek/deepseek-flash#low`) is a thinking mode of the allowed model, not another model.
- **v2-only, native keys.** This repo targets OpenCode v2 (the desktop app's bundled `opencode-cli.exe`, desktop **2.7.0** measured on 2026-12-31). OpenCode 1.18.x is not supported. Write the v2-native spellings — `plugins`, `providers`, `agents`, `commands`, `permissions`, `media` — never the v1 spellings (`plugin`, `provider`, `agent`, `command`, `permission`, `attachment`, `small_model`, `autoupdate`, top-level `subagent_depth`).
- **`opencode` is not on `PATH` (and any v1 binary there is the wrong one).** Measured 2026-12-31: `Get-Command opencode` returns nothing on this host; previously WinGet shipped **1.18.4** there, while the runtime in use is the desktop app's **2.7.0** (2026-12-31). Always invoke `"$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe"`; `opencode --version` → `1.18.4` means you are about to test the wrong thing.

## Target runtime: desktop v2 (CLI 2.7.0)

2.5.0–2.7.0: the verified scope is unchanged — config shapes for agent / compaction / plugin, the `normalize.ts` unsupported-key list, compaction, `settings.reasoningEffort` → `reasoning_effort`, `body.thinking`, and the `plugin.use` exact-source rule. `experimental.mcp_apps` is a valid static config key on 2.6.x and on 2.7.0; `experimental.side_threads` is a valid key only on 2.7.0 (the 2.6.7 registry has no such key). `ConfigExperimental.Info` spreads `ConfigFlag.registry` into its fields and the loader decodes each field from the config (`packages/schema/src/config.ts`). This repo still keeps a narrower allowlist — only `experimental.subagent_depth` and `experimental.policies` — and `scripts/validate-jsonc.js` rejects other experimental keys by convention. 2.6.6 / 2.6.7 / 2.7.0 (checked on the v2.6.7 and v2.7.0 tags, 2026-12-31): 2.7.0 removes the `webfetch` tool — URLs are fetched through Code Mode `fetch()`, still gated by the `webfetch` permission; built-in `explore` allows `execute` by default, so a custom agent that denies `execute` cannot fetch URLs (this repo's `agents/*.md` has no `execute` deny). It adds the `opencode_api` permission action for `fetch("opencode:///api/...")` (built-in `plan` denies it by default; cross-directory targets also check `external_directory`; this repo denies it globally). Ten experimental flags are removed across the two releases: 2.6.7 drops `codemode_wait`, `idle_compaction`, `identity_status` and `env_secrets` (and adds `litellm_gateways`), 2.7.0 drops `subagent_join`, `codemode_shell_timeout`, `opencode_api`, `compaction_jobs`, `litellm_gateways` and `no_project` and adds `tool_updates` / `side_threads`; leftover `experimental.<flag>` keys are silently ignored — a `false` opt-out no longer applies. Every top-level v2-native key is unchanged (32 keys including `$schema`), `packages/schema/src/permission.ts` and `packages/schema/src/config/{agent,command,compaction,experimental,model,plugin,policy,provider}.ts` are byte-identical, and the schema delta over 2.6.5→2.7.0 is 12 files (+46/−117): `config/flag.ts` (registry 29→26→22 keys; `ui = [full_codemode, mcp_apps, sidebar_multi_select, side_threads]`, `optInOnly = [todo, model_speeds]`, `localOnly = {}`; `subagent_depth` / `policies` stay outside the registry), `config.ts` (`Config.Patch` drops `experimental.env_secrets`), `env-secret.ts` deleted, the `EnvSecret` references removed from `event-manifest.ts` / `index.ts`, `model-compatibility.ts` (new `Model.ToolUpdate` / `compatibility.supportsToolUpdates`), `plugin.ts` (new `Plugin.GuiFile` / `GuiBundle.files`), `identifier.ts` (ID counter fix), and single-line edits in `automation.ts` / `config/warming.ts` / `schema.ts` / `shell-persistent.ts`. 2.6.6 was not inert either: schema `plugin.ts` (+13, `Plugin.GuiFile` / `GuiBundle.files`) and core `plugin.ts` / `plugin/service.ts` (+122/−5). 2.6.7 changed schema `config/flag.ts`, `config.ts` and deleted `env-secret.ts`, plus core `session/compaction.ts` (−154 lines, idle compaction removed), the deleted `tool/plugin/wait.ts` and `job.ts`, `aisdk.ts`, `model-resolver.ts`, `provider.ts`, `models-dev.ts` and `packages/ai/src/protocols/openai-chat.ts`. 2.7.0 rewired `packages/core/src/permission.ts` (+202/−86, `aliases` / `pathAliases`; the `opencode_api` permission check lives in `codemode/fetch.ts`, built-in `plan` denies it), core `config/plugin/{agent,command,policy,provider}.ts`, `session/compaction.ts`, `model-resolver.ts` and `aisdk.ts`. The only static top-level key added is `identities` (2.6.0; not used here), and `ConfigProvider.Info` gains `identity` / `discovery` (2.6.0; not used here). `provider.ts` adds speech/transcription/decision package entrypoints; `variant.ts` changes the SAP package map; `aisdk.ts`/`openai-chat.ts` are stream/protocol refactors that still carry `settings.reasoningEffort` → `reasoning_effort` and `body.thinking`. 2.4.5 adds provider `compatibility.requireSignature` (Anthropic-compatible thinking signatures; this repo uses OpenAI-compatible DeepSeek) and the session-last-run model fallback (`agent.model → SessionStore.lastModel → global fallback`); 2.4.6 adds the `experimental.server.pair` managed policy action (remote access; not used here); 2.5.0 tightens `plugin.use` (exact source for Git/URL plugins, wildcard allows no longer match, unparseable specs blocked whenever any `plugin.use` deny exists) — this repo has no `plugin.use` rules, so the pinned plugin still loads. 2.6.0 is the breaking release, concentrated in the Desktop (Electron→Rust/Rune), Psychoscript GUI plugin entrypoints, Web UI, and Code Mode layers; config shape, compaction, `settings.reasoningEffort`, `body.thinking`, and the `plugin.use` exact-source rule are unchanged. (Compared tag-by-tag on 2026-12-20 against v2.6.3 / v2.6.4 / v2.6.5 in the local reference repo; 2.6.4 / 2.6.5 changed no config schema, permission action, provider, aisdk, compaction or model-resolution code — only Desktop GUI, config/skill watcher fixes, tool descriptions/labels, transcription request schema (optional `images`) and Code Mode usage internals. Re-compared on 2026-12-31 against v2.6.5 / v2.7.0: compression symbols `RESERVE_SHARE = 0.15`, `keep: 15_000`, `inputWindow(limit)`, `OUTPUT_TOKEN_MAX = 256_000`, `OUTPUT_TOKEN_FALLBACK = 32_000` are unchanged.)

v2 loads `opencode.json`/`opencode.jsonc` through `packages/core/src/config/normalize.ts`: native keys decode directly, legacy keys (`command`, `agent`, `provider`, `permission`, `tools`, `plugin`, `attachment`, `reference`, `snapshot`, `autoupdate`, `autoshare`, `small_model`, `mode`, `disabled_providers`, `enabled_providers`) are migrated per key and merged with the native keys, and `logLevel`/`server`/`layout`/`subagent_depth` are dropped with a diagnostic.
This repo standardizes on the native path: keep every v1 key out of the file, so nothing is silently migrated or dropped.

### Native key map
| Concern | v2-native shape | Notes |
| --- | --- | --- |
| plugins | `plugins: [string \| {package, options}]` | string form in use |
| identities | top-level `identities` (v2.6.0) | static provider-identity key; not used in this repo |
| providers | `providers.<id>.models.<mid>.{settings, body, capabilities, cost, limit, variants}` | `settings` = **provider options** only (`timeout`, `chunkTimeout`, `compaction`, `encoding`, and provider-specific ones like `reasoningEffort`) — it is NOT a raw request body and NOT a place for DeepSeek's `thinking`/`temperature`; use `body` for those; `capabilities` = `{tools, input[], output[]}` (image input lives here); `cost` = ARRAY of `{input, output, cache: {read, write}}`; `limit.input` drives compaction; `variants` = `[{id, settings?, headers?, body?}]` selected as `model: <provider>/<model>#<id>` |
| agents / commands | `agents`, `commands` | inline overrides; file-based agents stay in `agents/*.md` |
| permissions | `permissions: [{action, resource, effect}]`, ordered, last-match-wins | v2 action names: `shell` (not `bash`), `subagent` (not `task`); `write`/`patch` normalize to `edit`. v2.4.0 adds `browser` (see Permissions below) |
| automations | `automations: bool` | v2.4.0: scheduled prompts / shell commands / Code Mode actions. Default true; set false to remove the tools. `experimental.automations` and `experimental.schedules` are removed — only the top-level key is read |
| media | `media.image.{auto_resize, max_width, max_height, max_base64_bytes}` | former `attachment` |
| compaction | `{auto: bool, background: bool, keep: {tokens}, buffer: int \| "20%"}` | `background` is v2.3.1+ (default true; an unused pre-written summary still bills); `prune`/`tail_turns`/`reserved`/`preserve_recent_tokens` are v1-only — do not add |
| subagent_depth | `experimental.subagent_depth` | top-level `subagent_depth` is dropped by v2 — never write it; other `experimental` flags (e.g. `mcp_apps`, `side_threads`) are valid static v2.7.0 keys, but this repo's allowlist keeps only `subagent_depth` / `policies` (`validate-jsonc.js` rejects the rest by convention) |
| skills | flat `string[]` of paths/URLs | not used here (config-dir skills are auto-discovered) |
| small_model | — | v2 expands it into the `title` agent; this repo pins `title` explicitly instead |

`settings.cache.ttl` (`Provider.CacheTTL`, e.g. `"5m"`/`"1h"`) is the new
provider knob found in v2.2.0. DeepSeek's context cache is automatic and its
pricing page exposes no client-side TTL, so this repo does not set it —
unverified against DeepSeek, not adopted.

`$schema` stays `https://opencode.ai/config.json` — the app itself writes that
URL even though the published schema only documents the v1 keys (observed
2026-10-07).

### Silent-failure traps
1. **Unknown keys are silently dropped.** Config and frontmatter loaders both
   drop keys they do not recognize — a file can look valid while a key does
   nothing. Every change gets verified against the live service (see below).
2. **YAML strictness (frontmatter).** v2's frontmatter parser is strict YAML;
   an unquoted `: ` in `description` aborts the parse, and the agent silently
   degrades to "whole file as system prompt + defaults" (no model, no steps,
   no permissions). Quote any description containing `: `.
3. **Permission order (last match wins).** Over the merged list
   [v2 defaults → global config → agent], put the catch-all `*` FIRST and
   every specific rule after it. A trailing catch-all silently shadows all
   rules above it.
4. **Inline `agents.<id>.permissions` are appended, never merged.** The config
   plugin pushes them onto the agent's list *after* the built-in agent rules
   and *after* the global `permissions` list, so they win — and a built-in
   lock-down can be silently defeated by the global list sitting under it
   (shipped bug: `title`/`summary` push `*:* deny`, but the global
   `skill:* allow` below re-opened the always-on skill roster). Re-assert any
   built-in deny you actually depend on.
5. **Skill frontmatter can take a skill off the roster.** `disable-model-invocation: true`
   (+ `metadata: { "opencode/autoinvoke": false }`) keeps the skill loadable by
   ID but drops it from `<available_skills>` — the way to stop paying a skill's
   name+description on every request while a command template still calls it.
6. **Agent overlays cannot carry provider settings.** An agent's `request` is
   `{headers, body}` only — there is no `settings` field. Provider settings
   resolve from the provider/model config, and a model **variant** is the only
   per-agent way to change one (`model: provider/model#variant-id`). For
   DeepSeek: the thinking toggle is a request **`body`** field
   (`{"thinking":{"type":"disabled"}}`), while effort belongs in
   **`settings.reasoningEffort`** — the only key the aisdk layer turns into the
   API's `reasoning_effort`. Writing `thinking`/`temperature` under `settings`,
   or `reasoningEffort` under an agent's `options`, is silently inert (the
   openai-chat protocol implements no such option). Shipped that way in 2026-10,
   fixed 2026-10-16 — do not reintroduce it.
7. **What `settings` *is* for.** Real provider settings: `timeout`,
   `headerTimeout`, `chunkTimeout` (defaults 300s / 900s; since 2.4.4 DeepSeek
   and Gemini use a 600s header timeout — DeepSeek has asked clients for the
   long chunk timeout because it can stream nothing for minutes while
   reasoning), `compaction`, `encoding`, plus provider-specific options.
   Anything else you put there is dropped by the protocol layer.
8. **`plugin.use` is exact-source for Git/URL plugins (v2.5.0).** A Git or URL
   plugin needs an allow rule for its exact source (`github:acme/plugin`,
   `git+https://…`); a wildcard allow no longer matches Git/URL sources, and an
   unparseable spec is blocked whenever any `plugin.use` deny exists. This repo
   pins `superpowers@git+…#v7.1.0` and sets no `plugin.use` rules; after adding
   any plugin policy, confirm it still loads with three layers of evidence:
   `debug config`'s `plugins` field, the cached
   `node_modules\superpowers\package.json` `version`, and the newest
   `opencode.log` `loading plugin … role=server` line (no `failed to load
   plugin` / `disabled plugin`). `plugin list` lists the server-activated plugin
   inventory plus config items with a `tui` entry; superpowers has no `tui`
   entry, so it shows up through the server inventory once activation finishes
   (`VERSION 522986d`, `SOURCE …#v7.1.0`). An empty result right after `reload`
   is async activation: retry later and fall back to the three evidence layers
   (docs/UPGRADE.md trap #31).

## Config key shapes (authoritative)
- **references** — alias → `{"repository" | "path", "branch"?, "description"?}`. `repository` takes a Git URL / host-path / `owner/repo` (+ `branch` to pin a ref); `path` takes relative / absolute / `~/`; `description` tells agents *when* to use it.
- **agents (inline)** — `"agents": { "build": { "model": "…" } }`; inline keys override file-based `agents/<name>.md`.
- **compaction** — `{ "auto": bool, "background": bool, "keep": { "tokens": n }, "buffer": n | "20%" }`. `keep.tokens` is the verbatim tail kept across a compaction; `buffer` is the headroom kept free below the model window (token count or a percentage); `background` (v2.3.1+) pre-writes the summary and defaults to true. Do NOT write the v1 names (`reserved`, `preserve_recent_tokens`, `prune`, `tail_turns`).
- **Environment escape hatches** — `OPENCODE_CONFIG_DIR` points at a custom config dir (searched like `.opencode`, loaded after it so it *overrides*); `OPENCODE_CONFIG` points at a single custom config file (loaded between global and project).

## Agent frontmatter (`agents/<name>.md`)
Only these keys are native. **A key outside this list is never itself a fatal state: the file's shape decides.** If the file contains any one v2-only key (`permissions`, `request`, `system`, `disabled`), it stays on native decode and each unknown key is only warning-logged and silently dropped. Only a pure-v1 file (no v2-only key) routes the whole file through the V1→V2 migration path (`core/config/plugin/agent.ts`), so treat the list below as the whitelist to stay on:

| Key | Convention |
| --- | --- |
| `description` | When to use this agent (drives routing + @-menu) |
| `mode` | `primary` \| `subagent` \| `all` |
| `model` | `deepseek/deepseek-flash` (natively multimodal, thinking off) \| `deepseek/deepseek-flash#low` \| `deepseek/deepseek-flash#high` (thinking variants) \| `deepseek/deepseek-flash#max` (escalation-only read-only agents) |
| `steps` | step budget; heavier agents get more |
| `color` | "#RRGGBB" |
| `hidden` | optional: hide from @-menu |
| `disabled` | optional: remove the agent |
| `permissions` | optional ordered ARRAY `[{action, resource, effect}]`; read-only agents (`oracle`, `reviewer`, `explore`, `librarian`) set `{action: edit, resource: "*", effect: deny}` + a read-only `shell` allowlist. `explore` is the one exception: it additionally allows `edit` on `.opencode/codemap.md`, its codemap cache (an exact location-relative path; no leading wildcard is needed) |
| `request` | optional `{headers, body}` overlay — **no `settings`**, so no provider setting can live here |
| `system` | supported but not used here (the prompt body *is* the system prompt) |

- **Never write** `options`, `permission`, or a top-level `temperature` (the v1
  spellings): any one flips the file onto the migration path — `options`
  additionally ends up in `request.body`, where a camelCase `reasoningEffort`
  is not the `reasoning_effort` DeepSeek reads. 2.4.3+ accepts `name` as an
  agent-ID override; `variant` is folded into the model suffix by
  `joinLegacyVariant`. This repo keeps the ID in the filename and the tier in
  the `#low`/`#high`/`#max` suffix, so neither is written. This is the
  2026-10-16 fix; all 12 agents are native now (verified rule-identical to the
  pre-migration map form).
- `permissions` order **is** the policy (last match wins). Put the `"*"` deny
  first, then the allowlist. v2 action names are `shell`/`subagent`/`edit`
  (not `bash`/`task`/`write`); `subagent` rules are matched against the target
  agent id (`subagent.ts` evaluates `Permission.evaluate("subagent", agent.id, …)`).
- Each prompt references `AGENTS.md` (not restating it) plus a short thinking-tier note (thinking-off cheap tier vs `#low` routine tier vs `#high` deep tier vs `#max` escalation-only tier).

## Skill file format (`skills/<name>/SKILL.md`)
- One folder per skill; file must be `SKILL.md` (uppercase).
- Frontmatter requires `name` (kebab-case, matches folder) and `description` stating **what** and **when**, front-loading trigger keywords.
- Names must be unique across all sources (this repo + `superpowers`); check collisions before naming.

## Commands (`opencode.jsonc` → `commands`)
```jsonc
"commands": {
  "name": {
    "description": "Shown in the command menu",
    "agent": "<agent name>",
    "template": "Instruction sent as the user message."
  }
}
```

- `template` inlines live shell output with `!`, run at invocation and injected:
  ```jsonc
  "template": "Current status:\n!`git status --short`\nNow stage and commit."
  ```

## Permissions (`opencode.jsonc` → `permissions`)
- Both the root config and agent frontmatter write the native ordered array of `{action, resource, effect}`; they resolve with last-match-wins semantics.
- Default-ask, not default-allow: `evaluate` is last-match-wins (`findLast`), so the `"*"` `ask` catch-all MUST be the FIRST rule — every later specific rule then overrides it, and any unmatched destructive variant still falls through to a human. `shell` shares that `ask` fallback, so unmatched commands always go to manual approval. Never append a catch-all — a trailing one silently shadows every rule above it.
- `deny` `.env*` reads (except `.env.example`); deny private keys and credential files (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_*`, `.ssh/id_*`, `*.npmrc`, `*.pypirc`, `*.git-credentials`, `*.netrc`); `ask` on destructive shell (`rm -rf`, `git push -f`, `git reset --hard`, PowerShell/cmd equivalents) and `external_directory`. Cover shell variants (Unix + Windows) so guards can't be bypassed. `read` rules govern the read tool only — allowed shell commands such as `rg` are a separate action and not a sandbox.
- v2.4.0's built-in browser tool set (read/drive signed-in pages) is denied globally with `{action: "browser", resource: "*", effect: "deny"}`. The desktop browser pane remains usable manually; add a per-agent allow only for a task that genuinely needs agent browsing, and remember the validator now treats `browser` as an overlap action. v2.7.0 adds `{action: "opencode_api", resource: "*", effect: "deny"}` for `fetch("opencode:///api/...")` — this repo denies it globally too, placed immediately before the `browser` rule so `browser` stays the last permission entry.

## Verification (desktop v2)
- `opencode-cli.exe debug config` / `debug agents` / `plugin list` are **service-bound**: they read the running desktop service, NOT the CLI process env — a temp-dir experiment won't show up there.
- `debug config` prints an **array of entries** — `{type: "document", path, info}` per config file plus `{type: "directory", path}` markers. Read `info` of the document entry; `debug agents` prints the fully merged, permission-expanded agent list (that is the honest evidence, since unknown keys are dropped silently).
- Capture both as UTF-8 or the multi-byte content corrupts the JSON:
  `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8` before the call, `| Set-Content -Encoding utf8 <file>` after it.
- `reload` is present on **2.7.0** (`opencode-cli.exe --help` lists it; absent in 2.0.27, restored in 2.1.0; re-checked 2026-12-31). v2.4.4+ reloads config only when a file that feeds it changes — editing a skill does not trigger a full config reload; run `reload` after `sync-config.ps1`, and use `service restart` when a forced restart is needed.
- Edit loop: change files → `node scripts/validate-jsonc.js` → `.\scripts\sync-config.ps1` → re-run `debug config`/`debug agents` and compare.
- The validator has a mutation matrix: `node scripts/falsify-validate.js --run` (32/32 traps: 23 auto / 9 manual; 55/55 automated checks killed: 23 auto + 32 extra). A green validator alone is not evidence; the matrix proves every automated check can fail. Refresh `docs/TRAP-COVERAGE.md` with `--report --write` and verify it with `--check-report` after editing the matrix.
- **When the desktop app lags the release**, validate the same config with the standalone CLI from the GitHub release: `opencode.exe --standalone debug config` / `--standalone debug agents`. This reads the same `~/.config/opencode` and reports the config the 2.7.0 loader sees, without touching the running desktop service (the service remains service-bound).
- `plugin check` / `plugin update` inspect and move package plugins; the repo keeps an explicit tag pin instead, so treat those as diagnostics only. v2.4.0 auto-updates only floating refs (`@latest`, ranges, branches, `semver:`); an exact tag or commit — this repo's pin — still updates only by hand.
- The 1.18.x line is out of scope; do not verify against it.

## Before you finish
1. Re-read every changed file end-to-end.
2. Run `node scripts/validate-jsonc.js`.
3. If `scripts/validate-jsonc.js` or `scripts/trap-coverage.json` changed, run `node scripts/falsify-validate.js --run` and `node scripts/falsify-validate.js --check-report`.
4. Keep `README.md` and `README.en-US.md` in sync — same section order and counts, both CRLF.
5. Confirm no third model. `validate-jsonc.js` enforces the key whitelist for the JSONC config and every `opencode/agents/*.md` frontmatter, requires every effort variant to restate `body.thinking.type: "enabled"`, resolves agent `model` references and command/`default_agent` agent names, checks skill allows against the local + wired-superpowers roster, and compares README heading levels. Note the lint is deliberately stricter than runtime: at runtime an unknown key in a file that also has a v2-only key is only warning-logged and dropped, while the lint rejects it — do not read a lint pass as proof the file was parsed natively, and do not loosen the lint to match the drop behavior.
6. After changing a plugin or a `plugin.use` policy, confirm `superpowers` still loads at the pinned tag (v2.5.0's exact-source rule) with three layers of evidence: `debug config`'s `plugins` field, the cached `node_modules\superpowers\package.json` `version`, and the newest `opencode.log` `loading plugin … role=server` line (no `failed to load plugin` / `disabled plugin`). `plugin list` lists the server-activated plugin inventory plus config items with a `tui` entry; superpowers has no `tui` entry, so once activation finishes it appears as `superpowers 522986d superpowers@…#v7.1.0`. An empty result right after `reload` is async activation, not a missing plugin — retry later and fall back to the three evidence layers (docs/UPGRADE.md trap #31).
