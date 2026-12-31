#!/usr/bin/env node
/**
 * validate-jsonc.js -- Validate OpenCode JSONC configuration files.
 *
 * Strips comments (preserving // inside strings) and trailing commas,
 * then validates as JSON. Usage: node validate-jsonc.js [files...]
 *
 * Several lint passes always run, even when explicit config paths are passed:
 * opencode/agents/*.md may only carry v2-native top-level keys (a file with
 * none of the v2-only keys, permissions/request/system/disabled, is decoded as
 * a v1 agent, so a v1 spelling silently changes the parsed shape), agent-level
 * edit/shell/read/external_directory allows must not intersect a global deny
 * (they are appended after the global list and would re-open the denied path),
 * every agent model reference must resolve to a configured provider/model
 * (plus an existing variant when one is suffixed), every skill allow must name
 * a local skill or a wired superpowers skill, commands/default_agent must name
 * an existing agent, opencode/skills/<name>/SKILL.md must carry a name matching
 * its directory plus a known-key frontmatter block, and both READMEs must be
 * CRLF-only with aligned heading levels: they are mirrored
 * paragraph-for-paragraph, so one normalized line makes every later diff
 * unreadable.
 *
 * Config files additionally get a model-layer lint: a key under `settings` that
 * the openai-chat protocol does not implement is dropped without a diagnostic,
 * a null in `body`/`headers` shadows the base value, and a default tier that
 * leaves the thinking toggle unset pays reasoning tokens on every step. An
 * unknown top-level key also fails: the v2 loader would drop it silently, so a
 * typo must not look valid. Nested well-known objects (compaction,
 * compaction.keep, tool_output, media, media.image, model limit, model
 * variants) get the same unknown-key lint, and a present container that is
 * not an object (or variants that is not an array / holds a non-object entry)
 * fails too. Positive-integer limits with input <= context, compaction.buffer
 * below the window, and keep.tokens below the trigger ceiling are repo
 * conventions: the loader rejects none of them and the runtime falls back
 * when buffer is unset or exceeds the window. keep.tokens defaults to 15000 in the runtime
 * (session/compaction.ts:306); this repo sets 98560 explicitly. The base
 * model layer may not carry reasoningEffort while thinking is disabled.
 * opencode/AGENTS.md is capped by a code-point budget: it is the always-on
 * prefix of every request.
 *
 * Output is ASCII only (OK / FAIL) so it renders in any console encoding.
 *
 * This script is referenced by the opencode-config skill.
 * Run it before committing config changes.
 */

const fs = require('fs');
const path = require('path');

// Top-level keys that only exist in the v1 dialect. v2.x normalizes most of
// them (migrated per key, then merged with the native keys) and drops the
// four in unsupportedTopLevel (logLevel, server, layout, subagent_depth) with
// a diagnostic, so the config that runs is not the config that was written.
// Hand-maintained mirror of unsupportedTopLevel plus the legacy branches in
// packages/core/src/config/normalize.ts (migrate.ts holds the converters);
// re-checked 2026-12-31.
const V1_TOP_LEVEL_KEYS = new Set([
  'logLevel', 'server', 'command', 'reference', 'snapshot', 'plugin',
  'autoupdate', 'autoshare', 'disabled_providers', 'enabled_providers',
  'small_model', 'mode', 'agent', 'provider', 'permission', 'tools',
  'attachment', 'layout', 'subagent_depth',
]);

// Top-level keys v2.7.0 decodes natively (packages/schema/src/config.ts).
// 2.4.3-2.5.0 added no static top-level key; 2.5.0-2.7.0 added exactly one
// static top-level key: `identities` (2.6.0; 2.6.4-2.7.0 added none). Nested `experimental` flags are
// a separate story (see EXPERIMENTAL_KEYS below).
// Checked 2026-12-31 against the v2.7.0 source.
// The loader drops an unknown key silently, so a typo such as `automation`
// would look valid while doing nothing. Fail the lint instead of trusting it.
// Re-check this list when the target CLI changes.
const NATIVE_TOP_LEVEL_KEYS = new Set([
  '$schema', 'shell', 'model', 'default_agent', 'update', 'share', 'enterprise',
  'identities', 'username', 'timezone', 'automations', 'permissions', 'policies', 'agents',
  'snapshots', 'watcher', 'formatter', 'lsp', 'media', 'tool_output', 'mcp',
  'compaction', 'skills', 'commands', 'instructions', 'references',
  'websearch', 'plugins', 'worktree', 'warming', 'providers', 'experimental',
]);

// Top-level keys a v2-native agent file may declare. Anything else either
// belongs to the v1 agent dialect (options, permission, temperature, tools,
// reasoningEffort) or does not exist at all; both flip the file onto the
// migration path or get silently dropped, so both fail the lint.
const AGENT_FRONTMATTER_KEYS = new Set([
  'model', 'request', 'system', 'description', 'mode', 'hidden', 'color',
  'steps', 'disabled', 'permissions',
]);

// Keys the runtime knows but this repo does not use. `name` is a 2.4.3+ agent-ID
// override (the plugin special-cases it before decode; it is not a
// ConfigAgent.Info field); `variant` is folded into the model suffix by
// joinLegacyVariant. This repo derives the ID from the filename and writes the
// tier as `#low`/`#high`/`#max`, so the lint rejects both by convention.
const CONVENTION_AGENT_KEYS = new Map([
  ['name', 'accepted since 2.4.3 as an agent-ID override; this repo derives the ID from the filename, so omit it'],
  ['variant', 'folded into the model suffix by joinLegacyVariant; this repo writes the suffix directly, so omit it'],
]);

const LEGACY_AGENT_KEYS = new Set([
  'options', 'permission', 'temperature', 'top_p', 'prompt', 'tools',
  'disable', 'maxSteps', 'reasoningEffort',
]);

// `settings` reaches the provider package as options, and the openai-chat
// protocol implements none of these: they are dropped there with no error. The
// thinking toggle is a REQUEST BODY field; effort is the camelCase provider
// setting `reasoningEffort` (snake_case is the API's spelling, not the setting).
const INERT_SETTINGS_KEYS = new Set([
  'thinking', 'temperature', 'top_p', 'presence_penalty', 'frequency_penalty',
  'reasoning_effort', 'requireSignature',
]);

const REASONING_EFFORTS = new Set(['low', 'high', 'max']);

// The roster is paid every turn. The current local descriptions total about
// 7.3K chars; 9K leaves room for one normal skill but forces a deliberate
// review before adding a second long one. The failure message reports the
// current total so the next author can see the cost they are adding.
const SKILL_DESCRIPTION_BUDGET = 9000;

// Permission actions whose allow rules can reach a globally denied resource.
// skill/subagent are excluded: their allows select a roster entry rather than
// a path or command, so they never re-open a denied resource.
const OVERLAP_ACTIONS = new Set(['edit', 'shell', 'read', 'external_directory', 'browser']);

// Top-level keys a skill file may declare. Anything else is either a v1
// spelling or does not exist, so the loader drops or migrates it silently.
const SKILL_FRONTMATTER_KEYS = new Set([
  'name', 'description', 'license', 'allowed-tools', 'metadata',
]);

// Built-in agents that exist without an agents/*.md file. Commands and
// default_agent resolve against these plus the file-based and inline agents.
const BUILTIN_AGENTS = new Set([
  'build', 'plan', 'general', 'title', 'summary', 'compaction',
]);

// The superpowers skills this repo deliberately wires into agent allowlists
// (AGENTS.md Plugins table). A skill allow outside this set and the local
// skill directories is a typo or an unwired duplicate, so it fails the lint.
const SUPERPOWERS_SKILLS = new Set([
  'brainstorming', 'test-driven-development', 'verification-before-completion',
  'writing-plans', 'executing-plans',
]);

// Permission actions renamed upstream. The runtime maps the old action, but a
// remembered "always allow" does not map, so the old spelling is a config
// defect the lint should surface instead of letting it re-prompt at runtime.
const DEPRECATED_PERMISSION_ACTIONS = new Set(['experimental_image_generate']);

// `experimental` is a repo-owned allowlist, not the schema's full key set. In
// v2.7.0 experimental flags (mcp_apps, side_threads, sqlite_fts, tool_updates, ...)
// are valid static config keys: ConfigExperimental.Info spreads ConfigFlag.registry
// into its fields and normalize.ts decodes each field from the config. This repo
// deliberately enables only `subagent_depth` and `policies`; the lint rejects
// every other experimental key by convention.
const EXPERIMENTAL_KEYS = new Set(['subagent_depth', 'policies']);

// Whitelisted nested config objects (schema: packages/schema/src/config.ts,
// v2.7.0). A key outside the set is dropped by the loader without a
// diagnostic, the same hazard as an unknown top-level key. `settings` and
// `body` are open JSON passthrough bags and are deliberately not checked.
const COMPACTION_KEYS = new Set(['auto', 'background', 'keep', 'buffer']);
const COMPACTION_KEEP_KEYS = new Set(['tokens']);
const TOOL_OUTPUT_KEYS = new Set(['max_lines', 'max_bytes']);
const MEDIA_KEYS = new Set(['image']);
const MEDIA_IMAGE_KEYS = new Set(['auto_resize', 'max_width', 'max_height', 'max_base64_bytes']);
const LIMIT_KEYS = new Set(['context', 'input', 'output']);
const VARIANT_KEYS = new Set(['id', 'settings', 'headers', 'body']);

// Schema `Percent`: 1%..99%. 100% resolves to the whole window and is not a
// usable buffer; a leading zero or a bare number is not a percent string.
const COMPACTION_PERCENT = /^([1-9]\d?(\.\d+)?)%$/;

// opencode/AGENTS.md is the always-on global prefix of every request. Counted
// in code points (BOM stripped, CRLF included); ceiling = final count * 1.05
// rounded up. Covers opencode/AGENTS.md only.
const AGENTS_MD_CHAR_CEILING = 20700;

// Repo root derived from __dirname, never from cwd: the script must find the
// agent files no matter which directory it is invoked from.
const REPO_ROOT = path.resolve(__dirname, '..');
const AGENTS_DIR = path.join(REPO_ROOT, 'opencode', 'agents');
const SKILLS_DIR = path.join(REPO_ROOT, 'opencode', 'skills');
const DEFAULT_CONFIG_PATH = path.join(REPO_ROOT, 'opencode', 'opencode.jsonc');

function stripJsonc(source) {
  const out = [];
  let inString = false;
  let inBlockComment = false;
  let escape = false;
  let i = 0;

  while (i < source.length) {
    const ch = source[i];
    const next = source[i + 1];

    // Block comment: /* ... */. Escape tracking applies only inside strings;
    // a backslash here is plain comment text and must not omit the char after
    // it from the output.
    if (inBlockComment) {
      if (ch === '*' && next === '/') {
        inBlockComment = false;
        i += 2;
        continue;
      }
      i++;
      continue;
    }

    // String: preserve everything inside, honoring backslash escapes.
    if (inString) {
      out.push(ch);
      if (escape) escape = false;
      else if (ch === '\\') escape = true;
      else if (ch === '"') inString = false;
      i++;
      continue;
    }

    // Start of string
    if (ch === '"') {
      out.push(ch);
      inString = true;
      i++;
      continue;
    }

    // Line comment: // ... (only outside strings)
    if (ch === '/' && next === '/') {
      // Skip until end of line
      while (i < source.length && source[i] !== '\n') i++;
      continue;
    }

    // Block comment start
    if (ch === '/' && next === '*') {
      inBlockComment = true;
      i += 2;
      continue;
    }

    out.push(ch);
    i++;
  }

  return stripTrailingCommas(out.join(''));
}

// Remove trailing commas before ] or } without touching commas inside string
// literals. Scans char-by-char so a `, }` or `, ]` sequence inside a quoted
// string (e.g. "a, }") is never mangled, and honors backslash escapes.
function stripTrailingCommas(source) {
  let out = '';
  let inString = false;
  let escape = false;

  for (let i = 0; i < source.length; i++) {
    const ch = source[i];

    if (inString) {
      out += ch;
      if (escape) escape = false;
      else if (ch === '\\') escape = true;
      else if (ch === '"') inString = false;
      continue;
    }

    if (ch === '"') {
      out += ch;
      inString = true;
      continue;
    }

    if (ch === ',') {
      let j = i + 1;
      while (j < source.length && /\s/.test(source[j])) j++;
      if (source[j] === '}' || source[j] === ']') continue; // trailing comma
    }

    out += ch;
  }

  return out;
}

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

// Runtime wildcard matching over location-relative POSIX paths and full shell
// command text, mirroring packages/core/src/util/wildcard.ts: separators are
// normalized to `/` on both sides, `*` -> `.*`, `?` -> `.`, and a trailing
// ` .*` becomes `( .*)?` so `cmd *` also matches the bare `cmd`. Windows
// permission checks are case-insensitive, so the probe matcher is too; the `s`
// flag matches upstream even though probes never contain a newline.
function wildcardToRegExp(pattern) {
  let escaped = pattern
    .replace(/\\/g, '/')
    .replace(/[.+^${}()|[\]\\]/g, '\\$&')
    .replace(/\*/g, '.*')
    .replace(/\?/g, '.');
  if (escaped.endsWith(' .*')) escaped = escaped.slice(0, -3) + '( .*)?';
  return new RegExp(`^${escaped}$`, process.platform === 'win32' ? 'si' : 's');
}

function normalizeSlashes(value) {
  return value.replace(/\\/g, '/');
}

// Concrete strings an allow pattern can produce. A probe that also matches a
// deny pattern proves the two overlap. Up to three wildcards get the full
// cross product of empty / one-char / path-segment fillers; beyond that the
// search is bounded to the literal skeleton and the all-`a` / all-`b` fills.
// Best-effort by construction: a hit proves the overlap exists, a miss never
// proves it does not (the >3-wildcard fallback is a skeleton approximation).
function allowProbes(pattern) {
  const stars = (pattern.match(/\*/g) || []).length;
  if (stars === 0) return [pattern.replace(/\?/g, 'x')];
  if (stars > 3) {
    return [
      pattern.replace(/[*?]/g, ''),
      pattern.replace(/\*/g, 'a').replace(/\?/g, 'x'),
      pattern.replace(/\*/g, 'b').replace(/\?/g, 'x'),
    ];
  }
  const fillers = ['', 'x', 'a/b'];
  let probes = [''];
  for (const ch of pattern) {
    if (ch === '*') {
      probes = probes.flatMap((probe) => fillers.map((filler) => probe + filler));
    } else {
      probes = probes.map((probe) => probe + (ch === '?' ? 'x' : ch));
    }
  }
  return probes;
}

// Returns the first global deny rule an allow rule overlaps, or null.
function findDenyOverlap(action, allow, globalDenies) {
  return globalDenies.find((deny) => {
    if (deny.action !== action) return false;
    if (allow === '*') return true;
    const denyRe = wildcardToRegExp(deny.resource);
    return allowProbes(allow).some((probe) => denyRe.test(normalizeSlashes(probe)));
  }) || null;
}

function collectGlobalDenies(parsed) {
  const rules = Array.isArray(parsed.permissions) ? parsed.permissions : [];
  return rules.filter((rule) => isRecord(rule)
    && rule.effect === 'deny'
    && OVERLAP_ACTIONS.has(rule.action)
    && typeof rule.resource === 'string');
}

// Parses one `- { action: ..., resource: ..., effect: ... }` frontmatter line.
// Quotes around values are optional; an unquoted resource runs to the next
// comma or brace.
function parsePermissionRule(line) {
  if (!line.includes('{') || !/\beffect:/.test(line)) return null;
  const action = /\baction:\s*"?([A-Za-z_][\w-]*)"?/.exec(line);
  const effect = /\beffect:\s*"?([A-Za-z_][\w-]*)"?/.exec(line);
  const resource = /\bresource:\s*(?:"([^"]*)"|'([^']*)'|([^,}]+))/.exec(line);
  if (!action || !effect || !resource) return null;
  return {
    action: action[1],
    effect: effect[1],
    resource: (resource[1] ?? resource[2] ?? resource[3] ?? '').trim(),
  };
}

function checkInlineAgents(parsed) {
  const agents = isRecord(parsed.agents) ? parsed.agents : {};
  const globalDenies = collectGlobalDenies(parsed);
  const problems = [];
  for (const [agentID, agent] of Object.entries(agents)) {
    if (!isRecord(agent) || !Array.isArray(agent.permissions)) continue;
    for (const rule of agent.permissions) {
      if (!isRecord(rule) || rule.effect !== 'allow') continue;
      if (!OVERLAP_ACTIONS.has(rule.action)) continue;
      if (typeof rule.resource !== 'string') continue;
      const deny = findDenyOverlap(rule.action, rule.resource, globalDenies);
      if (deny) {
        problems.push(
          `agent ${agentID}: allow ${rule.action} "${rule.resource}" overlaps global deny "${deny.resource}"`
        );
      }
    }
  }
  return problems;
}

// mergeRecord/mergeOverlay treat only `undefined` as "unset", so a null is a
// value: it is serialized onto the wire and shadows the base it was meant to
// clear. Walks the whole subtree, not just the first level.
function collectNullPaths(value, at, problems) {
  if (value === null) {
    problems.push(`${at} is null; mergeOverlay treats null as a value; omit the key instead`);
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((item, index) => collectNullPaths(item, `${at}[${index}]`, problems));
    return;
  }
  if (!isRecord(value)) return;
  for (const [key, item] of Object.entries(value)) {
    collectNullPaths(item, `${at}.${key}`, problems);
  }
}

// Returns the list of model-layer problems; empty means valid. Covers every
// provider, model and variant, not just the DeepSeek block, so a second model
// added later inherits the same guards.
function checkModelLayers(parsed) {
  const problems = [];
  const providers = isRecord(parsed.providers) ? parsed.providers : {};

  for (const [providerID, provider] of Object.entries(providers)) {
    const models = isRecord(provider) && isRecord(provider.models) ? provider.models : {};
    for (const [modelID, model] of Object.entries(models)) {
      if (!isRecord(model)) continue;

      const variants = Array.isArray(model.variants) ? model.variants : [];
      const base = `providers.${providerID}.models.${modelID}`;
      const layers = [
        { at: base, cfg: model },
        ...variants.map((variant, index) => ({
          at: `${base}.variants[${isRecord(variant) && typeof variant.id === 'string' ? variant.id : index}]`,
          cfg: variant,
        })),
      ];

      for (const { at, cfg } of layers) {
        if (!isRecord(cfg)) continue;

        const settings = isRecord(cfg.settings) ? cfg.settings : {};
        const inert = Object.keys(settings).filter((key) => INERT_SETTINGS_KEYS.has(key));
        if (inert.length > 0) {
          problems.push(
            `${at}.settings has inert key(s) ${inert.join(', ')}: ` +
            'inert under settings: move toggle to body, effort to settings.reasoningEffort (camelCase)'
          );
        }

        // v2.3.1+ runs a timed-out foreground command in the background and
        // applies the 120s default to `timeout: 0`; 0 no longer means
        // "unlimited". A provider timeout of 0 is always a mistake here.
        for (const key of ['timeout', 'chunkTimeout']) {
          if (settings[key] === 0) {
            problems.push(
              `${at}.settings.${key} is 0; v2.3.1+ treats 0 as the 120s default, ` +
              'not "unlimited" — use an explicit large value for long tasks'
            );
          }
        }

        const body = isRecord(cfg.body) ? cfg.body : {};
        // Thinking mode ignores these three; only the thinking-off base tier
        // can rely on temperature. Setting them on a thinking layer is a knob
        // that does nothing while looking effective.
        for (const key of ['top_p', 'presence_penalty', 'frequency_penalty']) {
          if (key in body) {
            problems.push(
              `${at}.body.${key} is ignored by thinking mode; remove it ` +
              '(temperature is the only sampling knob that binds, and only on the thinking-off base tier)'
            );
          }
        }
        if (at !== base && body.temperature !== undefined) {
          problems.push(
            `${at}.body.temperature is inert on a thinking variant; ` +
            'keep temperature on the thinking-off base tier only'
          );
        }

        for (const key of ['body', 'headers']) {
          if (key in cfg) collectNullPaths(cfg[key], `${at}.${key}`, problems);
        }
      }

      for (const variant of variants) {
        if (!isRecord(variant) || !isRecord(variant.settings)) continue;
        const effort = variant.settings.reasoningEffort;
        if (effort === undefined) continue;
        const id = typeof variant.id === 'string' ? variant.id : '?';
        if (!REASONING_EFFORTS.has(effort)) {
          problems.push(
            `${base}.variants[${id}].settings.reasoningEffort ` +
            `is ${JSON.stringify(effort)}; expected one of ${[...REASONING_EFFORTS].join('/')}`
          );
        }
        // An effort variant is a THINKING variant. The model level disables
        // thinking, and mergeOverlay deep-merges, so a variant that omits the
        // toggle inherits `disabled` and silently runs the expensive tier
        // with thinking off. Require the restated toggle.
        const thinking = isRecord(variant.body) && isRecord(variant.body.thinking)
          ? variant.body.thinking
          : {};
        if (thinking.type !== 'enabled') {
          problems.push(
            `${base}.variants[${id}] sets reasoningEffort but body.thinking.type ` +
            `is ${JSON.stringify(thinking.type)}; an effort variant must set "enabled" ` +
            '(the model-level "disabled" is inherited otherwise)'
          );
        }
      }

      // The base layer is a thinking-off tier: an effort setting there either
      // names an unknown tier or asks for reasoning on a layer that sends
      // thinking disabled. The aisdk layer forwards it, so it is not inert --
      // it is a contradiction between the effort and the toggle.
      const baseEffort = isRecord(model.settings) ? model.settings.reasoningEffort : undefined;
      if (baseEffort !== undefined && !REASONING_EFFORTS.has(baseEffort)) {
        problems.push(
          `${base}.settings.reasoningEffort ` +
          `is ${JSON.stringify(baseEffort)}; expected one of ${[...REASONING_EFFORTS].join('/')}`
        );
      }
      if (baseEffort !== undefined && REASONING_EFFORTS.has(baseEffort)
        && isRecord(model.body) && isRecord(model.body.thinking)
        && model.body.thinking.type === 'disabled') {
        problems.push(
          `${base}.settings.reasoningEffort is ${JSON.stringify(baseEffort)} but the base tier ` +
          'disables thinking; remove the effort or enable thinking'
        );
      }

      // Variant ids are the model reference suffix (`provider/model#id`).
      // Duplicate ids merge into one effective variant, so the later entry
      // silently replaces the earlier one instead of adding a tier.
      const seenVariantIds = new Map();
      variants.forEach((variant, index) => {
        if (!isRecord(variant) || typeof variant.id !== 'string') return;
        if (seenVariantIds.has(variant.id)) {
          problems.push(
            `${base}.variants[${index}] duplicates variant id "${variant.id}" ` +
            `(first at variants[${seenVariantIds.get(variant.id)}]); mergeOverlay keeps one entry`
          );
        } else {
          seenVariantIds.set(variant.id, index);
        }
      });

      if (isRecord(model.compatibility)) {
        if (model.compatibility.requireReasoning === false) {
          problems.push(
            `${base}.compatibility.requireReasoning is false; requests carrying tools ` +
            'must replay reasoning_content or the API returns 400'
          );
        }
        if ('requireSignature' in model.compatibility
          && typeof model.compatibility.requireSignature !== 'boolean') {
          problems.push(
            `${base}.compatibility.requireSignature must be a boolean ` +
            '(it selects the Anthropic-compatible thinking-signature behavior)'
          );
        }
      }
    }
  }

  // The upstream default is thinking ON at effort `high`: a default tier that
  // omits the toggle silently pays reasoning tokens on every step. Variants are
  // exempt -- they layer on top of this tier and restate `enabled` themselves.
  const flash = isRecord(providers.deepseek) && isRecord(providers.deepseek.models)
    ? providers.deepseek.models['deepseek-flash']
    : undefined;
  if (isRecord(flash)) {
    const thinking = isRecord(flash.body) && isRecord(flash.body.thinking) ? flash.body.thinking : {};
    if (thinking.type !== 'disabled') {
      problems.push(
        'providers.deepseek.models["deepseek-flash"].body.thinking.type must be "disabled": ' +
        'default tier must send thinking disabled'
      );
    }
  }

  return problems;
}

// Unknown keys inside the nested objects the loader decodes field-by-field.
// Variant entries are reported by index (`variants[0]`), not by their `id`,
// so the message points at the array slot the author edits.
function checkNestedKeys(parsed) {
  const problems = [];
  const checkKeys = (at, value, allowed) => {
    if (!isRecord(value)) return;
    const keys = Object.keys(value).filter((key) => !allowed.has(key));
    if (keys.length > 0) {
      problems.push(
        `${at} has unknown key(s) ${keys.join(', ')}; the loader ignores nested keys it does not know`
      );
    }
  };
  // A whitelisted container that is present but has the wrong shape would be
  // skipped by checkKeys; report the shape error so the unknown-key pass does
  // not go quiet on it.
  const checkObject = (at, value) => {
    if (value === undefined) return false;
    if (isRecord(value)) return true;
    problems.push(`${at} must be an object`);
    return false;
  };

  if (checkObject('compaction', parsed.compaction)) {
    checkKeys('compaction', parsed.compaction, COMPACTION_KEYS);
    if (checkObject('compaction.keep', parsed.compaction.keep)) {
      checkKeys('compaction.keep', parsed.compaction.keep, COMPACTION_KEEP_KEYS);
    }
  }
  if (checkObject('tool_output', parsed.tool_output)) {
    checkKeys('tool_output', parsed.tool_output, TOOL_OUTPUT_KEYS);
  }
  if (checkObject('media', parsed.media)) {
    checkKeys('media', parsed.media, MEDIA_KEYS);
    if (checkObject('media.image', parsed.media.image)) {
      checkKeys('media.image', parsed.media.image, MEDIA_IMAGE_KEYS);
    }
  }

  const providers = isRecord(parsed.providers) ? parsed.providers : {};
  for (const [providerID, provider] of Object.entries(providers)) {
    const models = isRecord(provider) && isRecord(provider.models) ? provider.models : {};
    for (const [modelID, model] of Object.entries(models)) {
      if (!isRecord(model)) continue;
      const base = `providers.${providerID}.models.${modelID}`;
      if (checkObject(`${base}.limit`, model.limit)) {
        checkKeys(`${base}.limit`, model.limit, LIMIT_KEYS);
      }
      if (model.variants !== undefined && !Array.isArray(model.variants)) {
        problems.push(`${base}.variants must be an array`);
        continue;
      }
      if (!Array.isArray(model.variants)) continue;
      model.variants.forEach((variant, index) => {
        const at = `${base}.variants[${index}]`;
        if (!checkObject(at, variant)) return;
        checkKeys(at, variant, VARIANT_KEYS);
      });
    }
  }
  return problems;
}

// Limits and compaction math, mirroring the v2.7.0 runtime:
//   window = limit.input && limit.context ? min(input, context) : input ?? context
//   bufferTokens = percent ? round(window * pct / 100) : buffer
// A buffer at or above the window is silently ignored and the runtime falls
// back to window - max(floor(window * 0.15), window >= 32000 ? 16000 : 0), so
// the effective trigger ceiling depends on which branch actually runs.
// Positive-integer limits, input <= context and keep.tokens < ceiling are this
// repo's conventions: the upstream loader rejects none of these values, and
// the runtime only falls back on a buffer at or above the window.
// keep.tokens defaults to 15,000 in the runtime (session/compaction.ts:306);
// this repo sets 98,560 explicitly.
function checkLimitsAndCompaction(parsed) {
  const problems = [];
  const compaction = isRecord(parsed.compaction) ? parsed.compaction : {};
  const buffer = compaction.buffer;
  const bufferIsInt = Number.isInteger(buffer) && buffer >= 0;
  const bufferIsPercent = typeof buffer === 'string' && COMPACTION_PERCENT.test(buffer);
  const bufferValid = buffer === undefined || bufferIsInt || bufferIsPercent;
  if (!bufferValid) {
    problems.push('compaction.buffer must be a non-negative integer or a percent string "1%".."99%"');
  }

  // The runtime default is 15,000 (session/compaction.ts:306); this repo sets
  // 98,560 explicitly. An unset key stays valid.
  const keepTokens = isRecord(compaction.keep) ? compaction.keep.tokens : undefined;
  const keepValid = keepTokens === undefined || (Number.isInteger(keepTokens) && keepTokens >= 0);
  if (!keepValid) {
    problems.push('compaction.keep.tokens must be a non-negative integer');
  }

  const providers = isRecord(parsed.providers) ? parsed.providers : {};
  for (const [providerID, provider] of Object.entries(providers)) {
    const models = isRecord(provider) && isRecord(provider.models) ? provider.models : {};
    for (const [modelID, model] of Object.entries(models)) {
      if (!isRecord(model)) continue;
      const base = `providers.${providerID}.models.${modelID}`;
      // A non-object limit is reported by checkNestedKeys; skip the math here.
      if (model.limit !== undefined && !isRecord(model.limit)) continue;
      const limit = isRecord(model.limit) ? model.limit : {};

      let limitsValid = true;
      for (const key of ['context', 'input', 'output']) {
        if (limit[key] === undefined) continue;
        if (!(Number.isInteger(limit[key]) && limit[key] > 0)) {
          problems.push(`${base}.limit.${key} must be a positive integer`);
          limitsValid = false;
        }
      }
      if (!limitsValid) continue;
      if (limit.input !== undefined && limit.context !== undefined && limit.input > limit.context) {
        problems.push(`${base}.limit.input (${limit.input}) must be <= limit.context (${limit.context})`);
      }

      const window = limit.input && limit.context
        ? Math.min(limit.input, limit.context)
        : (limit.input ?? limit.context);
      if (!(Number.isInteger(window) && window > 0)) continue;

      let bufferTokens;
      if (bufferValid && buffer !== undefined) {
        bufferTokens = bufferIsPercent ? Math.round(window * parseFloat(buffer) / 100) : buffer;
        if (bufferTokens >= window) {
          problems.push(
            `compaction.buffer resolves to ${bufferTokens} tokens, which is not below the window ` +
            `(${window}) of ${base}; opencode ignores it and falls back to window - max(15%, 16,000)`
          );
          bufferTokens = undefined;
        }
      }
      const effectiveBuffer = bufferTokens
        ?? Math.max(Math.floor(window * 0.15), window >= 32000 ? 16000 : 0);
      const ceiling = window - effectiveBuffer;
      if (keepValid && keepTokens !== undefined && keepTokens >= ceiling) {
        problems.push(
          `compaction.keep.tokens (${keepTokens}) must be less than the trigger ceiling ` +
          `(${ceiling}) of ${base}`
        );
      }
    }
  }
  return problems;
}

// Repo-level invariants from docs/UPGRADE.md section 4. These are not
// general-purpose config rules: they encode choices this repo deliberately
// made (automations off, browser denied, compaction prepay off, a pinned
// plugin, only the allowlisted experimental keys). They run on every validated
// config so the lint cannot drift from the runtime posture.
function checkRepoInvariants(parsed) {
  const problems = [];
  const permissions = Array.isArray(parsed.permissions) ? parsed.permissions : [];

  // Last-match-wins: a deny followed by a later allow is not an effective deny.
  // Check the last browser rule, not merely that a deny exists somewhere.
  const browserRules = permissions.filter((rule) => isRecord(rule) && rule.action === 'browser');
  const lastBrowser = browserRules[browserRules.length - 1];
  if (!lastBrowser || lastBrowser.resource !== '*' || lastBrowser.effect !== 'deny') {
    problems.push(
      'permissions must end with deny browser "*": a later allow would reopen the tool set'
    );
  }

  if (parsed.automations !== false) {
    problems.push(
      'automations must be false: scheduled prompts/shell/Code Mode are interactive-only here'
    );
  }

  for (const rule of permissions) {
    if (isRecord(rule) && DEPRECATED_PERMISSION_ACTIONS.has(rule.action)) {
      problems.push(
        `permission action "${rule.action}" was renamed to "generate_image"; ` +
        'the old action is remapped but remembered approvals are not'
      );
    }
  }

  if (!isRecord(parsed.compaction) || parsed.compaction.background !== false) {
    problems.push(
      'compaction.background must be false: this repo does not prepay a summary that may never be used'
    );
  }

  const plugins = Array.isArray(parsed.plugins) ? parsed.plugins : [];
  for (const spec of plugins) {
    if (typeof spec !== 'string') continue;
    const ref = spec.includes('#') ? spec.slice(spec.lastIndexOf('#') + 1) : '';
    if (!/^v?\d+\.\d+\.\d+$/.test(ref) && !/^[0-9a-f]{40}$/.test(ref)) {
      problems.push(
        `plugin "${spec}" is not pinned to an exact tag or commit; ` +
        'floating refs auto-update and bust the byte-stable prefix'
      );
    }
  }

  const experimental = isRecord(parsed.experimental) ? parsed.experimental : {};
  for (const key of Object.keys(experimental)) {
    if (!EXPERIMENTAL_KEYS.has(key)) {
      problems.push(
        `experimental.${key} is not enabled by this repo; only subagent_depth and policies are allowed ` +
        '(experimental flags such as mcp_apps/side_threads are valid v2.7.0 static keys, this repo keeps a narrower allowlist)'
      );
    }
  }

  const policies = Array.isArray(experimental.policies) ? experimental.policies : [];
  for (const policy of policies) {
    if (!isRecord(policy)) continue;
    if (policy.action === 'experimental.server.pair' && policy.resource !== '*') {
      problems.push(
        'experimental.server.pair policy resource must be "*": ' +
        'the managed policy action is all-or-nothing'
      );
    }
    if (policy.action === 'plugin.use' && policy.effect === 'allow'
      && policy.resource !== '*' && typeof policy.resource === 'string' && /[*?]/.test(policy.resource)) {
      for (const spec of plugins) {
        if (typeof spec === 'string'
          && /^(?:[^@\s]+@)?(?:git\+|github:|https?:)/.test(spec)) {
          problems.push(
            `plugin.use allow "${policy.resource}" uses a wildcard for Git/URL plugin ` +
            `"${spec}"; plugin.use (v2.5.0+) requires the exact source`
          );
        }
      }
    }
  }

  return problems;
}

function validate(filePath) {
  const absPath = path.resolve(filePath);
  if (!fs.existsSync(absPath)) {
    console.error(`  FAIL: not found: ${absPath}`);
    return false;
  }

  try {
    const raw = fs.readFileSync(absPath, 'utf-8');
    const stripped = stripJsonc(raw.replace(/^\uFEFF/, ''));
    const parsed = JSON.parse(stripped);

    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      console.error(`  FAIL: invalid: ${absPath}`);
      console.error('    config root must be a JSON object');
      return false;
    }

    // The repo's central invariant: never contain a top-level v1 key, because
    // v2 silently migrates or drops them per key, so the config that runs
    // stops matching this file. Nested keys are not checked here -- `mode` and
    // `tools` are legal inside v2 agent/provider objects.
    const legacy = Object.keys(parsed).filter((key) => V1_TOP_LEVEL_KEYS.has(key));
    if (legacy.length > 0) {
      console.error(`  FAIL: invalid: ${absPath}`);
      console.error(`    v1 top-level key(s) are silently migrated or dropped by v2: ${legacy.join(', ')}`);
      return false;
    }

    const unknown = Object.keys(parsed).filter(
      (key) => !NATIVE_TOP_LEVEL_KEYS.has(key) && !V1_TOP_LEVEL_KEYS.has(key)
    );
    if (unknown.length > 0) {
      console.error(`  FAIL: invalid: ${absPath}`);
      console.error(`    unknown top-level key(s) are silently dropped by v2: ${unknown.join(', ')}`);
      return false;
    }

    const problems = [
      ...checkModelLayers(parsed),
      ...checkNestedKeys(parsed),
      ...checkLimitsAndCompaction(parsed),
    ];
    if (problems.length > 0) {
      console.error(`  FAIL: invalid: ${absPath}`);
      for (const problem of problems) console.error(`    ${problem}`);
      return false;
    }

    const inlineProblems = checkInlineAgents(parsed);
    if (inlineProblems.length > 0) {
      console.error(`  FAIL: invalid: ${absPath}`);
      for (const problem of inlineProblems) console.error(`    ${problem}`);
      return false;
    }

    const repoProblems = checkRepoInvariants(parsed);
    if (repoProblems.length > 0) {
      console.error(`  FAIL: invalid: ${absPath}`);
      for (const problem of repoProblems) console.error(`    ${problem}`);
      return false;
    }

    console.log(`  OK: ${absPath}`);
    return true;
  } catch (e) {
    console.error(`  FAIL: invalid: ${absPath}`);
    console.error(`    ${e.message}`);
    return false;
  }
}

// Returns the list of problems found in one agent file; empty means valid.
// `context` is required: { globalDenies, models, skills }. A caller without it
// could not run the deny-overlap, model-reference, or skill-allow checks, so a
// default here would let a new call point skip them silently.
function checkAgentFrontmatter(absPath, context) {
  const blocks = fs.readFileSync(absPath, 'utf-8').replace(/^\uFEFF/, '').split(/\r?\n/);

  if (blocks[0].trim() !== '---') {
    return ['missing opening --- frontmatter block'];
  }

  let end = -1;
  for (let i = 1; i < blocks.length; i++) {
    if (blocks[i].trim() === '---') {
      end = i;
      break;
    }
  }
  if (end === -1) {
    return ['unterminated frontmatter: no closing ---'];
  }

  const problems = [];
  const allowed = [...AGENT_FRONTMATTER_KEYS].join(', ');
  const agentID = path.basename(absPath).replace(/\.md$/, '');
  let modelRef;
  for (let i = 1; i < end; i++) {
    const line = blocks[i];

    // A rule-looking line the line parser cannot read would otherwise be
    // skipped, so an allow could slip past the deny-overlap check. The same
    // parser reads one rule per line, so a flow-list `permissions:` key would
    // silently drop every rule after the first.
    const rule = parsePermissionRule(line);
    if (/^\s*-\s*\{/.test(line) && !rule) {
      problems.push(
        `line ${i + 1}: cannot parse permission rule; keep one permission rule per line`
      );
      continue;
    }
    if (/^\s*permissions:\s*\[.*\{/.test(line)) {
      problems.push(
        `line ${i + 1}: permissions flow list is not supported; keep one permission rule per line`
      );
      continue;
    }

    // Agent rules are appended after the global `permissions` list, so an
    // allow here wins over a global deny under last-match-wins. Flag any
    // edit/shell/read/external_directory allow that can reach a globally
    // denied resource.
    if (rule && rule.effect === 'allow' && OVERLAP_ACTIONS.has(rule.action)) {
      const deny = findDenyOverlap(rule.action, rule.resource, context.globalDenies);
      if (deny) {
        problems.push(
          `agent ${agentID}:${i + 1}: allow ${rule.action} "${rule.resource}" ` +
          `overlaps global deny "${deny.resource}"`
        );
      }
    }

    // A skill allow names a roster entry; an unknown id removes nothing and
    // silently leaves the agent without the workflow it was meant to load.
    if (rule && rule.effect === 'allow' && rule.action === 'skill' && rule.resource !== '*') {
      if (!context.skills.has(rule.resource)) {
        problems.push(
          `agent ${agentID}:${i + 1}: skill "${rule.resource}" is not a local skill ` +
          'or a wired superpowers skill'
        );
      }
    }

    // Top-level keys only: the pattern is anchored at column 0, so nested keys
    // (pushed under `permissions:` and indented) are never collected.
    const match = /^([A-Za-z_][\w-]*):/.exec(line);
    if (!match) continue;

    const key = match[1];
    if (key === 'model') {
      modelRef = line.replace(/^model:\s*/, '').trim().replace(/^(['"])(.*)\1$/, '$2');
    }
    if (AGENT_FRONTMATTER_KEYS.has(key)) continue;

    const convention = CONVENTION_AGENT_KEYS.get(key);
    if (convention !== undefined) {
      problems.push(`frontmatter key "${key}" at line ${i + 1}: ${convention}`);
      continue;
    }

    problems.push(
      LEGACY_AGENT_KEYS.has(key)
        ? `v1 frontmatter key "${key}" at line ${i + 1} is not a v2-native agent key; allowed keys: ${allowed}`
        : `frontmatter key "${key}" at line ${i + 1} is not a v2-native agent key (v1 spelling or unknown); allowed keys: ${allowed}`
    );
  }

  if (modelRef !== undefined && !context.models.has(modelRef)) {
    problems.push(
      `agent ${agentID}: model "${modelRef}" does not resolve to a configured ` +
      'provider/model#variant'
    );
  }
  return problems;
}

// The md-agent lint always compares against the repo's default config, even
// when the caller validated some other path. Returns null when that config
// cannot be read: an empty deny set would let every overlap check pass
// vacuously, which reads as "All checks passed" without checking anything.
function loadDefaultConfig() {
  if (!fs.existsSync(DEFAULT_CONFIG_PATH)) {
    console.error(`  FAIL: default config not found: ${DEFAULT_CONFIG_PATH}`);
    return null;
  }
  try {
    const raw = fs.readFileSync(DEFAULT_CONFIG_PATH, 'utf-8').replace(/^\uFEFF/, '');
    return JSON.parse(stripJsonc(raw));
  } catch (e) {
    console.error(`  FAIL: cannot parse default config: ${DEFAULT_CONFIG_PATH}`);
    console.error(`    ${e.message}`);
    return null;
  }
}

// provider/model plus every variant suffix the model declares. An agent model
// reference outside this set silently falls back or fails at runtime; the lint
// must catch the typo before it ships.
function collectModelRefs(parsed) {
  const refs = new Set();
  const providers = isRecord(parsed.providers) ? parsed.providers : {};
  for (const [providerID, provider] of Object.entries(providers)) {
    if (!isRecord(provider) || !isRecord(provider.models)) continue;
    for (const [modelID, model] of Object.entries(provider.models)) {
      if (!isRecord(model)) continue;
      refs.add(`${providerID}/${modelID}`);
      const variants = Array.isArray(model.variants) ? model.variants : [];
      for (const variant of variants) {
        if (isRecord(variant) && typeof variant.id === 'string') {
          refs.add(`${providerID}/${modelID}#${variant.id}`);
        }
      }
    }
  }
  return refs;
}

// Local skill IDs plus the superpowers skills this repo deliberately wires.
// A skill allow must name one of them; a typo silently removes the skill from
// that agent's roster.
function collectSkillIDs() {
  const ids = new Set(SUPERPOWERS_SKILLS);
  if (fs.existsSync(SKILLS_DIR)) {
    for (const entry of fs.readdirSync(SKILLS_DIR, { withFileTypes: true })) {
      if (entry.isDirectory()) ids.add(entry.name);
    }
  }
  return ids;
}

// Built-in agents + inline agents + agents/*.md files. Commands and
// default_agent resolve against this set.
function collectAgentIDs(parsed) {
  const ids = new Set(BUILTIN_AGENTS);
  const agents = isRecord(parsed.agents) ? parsed.agents : {};
  for (const id of Object.keys(agents)) ids.add(id);
  if (fs.existsSync(AGENTS_DIR)) {
    for (const name of fs.readdirSync(AGENTS_DIR)) {
      if (name.endsWith('.md')) ids.add(name.replace(/\.md$/, ''));
    }
  }
  return ids;
}

function lintAgentFrontmatter() {
  if (!fs.existsSync(AGENTS_DIR)) {
    console.error(`  FAIL: agent directory not found: ${AGENTS_DIR}`);
    return false;
  }

  const files = fs.readdirSync(AGENTS_DIR).filter((name) => name.endsWith('.md')).sort();
  if (files.length === 0) {
    console.error(`  FAIL: no agent files found in ${AGENTS_DIR}`);
    return false;
  }

  const parsed = loadDefaultConfig();
  if (parsed === null) {
    console.error('  FAIL: agent reference checks skipped: no readable default config');
    return false;
  }
  const context = {
    globalDenies: collectGlobalDenies(parsed),
    models: collectModelRefs(parsed),
    skills: collectSkillIDs(),
  };
  let ok = true;
  for (const name of files) {
    const absPath = path.join(AGENTS_DIR, name);
    const problems = checkAgentFrontmatter(absPath, context);
    if (problems.length === 0) {
      console.log(`  OK: ${absPath}`);
      continue;
    }
    console.error(`  FAIL: ${absPath}`);
    for (const problem of problems) console.error(`    ${problem}`);
    ok = false;
  }
  return ok;
}

// The config side of the same reference graph: the top-level model,
// default_agent, every inline agent model, and every command's agent must
// resolve. These typos are silent at runtime (a dead command, a missing agent,
// or a fallback model), so they fail here instead.
function lintConfigReferences() {
  const parsed = loadDefaultConfig();
  if (parsed === null) {
    console.error('  FAIL: config reference check skipped: no readable default config');
    return false;
  }

  const models = collectModelRefs(parsed);
  const agentIDs = collectAgentIDs(parsed);
  const problems = [];

  if (typeof parsed.model === 'string' && !models.has(parsed.model)) {
    problems.push(`model "${parsed.model}" does not resolve to a configured provider/model#variant`);
  }
  if (typeof parsed.default_agent === 'string' && !agentIDs.has(parsed.default_agent)) {
    problems.push(`default_agent "${parsed.default_agent}" is not a known agent`);
  }

  const agents = isRecord(parsed.agents) ? parsed.agents : {};
  for (const [name, agent] of Object.entries(agents)) {
    if (!isRecord(agent) || typeof agent.model !== 'string') continue;
    if (!models.has(agent.model)) {
      problems.push(`agents.${name}.model "${agent.model}" does not resolve to a configured provider/model#variant`);
    }
  }

  const commands = isRecord(parsed.commands) ? parsed.commands : {};
  for (const [name, command] of Object.entries(commands)) {
    if (!isRecord(command) || typeof command.agent !== 'string') continue;
    if (!agentIDs.has(command.agent)) {
      problems.push(`commands.${name}.agent "${command.agent}" is not a known agent`);
    }
  }

  if (problems.length > 0) {
    console.error(`  FAIL: ${DEFAULT_CONFIG_PATH}`);
    for (const problem of problems) console.error(`    ${problem}`);
    return false;
  }
  console.log('  OK: config model/agent references');
  return true;
}

// Returns the list of problems found in one skill file; empty means valid. The
// files carry a deliberately small frontmatter (name, description, at most a
// license or metadata map), so a line-based parser covers them and the repo
// stays dependency-free.
function checkSkillFrontmatter(absPath, dirName) {
  const lines = fs.readFileSync(absPath, 'utf-8').replace(/^\uFEFF/, '').split(/\r?\n/);

  if (lines[0].trim() !== '---') {
    return ['missing opening --- frontmatter block: line 1 is not "---"'];
  }

  let end = -1;
  for (let i = 1; i < lines.length; i++) {
    if (lines[i].trim() === '---') {
      end = i;
      break;
    }
  }
  if (end === -1) {
    return ['unterminated frontmatter: no closing ---'];
  }

  const problems = [];
  const values = {};
  const allowed = [...SKILL_FRONTMATTER_KEYS].join(', ');

  for (let i = 1; i < end; i++) {
    const line = lines[i];
    if (line.trim() === '' || line.startsWith('#')) continue;
    // Indented lines are nested values (allowed-tools entries, metadata maps)
    // or block-scalar continuations; only column-0 keys are linted.
    if (/^\s/.test(line)) continue;

    const match = /^([A-Za-z_][\w-]*):(.*)$/.exec(line);
    if (!match) {
      problems.push(`malformed frontmatter at line ${i + 1}: expected "key: value"`);
      continue;
    }

    const key = match[1];
    if (!SKILL_FRONTMATTER_KEYS.has(key)) {
      problems.push(`frontmatter key "${key}" at line ${i + 1} is not allowed; allowed keys: ${allowed}`);
      continue;
    }

    const value = match[2].trim().replace(/^(['"])(.*)\1$/, '$2').trim();
    if (value !== '') values[key] = value;
  }

  // The directory name is the skill's identity in the roster and in every
  // agent's allowlist; a mismatch registers the file under a name no allow
  // rule mentions, so the skill silently disappears.
  if (!values.name) {
    problems.push('missing non-empty "name:" in frontmatter');
  } else if (values.name !== dirName) {
    problems.push(`frontmatter name "${values.name}" must match the skill directory "${dirName}"`);
  }
  if (!values.description) {
    problems.push('missing non-empty "description:" in frontmatter');
  }
  return problems;
}

function lintSkillFrontmatter() {
  if (!fs.existsSync(SKILLS_DIR)) {
    console.error(`  FAIL: skill directory not found: ${SKILLS_DIR}`);
    return false;
  }

  const names = fs.readdirSync(SKILLS_DIR, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map((entry) => entry.name)
    .sort();
  if (names.length === 0) {
    console.error(`  FAIL: no skill directories found in ${SKILLS_DIR}`);
    return false;
  }

  let ok = true;
  for (const name of names) {
    const absPath = path.join(SKILLS_DIR, name, 'SKILL.md');
    const problems = fs.existsSync(absPath)
      ? checkSkillFrontmatter(absPath, name)
      : ['missing SKILL.md'];
    if (problems.length === 0) {
      console.log(`  OK: ${absPath}`);
      continue;
    }
    console.error(`  FAIL: ${absPath}`);
    for (const problem of problems) console.error(`    ${problem}`);
    ok = false;
  }
  return ok;
}

// Sum the first `description:` line of every local skill. The frontmatter lint
// already proved the line exists; this pass makes its always-on cost visible
// and fails when the roster crosses the budget.
function lintSkillBudget() {
  if (!fs.existsSync(SKILLS_DIR)) {
    console.error(`  FAIL: skill directory not found: ${SKILLS_DIR}`);
    return false;
  }
  let total = 0;
  let counted = 0;
  for (const entry of fs.readdirSync(SKILLS_DIR, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const file = path.join(SKILLS_DIR, entry.name, 'SKILL.md');
    if (!fs.existsSync(file)) continue;
    const lines = fs.readFileSync(file, 'utf-8').replace(/^\uFEFF/, '').split(/\r?\n/);
    let end = -1;
    for (let i = 1; i < lines.length; i += 1) {
      if (lines[i].trim() === '---') {
        end = i;
        break;
      }
    }
    for (let i = 1; i < (end === -1 ? lines.length : end); i += 1) {
      const match = /^description:\s*(.*)$/.exec(lines[i]);
      if (!match) continue;
      total += match[1].trim().length;
      counted += 1;
      break;
    }
  }
  if (total > SKILL_DESCRIPTION_BUDGET) {
    console.error(`  FAIL: skill description budget ${SKILL_DESCRIPTION_BUDGET} chars exceeded: ${total} chars across ${counted} skills`);
    console.error('    short descriptions keep the per-turn roster cheap; trim or merge skills before adding more');
    return false;
  }
  console.log(`  OK: skill descriptions ${total} chars (budget ${SKILL_DESCRIPTION_BUDGET})`);
  return true;
}

// AGENTS.md is injected into every request of every agent, so its size is a
// per-turn cost like the skill roster. The budget is measured in code points
// (BOM stripped, CRLF included) and is a repo convention, not a loader limit.
// A missing AGENTS.md is reported by lintRepoFiles; this pass only checks the
// budget when the file exists.
function lintAgentsBudget() {
  const agentsMd = path.join(REPO_ROOT, 'opencode', 'AGENTS.md');
  if (!fs.existsSync(agentsMd)) return true;
  const text = fs.readFileSync(agentsMd, 'utf-8').replace(/^\uFEFF/, '');
  const count = [...text].length;
  if (count > AGENTS_MD_CHAR_CEILING) {
    console.error(`  FAIL: AGENTS.md char budget ${AGENTS_MD_CHAR_CEILING} exceeded: ${count} code points`);
    console.error('    AGENTS.md is the always-on global prefix; trim wording or fold rules before adding more');
    return false;
  }
  console.log(`  OK: AGENTS.md ${count} code points (ceiling ${AGENTS_MD_CHAR_CEILING})`);
  return true;
}

// The global rules file is discovered from the config directory. If it is
// missing, the loader falls back to CLAUDE.md (or nothing), so the rules this
// repo depends on silently disappear. Check existence only; content review is
// an agent/human task, not a parser.
function lintRepoFiles() {
  let ok = true;
  const agentsMd = path.join(REPO_ROOT, 'opencode', 'AGENTS.md');
  if (!fs.existsSync(agentsMd)) {
    console.error(`  FAIL: ${agentsMd}`);
    console.error('    missing AGENTS.md: the loader would fall back to CLAUDE.md or no global rules');
    ok = false;
  } else {
    console.log('  OK: opencode/AGENTS.md present');
  }

  // Old Code Mode tool paths were direct tool names before v2.4.0. A hardcoded
  // path in the config or an agent prompt silently points at a tool that no
  // longer exists; docs may mention the migration, but executable material may
  // not.
  const obsolete = /tools\.opencode\.session_(rename|move)|session_(rename|move)/;
  const agentsDir = path.join(REPO_ROOT, 'opencode', 'agents');
  const agentFiles = fs.existsSync(agentsDir)
    ? fs.readdirSync(agentsDir)
      .filter((name) => name.endsWith('.md'))
      .map((name) => path.join(agentsDir, name))
    : [];
  const scanFiles = [path.join(REPO_ROOT, 'opencode', 'opencode.jsonc'), ...agentFiles];
  for (const file of scanFiles) {
    if (!fs.existsSync(file)) continue;
    if (!obsolete.test(fs.readFileSync(file, 'utf-8'))) continue;
    console.error(`  FAIL: ${file}`);
    console.error('    obsolete Code Mode session tool path: use tools.opencode.session.rename / .move');
    ok = false;
  }
  if (ok) console.log('  OK: no obsolete Code Mode session tool paths');
  return ok;
}

// The README pair is the one place in the repo where line endings are part of
// the contract: both files are mirrored paragraph-for-paragraph and live
// outside git's normalization when a checkout runs with `core.autocrlf=false`.
// `.gitattributes` pins the checkout side (`*.md text eol=crlf`); this catches
// a writer that normalized a single line before the file ever reached git.
const README_FILES = ['README.md', 'README.en-US.md'];

function countLineEndings(bytes) {
  let crlf = 0;
  let loneLf = 0;
  for (let i = 0; i < bytes.length; i += 1) {
    if (bytes[i] !== 0x0a) continue;
    if (i > 0 && bytes[i - 1] === 0x0d) crlf += 1;
    else loneLf += 1;
  }
  return { crlf, loneLf };
}

function lintReadmeLineEndings() {
  let ok = true;
  for (const name of README_FILES) {
    const absPath = path.join(REPO_ROOT, name);
    if (!fs.existsSync(absPath)) {
      console.error(`  FAIL: ${absPath}`);
      console.error('    missing README');
      ok = false;
      continue;
    }
    const { crlf, loneLf } = countLineEndings(fs.readFileSync(absPath));
    if (crlf > 0 && loneLf === 0) {
      console.log(`  OK: ${absPath} (CRLF ${crlf})`);
      continue;
    }
    console.error(`  FAIL: ${absPath}`);
    console.error(`    mixed line endings: ${crlf} CRLF, ${loneLf} lone LF; both READMEs must be CRLF-only`);
    ok = false;
  }
  return ok;
}

// The two READMEs are mirrored by section: the text differs by language, so
// compare the heading level at each position, not the words. `#` lines inside
// fenced code blocks are comments, not headings, so skip the fences.
function readmeHeadingLevels(fileName) {
  const absPath = path.join(REPO_ROOT, fileName);
  if (!fs.existsSync(absPath)) return null;
  const lines = fs.readFileSync(absPath, 'utf-8').replace(/^\uFEFF/, '').split(/\r?\n/);
  const levels = [];
  let inFence = false;
  for (const line of lines) {
    if (/^\s*```/.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const match = /^(#{1,6})\s+\S/.exec(line);
    if (match) levels.push(match[1].length);
  }
  return { levels, inFence };
}

function lintReadmeHeadings() {
  const zh = readmeHeadingLevels(README_FILES[0]);
  const en = readmeHeadingLevels(README_FILES[1]);
  if (zh === null || en === null) {
    console.error('  FAIL: README heading check skipped: missing README');
    return false;
  }
  if (zh.inFence || en.inFence) {
    console.error('  FAIL: unterminated code fence in a README; heading structure cannot be compared');
    return false;
  }
  if (zh.levels.length !== en.levels.length) {
    console.error(
      `  FAIL: heading count differs: ${README_FILES[0]} has ${zh.levels.length}, ` +
      `${README_FILES[1]} has ${en.levels.length}`
    );
    return false;
  }
  for (let i = 0; i < zh.levels.length; i++) {
    if (zh.levels[i] !== en.levels[i]) {
      console.error(
        `  FAIL: heading ${i + 1} level differs: ` +
        `${README_FILES[0]} h${zh.levels[i]}, ${README_FILES[1]} h${en.levels[i]}`
      );
      return false;
    }
  }
  console.log(`  OK: README heading structure (${zh.levels.length} headings, levels aligned)`);
  return true;
}

function main() {
  const targets = process.argv.slice(2).length > 0
    ? process.argv.slice(2)
    : [path.join(REPO_ROOT, 'opencode', 'opencode.jsonc')];

  console.log('Validating OpenCode JSONC configs...\n');

  let allValid = true;
  for (const target of targets) {
    if (!validate(target)) allValid = false;
  }

  // Always runs: the agent files carry the same v1-routing hazard as the config
  // files, and an explicit config path argument must not silence that check.
  console.log('\nLinting agent frontmatter...\n');
  if (!lintAgentFrontmatter()) allValid = false;

  console.log('\nLinting config model/agent references...\n');
  if (!lintConfigReferences()) allValid = false;

  console.log('\nLinting skill frontmatter...\n');
  if (!lintSkillFrontmatter()) allValid = false;

  console.log('\nLinting skill description budget...\n');
  if (!lintSkillBudget()) allValid = false;

  console.log('\nLinting README line endings...\n');
  if (!lintReadmeLineEndings()) allValid = false;

  console.log('\nLinting README headings...\n');
  if (!lintReadmeHeadings()) allValid = false;

  console.log('\nLinting AGENTS.md char budget...\n');
  if (!lintAgentsBudget()) allValid = false;

  console.log('\nLinting repo files...\n');
  if (!lintRepoFiles()) allValid = false;

  console.log(allValid ? '\nAll checks passed.' : '\nSome checks failed.');
  process.exit(allValid ? 0 : 1);
}

if (require.main === module) main();

module.exports = { stripJsonc };
