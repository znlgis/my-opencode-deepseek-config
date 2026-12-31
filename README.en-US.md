# My OpenCode × DeepSeek Config

[简体中文](README.md) | **English**

**OpenCode v2 × DeepSeek Optimal Config** — a configuration scheme that keeps a single model, `deepseek/deepseek-flash`, and splits agent roles by thinking tier within OpenCode v2's multi-agent framework. Core philosophy: **token efficiency first — the best development results at the lowest context cost**.

## Current Configuration Overview

- Default primary agent: `orchestrator`
- Sole model: `deepseek/deepseek-flash` (V4.1-Flash-1214, natively multimodal); agents differ only by thinking tier — default (thinking off) / `#low` / `#high` / `#max`
- Agent nesting: `experimental.subagent_depth: 2` (v2-native key; the v1 top-level `subagent_depth` is dropped by v2 and no longer written. Exactly covers the deepest chain in use, `orchestrator → light-orchestrator → oracle`; every other file-based subagent is denied delegation, so a deeper level only widens the token-amplification surface)
- Session sharing: off (`share: "disabled"`)
- Permission baseline: `read` allowed by default, `shell` set to `ask` (unmatched commands go to a human; dangerous patterns are not enumerated); sensitive `.env`-type files `deny`; private keys and credential files (`*.pem` / `*.key` / `*.p12` / `*.pfx` / `id_*` / `.ssh/id_*` / `*.npmrc` / `*.pypirc` / `*.git-credentials` / `*.netrc`) `deny`; external directories `ask`; read-only agents get shell rules (deny all by default + allow read-only subcommands only); v2.4.0's `browser` action is denied globally (agents may not drive signed-in pages), v2.7.0's `opencode_api` action (Code Mode's `fetch("opencode:///api/...")`) is denied globally too, and `automations: false` disables scheduled background work
- Context compression: **built-in compaction only** (opencode.jsonc) — `limit.input` declares the working window, and it fires at `limit.input − compaction.buffer` (`616000−65536=550,464` tokens, ~55.05% of the 1M window), keeping a verbatim tail of `keep.tokens: 98560`; the formula comes from deepseek-harness v0.3.0-rc.4 `compaction-basic` (threshold = min(0.8W, W−O−65536), retain = 0.16×(W−O)), with W = `limit.context`, O = `limit.output` taken from the DeepSeek API docs (1M context / 384K max output); the harness default request output cap and opencode 2.7.0's output clamp are both 256,000 (`limit.output` above that does not take effect); `compaction.background: false` (the v2.3.1+ switch, default `true`) avoids paying for a pre-written summary that is never used; the v1 spellings (`prune`/`tail_turns`/`reserved`/`preserve_recent_tokens`) do nothing on v2 and were removed (the v1 `reserved` maps to v2 `buffer`); no third-party compression plugin
- Global rules: `AGENTS.md` (core principles, task rejection contract, self-verification, anti-patterns, etc.; context/token discipline in `AGENTS.md`)
- Skills: **24** `SKILL.md` skills under `skills/`, loaded on demand via the native `skill` tool; each agent then trims the roster with a `skill` permission allowlist (the roster's name+description is an **always-on** per-turn cost, so it is kept minimal by role)
- Commands: **18** shortcut commands (agent routing / operations / inline / spec), see below
- Plugins: `superpowers` only (git URL pinned to tag `#v7.1.0`, loaded via the v2-native `plugins` array) — pure skill injection with **no model-mapping capability**, so model routing happens only at the agent layer (the skill → agent → tier table lives in `AGENTS.md`'s Plugins section); the pin keeps the prefix byte-stable and prevents drift from auto-updates. v2.4.0 auto-updates only floating refs (`@latest`/ranges/branches); an exact tag still updates only by hand. Since v2.5.0, `plugin.use` matches Git/URL plugins only by exact source; this repo sets no `plugin.use` rules, so the pinned plugin still loads. Subagent child sessions receive no bootstrap injection, so delegation chains don't pay that always-on cost.

## DeepSeek Model Configuration

### Prerequisites

- OpenCode v2 (desktop app's bundled CLI **2.7.0**, verified 2026-12-31; 1.18.x and older are **no longer supported**)
- **Runtime caveat**: there is no `opencode` on `PATH` on this host any more (`Get-Command opencode` is empty; the former WinGet install was **1.18.4**, v1 — never use it, as it runs the v1 loader which does not understand the v2-native keys). For headless runs use the desktop app's bundled CLI (path in the Install and Start ⚠️ note)
- DeepSeek API key: request one at [platform.deepseek.com/api_keys](https://platform.deepseek.com/api_keys)
- Background subagents (since v2.3.0 every `subagent` delegation **always runs in the background**: the call returns a `sessionID` immediately and the child reports back to the parent when idle); no environment variable is needed — the old `OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS` flag is obsolete

### Option 1: Interactive TUI Setup (Recommended)

```bash
opencode
# In TUI enter: /connect → select DeepSeek → paste API Key
# Then: /models → select deepseek-flash
```

The API key is automatically persisted to `~/.local/share/opencode/auth.json`.

### Option 2: Environment Variable

Windows PowerShell:
```powershell
$env:DEEPSEEK_API_KEY="sk-your-key-here"
opencode
```

Permanent setup: add `DEEPSEEK_API_KEY` to your system environment variables.

### Provider Configuration Reference

```jsonc
{
  "model": "deepseek/deepseek-flash"
}
```

This config keeps only `deepseek-flash` and splits thinking at the `providers` layer with **variants**: the default tier disables thinking and pins `temperature: 0` (fastest, cheapest), while the three non-default variants `#low`/`#high`/`#max` turn thinking on and set `settings.reasoningEffort` to `low`/`high`/`max`. `deepseek-flash` is the merged V4.1-Flash-1214 model — the former text-only and vision variants are now one natively multimodal model, so it declares `capabilities` (image input). Example (v2-native keys):

```jsonc
"providers": {
  "deepseek": {
    "models": {
      "deepseek-flash": {
        "body": {
          "thinking": { "type": "disabled" },
          "temperature": 0
        },
        "capabilities": {
          "tools": true,
          "input": ["text", "image"],
          "output": ["text"]
        },
        "variants": [
          { "id": "low",  "settings": { "reasoningEffort": "low" },  "body": { "thinking": { "type": "enabled" } } },
          { "id": "high", "settings": { "reasoningEffort": "high" }, "body": { "thinking": { "type": "enabled" } } },
          { "id": "max",  "settings": { "reasoningEffort": "max" },  "body": { "thinking": { "type": "enabled" } } }
        ]
      }
    }
  }
}
```

> `thinking`/`temperature` must live under `body`: `settings` carries provider options only (`timeout`/`chunkTimeout`/`reasoningEffort`, …), and keys placed there are silently dropped.

> **Model ID naming convention**: `provider_id/model_id`, with variants as a `#` suffix. This repo has exactly `deepseek/deepseek-flash`, `deepseek/deepseek-flash#low`, `deepseek/deepseek-flash#high`, and `deepseek/deepseek-flash#max`.

### v2-native keys (the only dialect this repo writes)

This repo is an **OpenCode v2-only config** and writes only v2-native keys: `plugins` (not `plugin`), `providers`/`models` (not `provider`), `agents`/`commands` (not `agent`/`command`), `permissions` (ordered `{action, resource, effect}`, not `permission`; the action names are `shell`/`subagent`, not `bash`/`task`), `media.image` (not `attachment`), nesting depth as `experimental.subagent_depth`, and compaction as `{auto, background, keep, buffer}` (`background` is the v2.3.1+ switch; `prune`/`tail_turns`/`reserved` are v1 spellings v2 does not read). If any v1 trigger key appears (`provider`/`agent`/`command`/`plugin`/`permission`/`tools`/`attachment`/`small_model`, …), v2.4.0 migrates it per key and merges the result with the native keys (while `logLevel`/`server`/`layout`/top-level `subagent_depth` are dropped with a diagnostic) — no error, but the config that actually runs no longer matches what this document describes.

> `$schema` stays `https://opencode.ai/config.json` (the URL the v2 app itself writes).

## Install and Start

```powershell
# 1. Clone
git clone https://github.com/znlgis/my-opencode-deepseek-config.git

# 2. Point opencode at this repo's config directory (current session)
$env:OPENCODE_CONFIG_DIR = "D:\path\to\my-opencode-deepseek-config\opencode"

# 3. API key (or run /connect in the TUI after launch)
$env:DEEPSEEK_API_KEY = "sk-your-key-here"

# 4. Start
opencode
```

Permanent (Windows):

```powershell
[Environment]::SetEnvironmentVariable("OPENCODE_CONFIG_DIR", "D:\path\to\my-opencode-deepseek-config\opencode", "User")
```

Linux / macOS: append `export OPENCODE_CONFIG_DIR="$HOME/path/to/my-opencode-deepseek-config/opencode"` to `~/.bashrc` or `~/.zshrc`.

**Alternative**: symlink `opencode/` into the global config path — on Windows (admin required) `New-Item -ItemType SymbolicLink -Path "$env:USERPROFILE\.config\opencode" -Target "<repo>\opencode"`, on Linux/macOS `ln -s <repo>/opencode ~/.config/opencode`.

Three self-checks after launch: `/models` shows `deepseek/deepseek-flash` (`opencode-go/deepseek-flash` / `opencode/deepseek-flash` when synced with `-Provider opencode-go`/`opencode`); the agent list has all 12 custom agents; describe any task in plain language and `orchestrator` classifies and routes it (to skip routing, use `/quick`, `/deep`, `/review`, … directly).

> **⚠️ Must run on OpenCode V2.x**: there is no `opencode` on `PATH` on this host any more (the former WinGet `opencode.exe` was the v1 **v1.18.4**, never use it), while the runtime actually in use is the desktop app **v2.7.0** and its bundled CLI `"$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe"`. Launching under v1 runs the v1 loader against this v2 config, and none of the routing, permission, compaction or roster behavior described here holds; for headless runs use that CLI.

After editing repo files, sync them (`~/.config/opencode` is an independent copy, not a symlink):

```powershell
.\scripts\sync-config.ps1              # -Src overrides the source dir; defaults to DeepSeek official (or the saved -Provider)
```

**Switching the API provider**: the default is still the official DeepSeek API; `-Provider` switches the copy written to `~/.config/opencode` to OpenCode Go or OpenCode pay-as-you-go. The repo's `opencode/` template stays DeepSeek-official:

```powershell
.\scripts\sync-config.ps1 -Provider deepseek       # default: DeepSeek official API (DEEPSEEK_API_KEY)
.\scripts\sync-config.ps1 -Provider opencode-go    # OpenCode Go subscription (/connect OpenCode sign-in or OPENCODE_API_KEY)
.\scripts\sync-config.ps1 -Provider opencode       # OpenCode pay-as-you-go (OPENCODE_API_KEY)
```

- Non-default profiles rewrite model references from `deepseek/deepseek-flash...` to `<provider>/deepseek-flash...`; the local model key stays `deepseek-flash` (`modelID` maps it to the platform catalog model `deepseek-v4.1-flash`). `#low` / `#high` / `#max` use the platform catalog's reasoning-effort variants; the base tier uses the platform default settings (no DeepSeek-native `body.thinking` toggle is injected).
- The choice is stored in `~/.config/opencode/.sync-provider`; later syncs that omit `-Provider` reuse it, and passing `-Provider` explicitly switches.
- After copying, the script invokes the desktop `opencode-cli` `reload` so the config takes effect (falling back to `service restart`; `-WhatIf` writes nothing, deletes nothing and skips reload; `-NoReload` skips reload).

The sync excludes `node_modules`/`.git`/package manifests and lockfiles; stale-file cleanup inside `skills/` and `agents/` is driven by the git index plus full history, so a `git rm`-staged deletion is removed from the global directory even before it is committed.

## Model Division of Labor

**Why `deepseek-flash` is the only model** (the config was consolidated right after opencode v2 went GA):

- **Everyday development is not bounded by the model's ceiling.** Reading code, editing files, running tests, writing docs, reviewing a diff — these want speed, reliability and low unit cost, not maximum reasoning. Paying pro rates for them buys no matching output.
- **Flash is where every vendor is concentrating investment.** Competition is clustered at this tier, so capability at a given price is still climbing fast; pinning the config to flash means riding the fastest-moving curve.
- **Pro's capability and price both overshoot daily work.** It serves a minority of hard problems, while a config pays for every ordinary call — keeping a pricier model resident for the occasional hard task is the wrong cost structure.
- **When more reasoning is needed, the same model supplies it via a thinking tier.** `#high`/`#max` deepen reasoning through reasoning tokens: cost is incurred per task and grows linearly at the output rate, with no second price sheet and no second cache prefix.
- **The trade-off is stated, not hidden: ceiling in exchange for cost.** On extreme problems flash may need one more round or an escalation to `#high` or even `#max` instead of landing in one shot — and that cost falls on a minority of tasks rather than taxing every ordinary call.

This repo uses exactly **one model**, `deepseek/deepseek-flash`, and introduces no other model. Agents differ along a single dimension — the **thinking tier** — expressed as model variants:

| Tier | Model reference | Mechanism | Typical agents |
| --- | --- | --- | --- |
| Cheap (trivial) | `deepseek/deepseek-flash` | body `{"type":"disabled"}` + `temperature: 0` | `orchestrator`/`explore`/`librarian`/`vision` |
| Low (routine) | `deepseek/deepseek-flash#low` | thinking on + `settings.reasoningEffort: low` | `light-orchestrator`/`consultant`/`ui-builder` |
| Deep | `deepseek/deepseek-flash#high` | thinking on + `settings.reasoningEffort: high` | `planner`/`deep-worker`/`solo` |
| Top (escalation) | `deepseek/deepseek-flash#max` | thinking on + `settings.reasoningEffort: max` | `oracle`/`reviewer` (escalation-only, read-only) |

Thinking strength is driven by two **request parameters**, both declared at the **model layer** in `opencode.jsonc`; agents only choose a model reference and write no thinking parameters at all:

- **thinking toggle** — `{"thinking":{"type":"enabled"|"disabled"}}`, a **request BODY field**. The default tier is off (cheapest); `#low`/`#high`/`#max` turn it on.
- **thinking effort** — `{"reasoning_effort":"low"|"high"|"max"}`, driven by the **provider setting** `settings.reasoningEffort` (camelCase in config, snake_case on the wire) — the only path the aisdk layer turns into `reasoning_effort`.

> **Checked against the official guide (2026-12-31, `guides/thinking_mode`)**: ① thinking is **on by default with effort `high`** — so only the default tier (explicit `disabled`) actually saves reasoning tokens: `#high` merely spells out the default, `#low` is the only rung below it, and `#max` is the only rung above it. There is no medium effort: `minimal`→low, `medium`/`xhigh`→high, `max`/`ultra`→max. ② Thinking mode **does not support** `temperature`/`presence_penalty`/`frequency_penalty` — passing them raises no error and has no effect, so the `temperature: 0` in the table binds only on the default tier while `#low`/`#high`/`#max` inherit it inertly. ③ `top_p` is the opposite: on `deepseek-flash` it applies only with thinking on (valid range 0.95–1.0, values below are treated as 0.95), and is pinned to 1.0 with passed values ignored when thinking is off — so this config sets no `top_p`. ④ When a request carries `tools`, every historical `reasoning_content` must be sent back or the API returns 400; opencode forces the replay for all deepseek models (`requireReasoning` in `ai/src/protocols/openai-chat.ts`), so nothing extra is needed here.

> **⚠️ Spelling trap (measured 2026-10-16)**: `thinking`/`temperature` under `settings` are inert (the openai-chat protocol implements no such option), and `reasoningEffort` under an agent's `options` is inert too (`options` only reaches `request.body`, and camelCase is not the `reasoning_effort` the API reads). Both must live at the **model layer**: the toggle in `body`, the effort in `settings`. Before the fix flash ran with thinking on all along, paying reasoning tokens on every step.

**Cost structure**: all four tiers share flash's single price sheet (in 0.15 / out 0.60 / cache_read 0.003 USD per 1M, off-peak) — no model premium. A tier difference shows up only in the **number of reasoning tokens**, which bill at the output rate. "Escalating" therefore buys more output tokens, not a more expensive unit price — deep work no longer pays a 4.4× input premium. **Step count multiplies that bill**: effort is paid per step, so running `#max` on a writer that takes thirty steps means paying the top rate thirty times. The top rung therefore goes only to short, few-step read-only escalation agents (`oracle`/`reviewer`); writers stop at `#high`, and thinking off is for pure transduction and routing, where added reasoning buys nothing.

> **Not yet verified (re-checked 2026-11-29)**: the actual reasoning depth and reasoning-token delta of `reasoningEffort` at `low`/`high`/`max` on flash are still unmeasured — the tier only changes the reasoning-token count, which this repo estimates linearly at the output rate. Re-check with one `/deep-review` run on a machine that holds DeepSeek credentials.

### Routing Strategy

- **Trivial → thinking off**: well-defined light tasks — search, lookup, consultation, UI, exploration, doc retrieval — go to the default tier (cheapest)
- **Routine-nontrivial → `#low`**: lightweight multi-file work, single-file edits, approach discussions and UI work use `deepseek/deepseek-flash#low` (thinking on + effort `low`) — `light-orchestrator`/`consultant`/`ui-builder`
- **Deep/uncertain → `#high`**: planning, deep reasoning and heavy multi-file implementation use `deepseek/deepseek-flash#high` (thinking on + effort `high`, the upstream default) — `planner`/`deep-worker`/`solo`
- **Escalation-only → `#max`**: reserved for the two read-only escalation agents — `oracle` (root-cause analysis) and `reviewer` (critical/security review), thinking on + effort `max`
- **Code review → `#low` first pass, `#max` escalation**: `/review` runs a `#low` first pass (Abbreviated path) by default and delegates to `reviewer` (`#max`) only when an escalation trigger fires; `/deep-review` forces a full `#max` review
- **Vision owns multimodal**: only when the user explicitly provides an image/screenshot or explicitly asks, route to the `vision` agent (`deepseek-flash`, natively multimodal). **Vision input is opt-in**: non-visual tasks never attach images, generate images, or invoke vision (enforced as a hard constraint in `AGENTS.md` → "Constraints"); attachments are first resized by `media.image` to 1600px / 2MiB to avoid wasting base64 bytes
- **Automatic escalation**: escalation always means **switching agents**, never raising one agent's effort — when a thinking-off or `#low` agent can't handle a task, it hands it to a stronger agent with full context: writers to `#high` (`planner`/`deep-worker`/`solo`), root-cause/review work to `#max` (`oracle`/`reviewer`)

**Model resolution chain (re-checked against the v2.7.0 source on 2026-12-31)**: the effective model resolves in priority order — ① `-m` / the stored session model (written by the desktop picker) wins first; ② otherwise the selected agent's `model` applies: subagent/child sessions (including `/` commands: a command bound to a subagent-mode agent **spawns a child session** at that agent's tier, e.g. `/deep`→`#high`, `/quick`→`#low`, leaving the current session model untouched), the title/summary/compaction one-shot calls, the desktop App's per-agent default for new sessions (build/plan/orchestrator → flash), and a main session with no stored model (the default agent `orchestrator` = flash; `--agent solo` uses `#high`); ③ the model this session last ran on (v2.4.5+, `SessionStore.lastModel`; keeps the session from drifting when the first two layers are absent); ④ the global `config.model` only falls back when none of the first three layers applies. Headless `opencode run` without `-m` starts a session with no stored model, so it uses the selected agent's model; pass `-m deepseek/deepseek-flash#high` to pin a thinking tier. In the desktop App you switch via the model picker (your pick is remembered).

Usage examples: "how does this library work?" → thinking off (librarian); "add an export feature to the user module" → `#high` (planner); "what's the root cause of this login error?" → `#max` (oracle); `/review` → `#low` first pass (small diffs report directly); `/review #123` (large diff / trust boundary) → first pass then `#max` escalation.

#### Two-Tier Code Review (Lightweight Review)

| Tier | Model | Executor | Coverage |
| --- | --- | --- | --- |
| Tier 1 (default) | `deepseek/deepseek-flash#low` | `light-orchestrator` (`/review`) | Abbreviated path: ≤8 logic files and ≤300 effective lines, no high-stakes trigger |
| Tier 2 (escalation) | `deepseek/deepseek-flash#max` | `reviewer` (`/deep-review` or auto-escalation) | Full path, a high-stakes trigger, or a Tier-1 critical/major needing cross-file confirmation |

Escalation triggers (any one): the path is Full (large diff or high-stakes regex hit); Tier 1 found a critical/major it cannot confirm from the diff alone; the diff touches a trust boundary (also load `security-review`); the user explicitly asked for a deep review.

A Tier-1 report is a **complete review**, not a preview — a clean result is never escalated merely to double-check. On escalation, Tier-1 findings are passed as **unverified leads** so the `#max` tier confirms rather than re-derives them, avoiding duplicate token spend.

### Cost Comparison

Prices are taken from `providers.deepseek.models` in `opencode.jsonc` (USD per 1M tokens; **re-verified item-by-item against the official pricing page on 2026-12-31**, off-peak rates). Peak hours are exactly double: 01:00–04:00 and 06:00–10:00 UTC Mon–Fri, excluding Chinese public holidays (= 09:00–12:00 and 14:00–18:00 Beijing); all other hours, weekends and Chinese public holidays are off-peak. `cache_write` has no standalone official price and is mapped from the cache-miss input rate:

| Model | Input | Output | Cache hit (cache_read) | Cache write (cache_write) |
| --- | --- | --- | --- | --- |
| `deepseek-flash` | 0.15 | 0.60 | 0.003 | 0.15 |

Two cost levers:

- **Thinking tier**: all four tiers bill at the same unit price; the only difference is the number of reasoning tokens (billed at the output rate) — escalating spends more output tokens, not a higher unit price.
- **Prompt cache**: `cache_read` is **50×** cheaper than the input price (0.003 vs 0.15). This config's byte-stable prefix + volatile-zone discipline (see `AGENTS.md`) exists precisely to maximize the cache-hit rate.

**Typical session cost estimate** (assume 200K input tokens, 150K cache hits, 30K output):

| Tier | Cache hit | Input miss | Output | Total |
| --- | --- | --- | --- | --- |
| thinking off | 150K × 0.003 = $0.0005 | 50K × 0.15 = $0.0075 | 30K × 0.60 = $0.018 | **≈ $0.026** |

`#low` / `#high` / `#max` add only the extra reasoning tokens on top of the same visible token volume, billed linearly at the output rate. Use `scripts/estimate-cost.js` to estimate from actual token counts.

#### Thinking-Tier Cost Comparison

Reviewing a 300-effective-line local diff (assume 60K input tokens, 45K cache hits, 8K visible output; `#low` adds 2K and `#max` adds 4K reasoning tokens, both billed at the output rate):

| Tier | Cache hit | Input miss | Output (incl. reasoning) | Total |
| --- | --- | --- | --- | --- |
| `#low` (`/review` first pass, +2K reasoning) | 45K × 0.003 = $0.0001 | 15K × 0.15 = $0.0023 | 10K × 0.60 = $0.0060 | **≈ $0.0084** |
| `#max` (`/deep-review`) | 45K × 0.003 = $0.0001 | 15K × 0.15 = $0.0023 | 12K × 0.60 = $0.0072 | **≈ $0.0096** |

**Conclusion**: with one model, the gap between the two review tiers is not a "model unit price" but the extra reasoning tokens — on the same input base `#max` costs about 14% more ($0.0084 → $0.0096), far below the 3.7× pro premium of the two-model era. The reasoning-token count is an assumption; re-measure with `scripts/estimate-cost.js` on a machine holding DeepSeek credentials.

## Agent Structure

### Primary Agent

| Agent | Model | Role |
| --- | --- | --- |
| `orchestrator` | flash | Default entry point: intent classification routing (Routing Table) + model-aware routing + fallback chains |
| `solo` | flash#high | Single-model inline executor: zero delegation, no background helpers, all work done inline on flash's `#high` tier in the current session |

> `solo` is the second primary agent: `{action: subagent, resource: "*", effect: deny}` (zero delegation — spawns no subagents), an explicit `model: deepseek/deepseek-flash#high` (pinned to `#high` throughout), and no build/plan built-in helpers (their configured tier binds only child sessions and one-shot calls — the main session never follows it, so mixing them would break the single-model guarantee). Analysis, planning, implementation, and verification all happen inline in the current session.

### Subagents

| Agent | Model | Permission | Role |
| --- | --- | --- | --- |
| `planner` | flash#high | read-write | Planning, architecture, task breakdown |
| `deep-worker` | flash#high | read-write | Heavy implementation, multi-file changes, complex debugging |
| `oracle` | flash#max | **read-only** | Root-cause analysis, deep code understanding |
| `reviewer` | flash#max | **read-only** | Review escalation tier: Full path / high-stakes trigger / confirming cheap-tier first-pass leads |
| `ui-builder` | flash#low | read-write | Frontend and UI tasks |
| `consultant` | flash#low | read-write | Approach discussions, best-practice advice |
| `explore` | flash | **read-only** (only `.opencode/codemap.md` is writable) | Codebase search, parallel exploration |
| `librarian` | flash | **read-only** | Documentation lookup, web search |
| `light-orchestrator` | flash#low | read-write | Lightweight tasks, single-file edits |
| `vision` | flash | read-write (shell denies all by default; allows `git status/diff/log/show` and `rg`; the four `python`/`py` `vision-prep/scripts/*` calls are `ask`) | Multimodal: images/screenshots/charts/UI mockups |

> `deep-worker` and `light-orchestrator` follow a "no research, no delegation" principle — they execute, not explore; context is provided by the orchestrator; the sole exception is `light-orchestrator`'s two escalation paths — `oracle` (read-only analysis) and `reviewer` (`#max` review), serving `/simplify` and `/review`. `deep-worker` also carries a "What you DON'T handle" rejection contract: trivial single-file edits → refuse (route to `light-orchestrator`), pure research/lookups → refuse (route to `oracle`/`explore`), anything a cheaper tier can finish → refuse (this tier pays reasoning tokens on every step).
>
> Read-only agents (`oracle`/`reviewer`/`explore`) are truly read-only: `edit: deny` + a shell allowlist (deny all by default, allow only read-only subcommands such as `git status/diff/log/show/blame/grep` and `rg`; `oracle`/`reviewer` additionally allow `node scripts/*` (`reviewer` also `npm test*`), `gh pr view/diff`, `gh issue view`, and `gh api` to support `/review` replies). `explore` is the sole exception, additionally allowed to write `.opencode/codemap.md` (its codemap cache). `librarian` is stricter: the `shell` ruleset denies everything by default, with no shell allowlist at all.
>
> Each agent carries a `skills` allowlist (deny by default + allow by role, to prevent loading heavyweight skills): `orchestrator` → `grilling`; `planner` → `spec-workflow`/`codebase-design`/`writing-plans`; `deep-worker` → `remove-deadcode`/`spec-workflow`/`git-release`/`to-tickets`/`triage`/`git-master`/`resolving-merge-conflicts`/`opencode-config`/`writing-for-agents`/`diagnosing-bugs`/`codebase-design`/`domain-modeling`/`test-driven-development`/`verification-before-completion`/`video-studio`; `oracle` → `reflect`/`diagnosing-bugs`; `reviewer` → `code-review`/`security-review`/`gh-cli`; `explore` → `codemap`; `librarian` → `verify-with-docs`; `light-orchestrator` → `handoff`/`simplify`/`code-review`/`gh-cli`/`verification-before-completion`; `consultant` → `domain-modeling`; `ui-builder` → `codebase-design`; `vision` → `vision-prep`; `solo` → the full local skill set plus `brainstorming`/`test-driven-development`/`verification-before-completion`/`writing-plans`/`executing-plans` (the inline executor needs the complete toolchain, still guarded by a `resource: "*"` deny rule). The allowlist is not just permissions — **a denied skill never enters that agent's skill roster**, so the list is simultaneously its always-loaded context budget. Five distinct superpowers skills are wired (`writing-plans` → `planner`; `test-driven-development` → `deep-worker`; `verification-before-completion` → `deep-worker` and `light-orchestrator`; `brainstorming`/`executing-plans` → `solo`; `solo` allows all five); every other superpowers skill has a local equivalent and stays unwired so two competing processes never coexist — the mapping table is in `AGENTS.md`'s Plugins section.
>
> **Thinking tiers**: all declared at the **model layer** in `opencode.jsonc`; agents only choose a model reference (see "Model Division of Labor"). `explore`/`librarian`/`orchestrator`/`vision` = flash · thinking off (cheapest, model-level body `{"type":"disabled"}`); `light-orchestrator`/`consultant`/`ui-builder` = `deepseek/deepseek-flash#low` (thinking on + `settings.reasoningEffort: low`); `planner`/`deep-worker`/`solo` = `deepseek/deepseek-flash#high` (thinking on + `settings.reasoningEffort: high`, the upstream default); `oracle`/`reviewer` = `deepseek/deepseek-flash#max` (thinking on + `settings.reasoningEffort: max`, used only on escalation). **No thinking parameter ever appears in agent frontmatter** — `options.*` cannot hold a provider setting and additionally pushes that agent back onto the V1 migration path (see the spelling-trap note under "Model Division of Labor").

## Quick Commands

### Agent Routing Commands

| Command | Agent | Purpose |
| --- | --- | --- |
| `/deep` | `deep-worker` | Heavy implementation, multi-file changes |
| `/quick` | `light-orchestrator` | Lightweight tasks, single-file edits |
| `/ui` | `ui-builder` | Frontend/UI work |
| `/vision` | `vision` | Multimodal: image/screenshot/chart understanding |
| `/review` | `light-orchestrator` (code-review) → escalates to `reviewer` as needed | Code review: `#low` first pass by default (Abbreviated path reports directly); delegates to `reviewer` (`#max`) with unverified leads when an escalation trigger fires; posts to GitHub (event=COMMENT) with a PR ref/URL |
| `/deep-review` | `reviewer` (code-review + gh-cli) | Forces a full `#max` review, skipping the cheap first pass; posts to GitHub (event=COMMENT) with a PR ref/URL |
| `/plan` | `planner` | Create plans and technical proposals |
| `/oracle` | `oracle` | Deep analysis, root-cause tracing |

### Operation Commands

| Command | Agent | Purpose |
| --- | --- | --- |
| `/commit` | `light-orchestrator` | Generate Conventional Commits messages (inline format) |
| `/release` | `deep-worker` (git-release) | Prepare a tagged release |
| `/reflect` | `oracle` (reflect) | Surface friction → propose config improvements |
| `/handoff` | `light-orchestrator` (handoff) | Compress the session into a handoff document |

### Inline Commands

| Command | Agent | Purpose |
| --- | --- | --- |
| `/codemap` | `explore` (codemap) | Generate a repository structure map |
| `/learn` | `deep-worker` | Distill non-obvious session learnings into directory-level AGENTS.md files (root/package/feature) |
| `/simplify` | `light-orchestrator` (simplify) → spawns `oracle` | spawns read-only oracle → light-orchestrator applies the edits |
| `/rmslop` | `deep-worker` (remove-deadcode) | Clean up dead code and AI slop |

### Spec Commands

| Command | Agent | Purpose |
| --- | --- | --- |
| `/spec-propose` | `planner` (spec-workflow) | Explore the code → draft a change proposal |
| `/spec-apply` | `deep-worker` (spec-workflow) | Implement item by item per tasks.md → auto-archive |

## Skills

OpenCode exposes skills on demand via the native `skill` tool — agents load them only when needed, so the **bodies** never occupy context. The roster of names + descriptions, however, is always on: see the note after the table.

| Skill | Purpose |
| --- | --- |
| `code-review` | Single-pass code review + evidence gating; two tiers — `#low` first pass / `#max` escalation; large diffs (>~500 lines) split into Standards/Spec two axes merged into one report |
| `codemap` | Generates an annotated repository structure map for quick orientation, saving exploration tokens |
| `gh-cli` | GitHub CLI v2.103+ reference: PR posting, api, rate limits, gh pr checks, gh skill/gh-aw, GHSA security notes |
| `git-master` | Advanced Git operations: rebase, squash, fixup, bisect, reflog, code archaeology, worktrees |
| `git-release` | Tagged releases: release notes, SemVer inference, gh release commands |
| `resolving-merge-conflicts` | Resolve merge conflicts hunk by hunk: trace original intent, never invent new behavior, never --abort |
| `handoff` | Compresses a session into a handoff document (path references, no copied content) |
| `opencode-config` | Writes and maintains OpenCode config in this repo (agents/skills/commands/permissions) |
| `office-docs` | Read/write Word (.docx) and Excel (.xlsx) by converting to/from plain text or Markdown; pure Python, no MS Office or MCP required |
| `reflect` | Continuous improvement: surface friction → propose minimal, maintainable fixes |
| `remove-deadcode` | Safely finds and deletes dead code, verified via toolchain/LSP before removal |
| `security-review` | Pre-merge security review (injection/XSS/SSRF/secrets/deserialization/path traversal); reports, never auto-fixes |
| `simplify` | Behavior-preserving code simplification (oracle analyzes → applied) |
| `spec-workflow` | Lightweight spec-driven change: proposal → delta specs → tasks → update three-question decision tree → verify → archive |
| `verify-with-docs` | Verifies API docs before coding — retrieval-first, hallucination-proof |
| `vision-prep` | Preprocesses large images and PDFs before a vision model: tiles oversized images, rasterizes PDF pages (DeepSeek vision auto-downscales to ~1300x1300 equivalent, 1024 tokens max per image, and rejects PDF input) |
| `video-studio` | Chinese video built from code: cut to the script when footage exists (`footage.py`, F1–F9 + licensing checks), draw frame-by-frame when it doesn't (`render.py`); mixing both uses `compose.py` (form 3, default) or `hybrid.py` (form 1, explicit). Shared intake → design proposals → frozen design → measured TTS timeline → sample-level mixing → Tier 0 static precheck + full gates + independent final review (including the review-receipt loop `reviewloop.py` / read-only evidence pack `evidencepack.py`, platform delivery gate G17 `platformcheck.py`); `make.py` low-token main path, G16 cost gate, `seal.py` delivery freeze, controlled change experiments `changekit.py`; collection/serial production `series.py` (S1–S5 consistency gates, mixed production line) + multi-platform publishing matrix `publishkit.py`, reference-film breakdown `refbreak.py`, footage rough cut `footage.py --stage roughcut`, upfront script review `scriptjudge.py`, fact-checking `factcheck.py`, call ledger `callledger.py`, human override layer `overrides.py`, local TTS `tts_local.py`, source-level determinism scan `sourcelint.py`, review authenticity verification `reviewloop.py`/`evidencepack.py` and advisory gates G18–G22; scripts are self-contained (ffmpeg + numpy/Pillow/edge-tts) |
| `grilling` | Requirements-alignment interview: one question at a time, multiple choice preferred, until intent is clear; also carries the "message didn't land → restate in one sentence" branch and the "fuzzy domain language → pair with `domain-modeling`" branch (absorbs the former `wait-what`/`grill-with-docs`) |
| `writing-for-agents` | Writing leverage for agent-facing docs (skills/AGENTS.md/pointer docs) |
| `to-tickets` | Breaks a spec/plan into trackable GitHub issues (one independently completable, verifiable unit per issue, with acceptance criteria) |
| `triage` | Label-based issue triage: pull → classify → apply labels/assignees (gh); routing only, never edits content |
| `diagnosing-bugs` | Systematic debugging: build a tight red-capable feedback loop BEFORE theorizing → reproduce + minimise → 3-5 falsifiable hypotheses → instrument one variable at a time (`[DEBUG-<hex>]` tagged) → fix at the correct seam + regression test → clean up |
| `codebase-design` | Architecture vocabulary: module/interface/depth/seam/adapter/leverage/locality, deletion test, depth test — assess whether module boundaries are sound |
| `domain-modeling` | Active domain modeling: maintain a CONTEXT.md glossary (vocabulary only, no implementation details), challenge/sharpen fuzzy terms during sessions, offer ADRs only when warranted; includes the repeated-explanation trigger (pin a term when the same concept keeps being re-explained) |

> **`video-studio` prerequisites**: ffmpeg (on PATH or `FILMKIT_FFMPEG`), if anything is missing, `pip install -r opencode/skills/video-studio/requirements.txt` (required: numpy / Pillow / edge-tts; strongly recommended: opencv-python-headless; optional: scipy, playwright; already installed here, Pillow 13 verified); narration synthesis needs network (the footage itself can be fully local). Scripts run in place: the draw line only needs a `film.json`, the footage line only needs a `footage.json`. Upstream is [dsh-video-studio-skill](https://github.com/znlgis/dsh-video-studio-skill) **4.8.1** (MIT); see `opencode/skills/video-studio/VENDOR.md` for the adaptation list and re-vendor steps.

> **`office-docs` / `vision-prep` prerequisites**: `office-docs` needs `python-docx` / `openpyxl`; `vision-prep` needs PyMuPDF / Pillow (both installed here). Neither adds an npm dependency.

> **The roster is the budget**: every skill's name + description in the `skill` tool's `<available_skills>` list is **always-on** per-turn context. Measured 2026-10-16 (everything allowed at the time): **30 entries** (23 local + 7 wired superpowers skills), rendered roster block **12,186 chars / 11,927 bytes ≈ 3.3K tokens** — while `orchestrator`, which at the time allowed only 2 skills, carried just 804 chars ≈ 223 tokens, a **15×** difference. Since 2026-10-20 `solo` drops 2 wired entries that duplicate local skills (`systematic-debugging` → `diagnosing-bugs`, `writing-skills` → `writing-for-agents`), bringing its roster to 28 entries (29 since `video-studio` was vendored on 2026-11-18); on 2026-12-04 three entries that did not match their agent's role were dropped (`codemap` from `orchestrator`, `spec-workflow` from `light-orchestrator`, `simplify` from `oracle`), leaving `orchestrator` with `grilling` only and no agent allowing every skill. So a skill that is no longer used often, or duplicates another, should be merged or deleted rather than kept "just in case"; over-long `description` fields should be trimmed to the trigger words that are actually needed. **A denied skill does not appear in that agent's roster at all** (core filters the roster with the `skill` permission ruleset), so each agent's allowlist *is* its always-on context budget. **The hidden one-shot agents (title/summary/compaction) carry an explicit `skill:* deny` — they never load a skill, so the roster was pure waste on them** .

## Repository Structure

```text
├── opencode/          # OpenCode config directory (agents/, skills/, opencode.jsonc, AGENTS.md)
├── docs/UPGRADE.md    # Upgrade runbook: invariants, baseline, upstream checks, acceptance (zh)
├── docs/TRAP-COVERAGE.md # 32 traps → check/evidence coverage table (generated)
├── scripts/           # sync-config.ps1 (sync to global config)
│                      # validate-jsonc.js (JSONC validation)
│                      # estimate-cost.js (cost estimate from token counts)
│                      # falsify-validate.js (trap falsification matrix; mutates validator)
│                      # trap-coverage.json (trap → check source data)
├── .gitattributes     # Pins Markdown checkout to CRLF (README invariant)
├── AGENTS.md          # Repo maintenance rules (auto-loaded, points at docs/UPGRADE.md)
├── README.md          # Simplified Chinese (default)
├── README.en-US.md    # English
└── LICENSE
```

## Configuration Change Points

When editing config, locate "what to change → which file", so you never change the wrong layer:

| What you want to change | File | Location |
| --- | --- | --- |
| Model list / prices / thinking / temperature | `opencode.jsonc` | `providers.deepseek.models` |
| Global profile: default agent, nesting depth, tool-output caps, compaction, media resize | `opencode.jsonc` | top-level keys |
| Permissions (read / shell / edit / skill / external directories / browser / opencode API) | `opencode.jsonc` | `permissions`; `browser: deny`; `opencode_api: deny`; `automations: false` |
| Built-in agents (build/plan/title/summary/compaction/general) model, and the one-shot agents' skill denial | `opencode.jsonc` | `agents` (inline `model` / `permissions`; inline permissions are **appended last** and win under last-match-wins ) |
| Shortcut command agents and templates | `opencode.jsonc` | `commands` |
| One agent's model, thinking tier, tool and skill allowlists, rejection contract | `opencode/agents/<name>.md` | frontmatter + body |
| Global behavior rules (principles, failure discipline, cache discipline, anti-patterns) | `opencode/AGENTS.md` | the matching section |
| Plugin versions (pins) | `opencode/opencode.jsonc` | `plugins` |
| Compression trigger window (per model) / buffer / preserved tail / background pre-write | `opencode/opencode.jsonc` | `providers.deepseek.models.<id>.limit.input` + `compaction` (`buffer`/`keep`/`background`) |
| A skill's behavior and triggers | `opencode/skills/<name>/SKILL.md` | frontmatter `description` + body |

> After editing, run `.\scripts\sync-config.ps1` to sync into `~/.config/opencode`, then reload (desktop v2: `& "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe" reload`; or restart opencode). Validate with `node scripts/validate-jsonc.js`; after changing the validator, also run `node scripts/falsify-validate.js --run` and refresh the coverage table with `--report --write`; inspect the resolved result with `& "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe" debug config`.

> For an opencode, plugin or model/pricing upgrade, don't change from memory: follow `docs/UPGRADE.md` (invariants, baseline, upstream checks, acceptance list). The repo-root `AGENTS.md` is auto-loaded in every session in this repo and points at it.

## Usage Guide

Orchestrator routes automatically and picks the tier by task difficulty:

```text
"Help me debug the login API error"   → oracle analyzes root cause (flash#max)
"Optimize this loop, performance is poor" → oracle analyzes → deep-worker implements (flash#max → flash#high)
"Review this PR for me"               → light-orchestrator pre-screen (reviewer#max only on a trigger)
"I want to add an export feature to the user module" → planner drafts → deep-worker implements (both flash#high)
"How to use React 19's use() API"     → librarian checks docs (thinking off)
```

For direct access: `/deep` (complex implementation), `/quick` (single file), `/plan` (proposal), `/oracle` (debugging), `/review` (code review), `/ui`, `/vision`; the full list is under "Quick Commands".

**When to escalate**: touches ≥3 modules, a decision needs 5+ files read, a bug resists one attempt, or real design trade-offs. Single file, an error message that already points at the line, mechanical replacement, or an existing pattern to copy — don't escalate. Let a cheaper tier take one pass; escalate only when you can state the reason. Escalation always switches agents rather than raising one agent's effort: writers go to `#high` (`planner`/`deep-worker`/`solo`), root-cause analysis and critical/security review go to `#max` (`oracle`/`reviewer`; `#max` belongs to those two read-only agents only).

## Sources

The core ideas draw on [oh-my-openagent](https://github.com/code-yeongyu/oh-my-openagent) (intent gating, read-only isolation, anti-patterns), [oh-my-opencode-slim](https://github.com/alvinunreal/oh-my-opencode-slim) (dispatcher-first, fallback chains, rejection contract, prompt-cache safety), [anomalyco/opencode](https://github.com/anomalyco/opencode) (config schema, skill system), [cli/cli](https://github.com/cli/cli) (gh v2.103 command set), [OpenSpec](https://github.com/Fission-AI/OpenSpec) (delta specs), [mattpocock/skills](https://github.com/mattpocock/skills) (conflict resolution, handoff documents, debugging/architecture/domain-modeling skills), [pi](https://github.com/earendil-works/pi) (answer first then act, terse responses), and [deepreview](https://github.com/mechanai/deepreview) (effective-size routing), plus [dsh-video-studio-skill](https://github.com/znlgis/dsh-video-studio-skill) (the `video-studio` skill body, MIT, vendored). Pure config plus three skills with bundled Python scripts, zero npm dependencies. **Borrow, don't copy**: take only lightweight design ideas, simplify before adding.

## Design Philosophy

- **Pure config-driven, zero npm dependencies** — every capability comes from `opencode.jsonc` + `agents/*.md` + `skills/*/SKILL.md` + `AGENTS.md`; three skills ship Python scripts that need Python packages at runtime (`video-studio`: ffmpeg + numpy/Pillow/edge-tts; `office-docs`: python-docx/openpyxl; `vision-prep`: PyMuPDF/Pillow) — no npm dependency is added
- **One model + thinking tiers** — `deepseek-flash` only: thinking off for routing and routine execution, `#low` for lightweight execution, approach discussions and UI, `#high` for planning, deep reasoning and heavy implementation, `#max` reserved for escalation-only read-only analysis by `oracle`/`reviewer`; no second model's price sheet resident for an occasional hard task
- **Token efficiency first** — path references instead of pasted files, skills loaded on demand; each agent's `skill` allowlist also sets its roster size, and a denied skill never enters the always-loaded context
- **Plugins add value without stealing the spotlight** — the only plugin, superpowers, provides process discipline only (pinned to keep the prefix byte-stable); compression is 100% built-in compaction
- **Execution separated from exploration** — deep-worker/light-orchestrator must not research or delegate; explore/librarian must not modify
- **Cache + thinking discipline** — stable static prefixes to hit the prompt cache, with volatile content (timestamps, random IDs, dynamic lists) at the payload tail; the default tier disables thinking + `temperature: 0` (the `disabled` toggle, not the tier label, is what actually saves reasoning tokens), while `#low`/`#high`/`#max` turn it on
- **Scope First + Delegate Always** — scope first (2+ steps / multi-file / architecture changes go through planner), then delegate; top-level tokens are reserved for routing and hard problems
- **Explicit compression window** — `limit.input` declares the working window: `616000−65536=550,464` (`keep.tokens: 98560`); the trigger point is computed, not inherited — the formula comes from deepseek-harness v0.3.0-rc.4 `compaction-basic` (threshold = min(0.8W, W−O−65536), retain = 0.16×(W−O)), with W/O taken from the DeepSeek API docs (1M context / 384K max output); the harness default output cap and opencode 2.7.0's output clamp are both 256,000 (`limit.output` above that does not take effect)
- **Vision is opt-in** — images enter the payload only when the user supplies them; `media.image` resizes oversized images before upload
