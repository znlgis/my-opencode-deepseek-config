#!/usr/bin/env node
/**
 * falsify-validate.js -- mutation harness for scripts/validate-jsonc.js.
 *
 * The validator being green only proves it did not crash. This harness proves
 * it can fail: every automated trap in docs/UPGRADE.md section 4 (plus the
 * validator's other passes) gets a minimal mutant, and the mutant must make the
 * validator exit non-zero with the expected check message. A mutant that
 * merely breaks parsing (or fails a different check) is reported as
 * WRONG-FAILURE, not KILLED.
 *
 * Zero dependencies, Node built-ins only.
 *
 * Usage:
 *   node scripts/falsify-validate.js --run
 *   node scripts/falsify-validate.js --run --only=T01,E02
 *   node scripts/falsify-validate.js --report
 *   node scripts/falsify-validate.js --report --write
 *   node scripts/falsify-validate.js --check-report
 *   node scripts/falsify-validate.js --self-test
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');
const { stripJsonc } = require('./validate-jsonc.js');

const REPO_ROOT = path.resolve(__dirname, '..');
const MATRIX_PATH = path.join(__dirname, 'trap-coverage.json');
const UPGRADE_PATH = path.join(REPO_ROOT, 'docs', 'UPGRADE.md');
const VALIDATOR_PATH = path.join(REPO_ROOT, 'scripts', 'validate-jsonc.js');
const REPORT_PATH = path.join(REPO_ROOT, 'docs', 'TRAP-COVERAGE.md');

function readText(file) {
  return fs.readFileSync(file, 'utf-8').replace(/^\uFEFF/, '');
}

function writeText(file, text) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, 'utf-8');
}

function loadMatrix() {
  return JSON.parse(readText(MATRIX_PATH));
}

// docs/UPGRADE.md section 4 is the single source of truth for trap numbers and
// titles. The matrix only stores how each one is checked, so adding a trap
// without a check fails the matrix-coverage assertion instead of drifting.
function parseTraps() {
  const lines = readText(UPGRADE_PATH).split(/\r?\n/);
  const start = lines.findIndex((line) => /^## 4\./.test(line));
  const end = lines.findIndex((line, index) => index > start && /^## 5\./.test(line));
  if (start < 0 || end < 0) throw new Error('cannot find docs/UPGRADE.md section 4');
  const traps = new Map();
  for (const line of lines.slice(start, end)) {
    const match = /^(\d+)\.\s+\*\*(.+?)\*\*/.exec(line);
    if (match) traps.set(Number(match[1]), match[2]);
  }
  return traps;
}

function copyFile(from, to) {
  fs.mkdirSync(path.dirname(to), { recursive: true });
  fs.copyFileSync(from, to);
}

// Only the files the validator reads are copied. Copying video-studio's whole
// asset tree per mutant would make this slower for no extra coverage.
function makeFixture() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'validate-falsify-'));
  copyFile(VALIDATOR_PATH, path.join(dir, 'scripts', 'validate-jsonc.js'));
  copyFile(path.join(REPO_ROOT, 'opencode', 'opencode.jsonc'), path.join(dir, 'opencode', 'opencode.jsonc'));
  copyFile(path.join(REPO_ROOT, 'opencode', 'AGENTS.md'), path.join(dir, 'opencode', 'AGENTS.md'));
  copyFile(path.join(REPO_ROOT, 'README.md'), path.join(dir, 'README.md'));
  copyFile(path.join(REPO_ROOT, 'README.en-US.md'), path.join(dir, 'README.en-US.md'));

  const agentsDir = path.join(REPO_ROOT, 'opencode', 'agents');
  for (const name of fs.readdirSync(agentsDir)) {
    if (name.endsWith('.md')) copyFile(path.join(agentsDir, name), path.join(dir, 'opencode', 'agents', name));
  }

  const skillsDir = path.join(REPO_ROOT, 'opencode', 'skills');
  for (const entry of fs.readdirSync(skillsDir, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const skillFile = path.join(skillsDir, entry.name, 'SKILL.md');
    if (fs.existsSync(skillFile)) copyFile(skillFile, path.join(dir, 'opencode', 'skills', entry.name, 'SKILL.md'));
  }
  return dir;
}

function getAt(root, at) {
  let value = root;
  for (const key of at) {
    if (value === undefined || value === null) return undefined;
    value = value[key];
  }
  return value;
}

function setAt(root, at, value) {
  if (at.length === 0) throw new Error('empty path');
  let target = root;
  for (const key of at.slice(0, -1)) {
    if (target[key] === undefined || target[key] === null || typeof target[key] !== 'object') {
      target[key] = {};
    }
    target = target[key];
  }
  target[at[at.length - 1]] = value;
}

function matchesWhere(value, where) {
  return Object.entries(where).every(([key, expected]) => value && value[key] === expected);
}

function readConfig(fixture) {
  const file = path.join(fixture, 'opencode', 'opencode.jsonc');
  return JSON.parse(stripJsonc(readText(file)));
}

function writeConfig(fixture, config) {
  writeText(path.join(fixture, 'opencode', 'opencode.jsonc'), JSON.stringify(config, null, 2) + '\n');
}

function insertFrontmatterLine(fixture, relativePath, line) {
  const file = path.join(fixture, relativePath);
  const lines = readText(file).split(/\r?\n/);
  let end = -1;
  for (let i = 1; i < lines.length; i += 1) {
    if (lines[i].trim() === '---') {
      end = i;
      break;
    }
  }
  if (end < 0) throw new Error(`no closing frontmatter delimiter in ${relativePath}`);
  lines.splice(end, 0, line);
  writeText(file, lines.join('\n'));
}

function applyMutant(fixture, mutant) {
  switch (mutant.type) {
    case 'json-set': {
      const config = readConfig(fixture);
      setAt(config, mutant.at, mutant.value);
      writeConfig(fixture, config);
      return;
    }
    case 'json-push': {
      const config = readConfig(fixture);
      const array = getAt(config, mutant.at);
      if (!Array.isArray(array)) throw new Error(`path is not an array: ${mutant.at.join('.')}`);
      array.push(mutant.value);
      writeConfig(fixture, config);
      return;
    }
    case 'json-remove': {
      const config = readConfig(fixture);
      const array = getAt(config, mutant.at);
      if (!Array.isArray(array)) throw new Error(`path is not an array: ${mutant.at.join('.')}`);
      const kept = array.filter((item) => !matchesWhere(item, mutant.where));
      if (kept.length === array.length) throw new Error('json-remove matched nothing');
      setAt(config, mutant.at, kept);
      writeConfig(fixture, config);
      return;
    }
    case 'frontmatter-insert': {
      insertFrontmatterLine(fixture, mutant.path, mutant.line);
      return;
    }
    case 'text-replace': {
      const file = path.join(fixture, mutant.path);
      const text = readText(file);
      const count = text.split(mutant.find).length - 1;
      if (count !== 1) throw new Error(`text-replace expected one match in ${mutant.path}, got ${count}`);
      writeText(file, text.replace(mutant.find, mutant.replace));
      return;
    }
    case 'delete-file': {
      fs.rmSync(path.join(fixture, mutant.path));
      return;
    }
    case 'crlf-to-lf': {
      const file = path.join(fixture, mutant.path);
      const text = readText(file);
      const index = text.indexOf('\r\n');
      if (index < 0) throw new Error(`no CRLF in ${mutant.path}`);
      writeText(file, text.slice(0, index) + '\n' + text.slice(index + 2));
      return;
    }
    case 'description-pad': {
      const file = path.join(fixture, mutant.path);
      const lines = readText(file).split(/\r?\n/);
      let padded = false;
      for (let i = 1; i < lines.length; i += 1) {
        const match = /^(description:\s*)(.*)$/.exec(lines[i]);
        if (!match) continue;
        lines[i] = match[1] + match[2] + 'x'.repeat(mutant.count || 2000);
        padded = true;
        break;
      }
      if (!padded) throw new Error(`no description line in ${mutant.path}`);
      writeText(file, lines.join('\n'));
      return;
    }
    case 'append-text': {
      const file = path.join(fixture, mutant.path);
      writeText(file, readText(file) + (mutant.text || ''));
      return;
    }
    case 'append-pad': {
      const file = path.join(fixture, mutant.path);
      writeText(file, readText(file) + 'x'.repeat(mutant.count || 5000));
      return;
    }
    default:
      throw new Error(`unknown mutant type: ${mutant.type}`);
  }
}

function runValidator(cwd) {
  const result = spawnSync(process.execPath, [path.join(cwd, 'scripts', 'validate-jsonc.js')], {
    cwd,
    encoding: 'utf8',
    timeout: 120000,
  });
  return {
    status: result.status,
    output: `${result.stdout || ''}${result.stderr || ''}`,
    error: result.error,
  };
}

function runCase(entry) {
  const fixture = makeFixture();
  try {
    applyMutant(fixture, entry.mutant);
    const result = runValidator(fixture);
    if (result.error) return { verdict: 'ERROR', detail: String(result.error) };
    if (result.status === 0) {
      return { verdict: 'SURVIVED', detail: 'validator stayed green' };
    }
    if (result.output.includes(entry.expect)) {
      return { verdict: 'KILLED', detail: entry.expect };
    }
    const tail = result.output.trim().split(/\r?\n/).slice(-6).join(' | ');
    return { verdict: 'WRONG-FAILURE', detail: `exit ${result.status} without "${entry.expect}": ${tail}` };
  } catch (error) {
    return { verdict: 'MUTATION-ERROR', detail: error.message };
  } finally {
    fs.rmSync(fixture, { recursive: true, force: true });
  }
}

function runRealConfig() {
  const result = runValidator(REPO_ROOT);
  if (result.error) throw new Error(String(result.error));
  return result;
}

function checkMatrix(traps, matrix) {
  const problems = [];
  const byTrap = new Map();
  for (const entry of matrix.traps) {
    if (byTrap.has(entry.trap)) problems.push(`trap ${entry.trap} is listed more than once`);
    byTrap.set(entry.trap, entry);
  }
  for (const number of traps.keys()) {
    if (!byTrap.has(number)) problems.push(`trap ${number} has no matrix entry`);
  }
  for (const entry of matrix.traps) {
    if (!traps.has(entry.trap)) problems.push(`trap ${entry.trap} does not exist in UPGRADE.md`);
    if (entry.kind === 'auto') {
      if (!entry.mutant) problems.push(`trap ${entry.trap}: auto entry has no mutant`);
      if (!entry.expect) problems.push(`trap ${entry.trap}: auto entry has no expect`);
    } else if (entry.kind === 'manual') {
      if (!entry.command || !entry.expected) problems.push(`trap ${entry.trap}: manual entry needs command + expected`);
    } else {
      problems.push(`trap ${entry.trap}: unknown kind "${entry.kind}"`);
    }
  }
  const seenExtra = new Set();
  for (const entry of matrix.extraChecks) {
    if (seenExtra.has(entry.id)) problems.push(`extra ${entry.id} is listed more than once`);
    seenExtra.add(entry.id);
    if (!entry.mutant || !entry.expect) problems.push(`extra ${entry.id}: needs mutant + expect`);
  }
  return problems;
}

function md(value) {
  return String(value).replace(/\|/g, '\\|').replace(/\r?\n/g, ' ');
}

function buildReport(traps, matrix) {
  const lines = [
    '# 陷阱到检查的覆盖表',
    '',
    '由 `node scripts/falsify-validate.js --report --write` 生成；源数据是',
    '`scripts/trap-coverage.json`。`manual` 项不是通过：它有可复现命令与预期输出，',
    '但没有自动证伪；`auto` 项由 `--run` 注入 mutant 并要求 validator 非 0 退出。',
    '',
    '| # | 处置 | 检查 | 证据 |',
    '| --- | --- | --- | --- |',
  ];
  for (const entry of matrix.traps) {
    const title = traps.get(entry.trap) || '';
    const evidence = (entry.kind === 'auto'
      ? `mutant: ${entry.mutant.type} ${entry.mutant.path}; expect: \`${md(entry.expect)}\``
      : `manual: \`${md(entry.command)}\`; expected: ${md(entry.expected)}`)
      + (entry.note ? `; note: ${md(entry.note)}` : '');
    lines.push(`| ${entry.trap} | ${entry.kind} | ${md(title)} — ${md(entry.check)} | ${evidence} |`);
  }
  lines.push('', '## Validator 既有检查的额外 mutant', '');
  lines.push('| ID | 检查 | mutant |', '| --- | --- | --- |');
  for (const entry of matrix.extraChecks) {
    lines.push(`| ${entry.id} | ${md(entry.check)} | ${entry.mutant.type} ${entry.mutant.path} |`);
  }
  lines.push('');
  return lines.join('\n');
}

function printReport(traps, matrix, write) {
  const text = buildReport(traps, matrix);
  if (write) {
    fs.mkdirSync(path.dirname(REPORT_PATH), { recursive: true });
    fs.writeFileSync(REPORT_PATH, text.replace(/\n/g, '\r\n'), 'utf-8');
    console.log(`wrote ${path.relative(REPO_ROOT, REPORT_PATH)}`);
  } else {
    console.log(text);
  }
}

function reportFresh(traps, matrix) {
  if (!fs.existsSync(REPORT_PATH)) return false;
  const actual = fs.readFileSync(REPORT_PATH, 'utf-8').replace(/\r\n/g, '\n');
  return actual === buildReport(traps, matrix);
}

function selfTest() {
  const noop = makeFixture();
  const noopResult = runValidator(noop);
  fs.rmSync(noop, { recursive: true, force: true });
  if (noopResult.status !== 0) {
    console.error('SELF-TEST FAIL: the unmutated fixture is not green');
    return false;
  }

  const broken = makeFixture();
  writeText(path.join(broken, 'opencode', 'opencode.jsonc'), '{');
  const brokenResult = runValidator(broken);
  fs.rmSync(broken, { recursive: true, force: true });
  if (brokenResult.status === 0) {
    console.error('SELF-TEST FAIL: a syntax-broken config stayed green');
    return false;
  }
  if (brokenResult.output.includes('inert key(s) temperature')) {
    console.error('SELF-TEST FAIL: syntax failure matched a real check message');
    return false;
  }
  console.log('SELF-TEST PASS: no-op survives, syntax bomb is not a false kill');
  return true;
}

function main() {
  const args = process.argv.slice(2);
  const matrix = loadMatrix();
  const traps = parseTraps();
  const matrixProblems = checkMatrix(traps, matrix);
  if (matrixProblems.length > 0) {
    console.error('MATRIX FAIL:');
    for (const problem of matrixProblems) console.error(`  - ${problem}`);
    process.exit(1);
  }

  if (args.includes('--self-test')) {
    process.exit(selfTest() ? 0 : 1);
  }

  if (args.includes('--report')) {
    printReport(traps, matrix, args.includes('--write'));
    return;
  }

  if (args.includes('--check-report')) {
    if (!reportFresh(traps, matrix)) {
      console.error('REPORT STALE: run node scripts/falsify-validate.js --report --write');
      process.exit(1);
    }
    console.log('REPORT: up to date');
    return;
  }

  if (!reportFresh(traps, matrix)) {
    console.error('REPORT STALE: run node scripts/falsify-validate.js --report --write');
    process.exit(1);
  }

  const onlyArg = args.find((arg) => arg.startsWith('--only='));
  const only = onlyArg ? new Set(onlyArg.slice('--only='.length).split(',').map((id) => id.trim())) : null;

  const real = runRealConfig();
  if (real.status !== 0) {
    console.error('REAL CONFIG FAIL:');
    console.error(real.output);
    process.exit(1);
  }
  console.log('REAL CONFIG: PASS (validator exit 0)');

  const autoTraps = matrix.traps.filter((entry) => entry.kind === 'auto');
  const manualTraps = matrix.traps.filter((entry) => entry.kind === 'manual');
  const autoResults = [];
  for (const entry of autoTraps) {
    const id = `T${String(entry.trap).padStart(2, '0')}`;
    if (only && !only.has(id) && !only.has(String(entry.trap))) continue;
    autoResults.push({ id, ...runCase(entry) });
  }
  const extraResults = [];
  for (const entry of matrix.extraChecks) {
    if (only && !only.has(entry.id)) continue;
    extraResults.push({ id: entry.id, ...runCase(entry) });
  }

  const all = [...autoResults, ...extraResults];
  for (const result of all) {
    console.log(`  ${result.verdict.padEnd(16)} ${result.id}  ${result.detail}`);
  }

  const bad = all.filter((result) => result.verdict !== 'KILLED');
  const killed = all.length - bad.length;
  console.log('');
  console.log(`TRAP MATRIX: ${matrix.traps.length}/${traps.size} covered (${autoTraps.length} auto, ${manualTraps.length} manual, 0 uncovered)`);
  console.log(`AUTO CHECKS: ${killed}/${all.length} killed`);
  if (manualTraps.length > 0) console.log(`MANUAL: ${manualTraps.length} (not counted as pass; see --report)`);
  if (bad.length > 0) {
    console.error(`FAIL: ${bad.length} automated check(s) did not kill their mutant`);
    process.exit(1);
  }
}

main();
