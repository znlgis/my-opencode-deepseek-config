#!/usr/bin/env node
/**
 * estimate-cost.js — Estimate a session's DeepSeek API cost from token counts.
 *
 * Reads the USD-per-1M-token cost table from opencode/opencode.jsonc
 * (providers.deepseek.models, v2-native cost shape) and prints the estimated
 * cost for each model.
 * Plain Node, zero dependencies — mirrors validate-jsonc.js.
 *
 * Usage:
 *   node estimate-cost.js [--input N] [--output N] [--cache-read N] [--cache-write N]
 *
 * Token-count convention:
 *   --input       full prompt tokens as reported by the API (cache hits included)
 *   --cache-read  subset of --input billed at the cache-read rate
 *   --cache-write subset of --input billed at the cache-write rate
 * The two cache counts are disjoint subsets of --input, so only the remainder
 * (input - cache-read - cache-write) is billed at the full input rate.
 *
 * Defaults match the README worked example: 200K input, 150K cache hits, 30K output.
 * Token counts are in raw tokens (not per-1M); the script divides internally.
 */

const fs = require('fs');
const path = require('path');

function stripJsonc(source) {
  const out = [];
  let inString = false;
  let inBlockComment = false;
  let escape = false;
  let i = 0;

  while (i < source.length) {
    const ch = source[i];
    const next = source[i + 1];

    if (escape) {
      out.push(ch);
      escape = false;
      i++;
      continue;
    }
    if (ch === '\\') {
      out.push(ch);
      escape = true;
      i++;
      continue;
    }
    if (inBlockComment) {
      if (ch === '*' && next === '/') {
        inBlockComment = false;
        i += 2;
        continue;
      }
      i++;
      continue;
    }
    if (inString) {
      out.push(ch);
      if (ch === '"') inString = false;
      i++;
      continue;
    }
    if (ch === '"') {
      out.push(ch);
      inString = true;
      i++;
      continue;
    }
    if (ch === '/' && next === '/') {
      while (i < source.length && source[i] !== '\n') i++;
      continue;
    }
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

function parseArgs(argv) {
  const args = { input: 200000, output: 30000, cacheRead: 150000, cacheWrite: 0 };
  const flags = {
    '--input': 'input',
    '--output': 'output',
    '--cache-read': 'cacheRead',
    '--cache-write': 'cacheWrite',
  };
  for (let i = 0; i < argv.length; i++) {
    const flag = argv[i];
    // --config is consumed by main() before this parser runs.
    if (flag === '--config') {
      i++;
      continue;
    }
    const key = flags[flag];
    if (key === undefined) {
      console.error(`Unknown argument: ${flag}`);
      console.error(
        'Usage: node estimate-cost.js [--config <path>] [--input N] [--output N] ' +
        '[--cache-read N] [--cache-write N]'
      );
      process.exit(1);
    }
    const raw = argv[i + 1];
    const val = Number(raw);
    if (raw === undefined || raw === '' || !Number.isFinite(val) || val < 0) {
      console.error(`Invalid value for ${flag}: ${raw === undefined ? '<missing>' : JSON.stringify(raw)}`);
      process.exit(1);
    }
    args[key] = val;
    i++;
  }
  return args;
}

function loadCostTable(configPath) {
  const abs = path.resolve(configPath);
  const raw = fs.readFileSync(abs, 'utf-8');
  const parsed = JSON.parse(stripJsonc(raw.replace(/^\uFEFF/, '')));
  const models = parsed.providers && parsed.providers.deepseek
    ? parsed.providers.deepseek.models
    : {};
  return Object.entries(models).map(([id, cfg]) => ({
    id,
    // v2-native cost is an array of tiers; this config uses a single tier.
    cost: (Array.isArray(cfg.cost) ? cfg.cost[0] : cfg.cost) || {},
  }));
}

function main() {
  const configIndex = process.argv.indexOf('--config');
  if (configIndex !== -1 &&
      (process.argv[configIndex + 1] === undefined || process.argv[configIndex + 1] === '')) {
    console.error('Missing value for --config');
    console.error('Usage: node estimate-cost.js [--config <path>] [--input N] [--output N] [--cache-read N] [--cache-write N]');
    process.exit(1);
  }
  const configPath = configIndex !== -1
    ? process.argv[configIndex + 1]
    : path.resolve(__dirname, '..', 'opencode', 'opencode.jsonc');
  const { input, output, cacheRead, cacheWrite } = parseArgs(process.argv.slice(2));

  if (cacheRead + cacheWrite > input) {
    console.error(
      `Invalid token counts: --cache-read (${cacheRead}) + --cache-write (${cacheWrite}) ` +
      `= ${cacheRead + cacheWrite} exceeds --input (${input}). ` +
      'Both cache counts are subsets of --input, so together they cannot exceed it.'
    );
    process.exit(1);
  }

  const table = loadCostTable(configPath);
  if (table.length === 0) {
    console.error('No cost table found in ' + configPath);
    process.exit(1);
  }

  const rows = table.map(({ id, cost }) => {
    const cache = cost.cache || {};
    const inputCost = Math.max(0, input - cacheRead - cacheWrite) * (cost.input || 0) / 1e6;
    const cacheCost = cacheRead * (cache.read || 0) / 1e6;
    const writeCost = cacheWrite * (cache.write || 0) / 1e6;
    const outputCost = output * (cost.output || 0) / 1e6;
    const total = inputCost + cacheCost + writeCost + outputCost;
    return { id, inputCost, cacheCost, writeCost, outputCost, total };
  });

  const cheapest = rows.reduce((a, b) => (b.total < a.total ? b : a));

  console.log(`Cost estimate (tokens: ${input} input, ${cacheRead} cache-read, ${cacheWrite} cache-write, ${output} output)\n`);
  console.log('Model'.padEnd(32) + 'input-miss'.padEnd(12) + 'cache-read'.padEnd(12) + 'cache-write'.padEnd(13) + 'output'.padEnd(10) + 'total');
  for (const r of rows) {
    const usd = (n) => '$' + n.toFixed(4);
    console.log(
      r.id.padEnd(32) +
      usd(r.inputCost).padEnd(12) +
      usd(r.cacheCost).padEnd(12) +
      usd(r.writeCost).padEnd(13) +
      usd(r.outputCost).padEnd(10) +
      usd(r.total)
    );
  }
  console.log(`\nCheapest: ${cheapest.id} (${'$' + cheapest.total.toFixed(4)})`);
}

main();
