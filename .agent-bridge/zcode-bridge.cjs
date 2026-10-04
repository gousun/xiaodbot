#!/usr/bin/env node
/**
 * DSH <-> zcode bridge driver. v2 (硬化的版本，修掉 0002 回执指出的 6 个问题)
 *
 *   node zcode-bridge.cjs --prompt-file <path> | --prompt <text>
 *        [--cwd <dir>] [--resume <sess_id>] [--continue] [--fresh]
 *        [--mode build|edit|plan|yolo] [--json] [--timeout <ms>] [--label <name>]
 *        (默认 --mode build：只读+安全命令。写任务必须由 Lead 显式传 --mode edit)
 *        [--no-lock]
 *
 * v2 修复（对应 inbox/0002-zcode-integration.md §7）:
 *   1. 支持 --fresh（v1 会 throw unknown arg，dispatch --fresh 因此必崩）
 *   2. sessionId 优先从 --json 载荷解析，regex 仅作兜底
 *   3. 同一 session 加排他锁，避免并发 --resume 交错污染上下文
 *   4. 超时用 taskkill /T /F 杀整棵进程树，不留孙进程
 *   5. 启动时比对 CLI 版本与 config.expectedCliVersion，不匹配则告警
 *   6. 退出码语义化：124 = 超时，125 = 被锁挡住
 */
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');

const BRIDGE = __dirname;
const CFG = JSON.parse(fs.readFileSync(path.join(BRIDGE, 'config.json'), 'utf8'));

function parseArgs(argv) {
  const out = { mode: 'build', json: false, timeout: 1200000, extra: [], fresh: false, lock: true };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const next = () => argv[++i];
    if (a === '--prompt-file') out.promptFile = next();
    else if (a === '--prompt') out.prompt = next();
    else if (a === '--cwd') out.cwd = next();
    else if (a === '--resume') out.resume = next();
    else if (a === '--continue') out.cont = true;
    else if (a === '--fresh') out.fresh = true;
    else if (a === '--no-lock') out.lock = false;
    else if (a === '--mode') out.mode = next();
    else if (a === '--timeout') out.timeout = Number(next());
    else if (a === '--label') out.label = next();
    else if (a === '--json') out.json = true;
    else if (a === '--no-color') { /* default */ }
    else if (a === '--extra') out.extra.push(next());
    else throw new Error('unknown arg: ' + a);
  }
  return out;
}

/** 从 --json 载荷里取 sessionId；失败再退回 regex */
function extractSessionId(stdout) {
  const starts = [];
  for (let i = stdout.indexOf('\n{'); i !== -1; i = stdout.indexOf('\n{', i + 1)) starts.push(i + 1);
  if (stdout.startsWith('{')) starts.unshift(0);
  for (let i = starts.length - 1; i >= 0; i--) {
    try { const o = JSON.parse(stdout.slice(starts[i])); if (o && typeof o.sessionId === 'string') return o.sessionId; } catch {}
  }
  const m = stdout.match(/sess_[0-9a-f-]{36}/);
  return m ? m[0] : null;
}

function acquireLock(key) {
  const lockDir = path.join(BRIDGE, 'logs');
  fs.mkdirSync(lockDir, { recursive: true });
  const lockPath = path.join(lockDir, 'sess-' + String(key).replace(/[^\w.-]/g, '_') + '.lock');
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const fd = fs.openSync(lockPath, 'wx');
      fs.writeSync(fd, JSON.stringify({ pid: process.pid, at: new Date().toISOString() }));
      fs.closeSync(fd);
      return lockPath;
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
      let owner = null;
      try { owner = JSON.parse(fs.readFileSync(lockPath, 'utf8')); } catch {}
      let alive = false;
      if (owner && owner.pid) { try { process.kill(owner.pid, 0); alive = true; } catch { alive = false; } }
      if (alive) {
        console.error('bridge: session 已被占用 (pid ' + owner.pid + ', since ' + owner.at + ') -> 拒绝并发，退出 125');
        console.error('bridge: 若确认是残留锁，删除 ' + lockPath + ' 后重试');
        process.exit(125);
      }
      console.error('bridge: 清理残留锁 ' + lockPath);
      try { fs.unlinkSync(lockPath); } catch {}
    }
  }
  throw new Error('cannot acquire lock ' + lockPath);
}

function checkCliVersion() {
  try {
    const { spawnSync } = require('child_process');
    const r = spawnSync(CFG.nodeExe, [CFG.zcodeEntry, 'version'], { encoding: 'utf8', timeout: 30000, windowsHide: true });
    const v = (r.stdout || '').trim();
    if (CFG.expectedCliVersion && v && v !== CFG.expectedCliVersion) {
      console.error('bridge: [WARN] zcode CLI 版本从 ' + CFG.expectedCliVersion + ' 变为 ' + v +
        ' —— 三个 ZCODE_*_PROVIDER_CONFIG_FILE 环境变量名是逆向所得，升级后请重新验证注入仍然生效。');
    }
    return v;
  } catch (e) { return null; }
}

const args = parseArgs(process.argv.slice(2));
const prompt = args.promptFile ? fs.readFileSync(args.promptFile, 'utf8') : args.prompt;
if (!prompt) { console.error('bridge: no prompt given'); process.exit(2); }

const cwd = args.cwd || CFG.projectCwd;
const label = args.label || ('msg-' + new Date().toISOString().replace(/[:.]/g, '-'));
const cliVersion = checkCliVersion();

const cliArgs = [CFG.zcodeEntry, '-p', prompt, '--cwd', cwd, '--mode', args.mode, '--no-color'];
if (args.resume && !args.fresh) cliArgs.push('--resume', args.resume);
else if (args.cont && !args.fresh) cliArgs.push('--continue');
if (args.json) cliArgs.push('--json');
for (const e of args.extra) cliArgs.push(e);

const env = {
  ...process.env,
  ZCODE_BUILTIN_PROVIDER_CONFIG_FILE: CFG.builtinProvider,
  ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE: CFG.builtinProvider,
  ZCODE_PERSONAL_PROVIDER_CONFIG_FILE: CFG.personalProvider,
};

const lockPath = (args.lock && args.resume && !args.fresh) ? acquireLock(args.resume) : null;
const releaseLock = () => { if (lockPath) { try { fs.unlinkSync(lockPath); } catch {} } };

const startedAt = Date.now();
const child = spawn(CFG.nodeExe, cliArgs, { cwd, env, windowsHide: true });

let stdout = '', stderr = '', timedOut = false;
child.stdout.on('data', d => { stdout += d.toString('utf8'); process.stdout.write(d); });
child.stderr.on('data', d => { stderr += d.toString('utf8'); process.stderr.write(d); });

const timer = setTimeout(() => {
  timedOut = true;
  console.error('\nbridge: TIMEOUT after ' + args.timeout + 'ms -> taskkill /T /F pid ' + child.pid);
  try {
    require('child_process').spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true });
  } catch { try { child.kill(); } catch {} }
}, args.timeout);

child.on('error', e => { clearTimeout(timer); releaseLock(); console.error('bridge: spawn error ' + e.message); process.exit(3); });

child.on('close', code => {
  clearTimeout(timer);
  releaseLock();
  const durationMs = Date.now() - startedAt;
  const sessionId = extractSessionId(stdout);
  const record = {
    label, cwd, mode: args.mode, resume: args.resume || null, fresh: !!args.fresh, cont: !!args.cont,
    cliVersion, promptChars: prompt.length, exitCode: code, timedOut, durationMs,
    startedAt: new Date(startedAt).toISOString(), sessionId, stdout, stderr,
  };
  const logDir = path.join(BRIDGE, 'logs');
  fs.mkdirSync(logDir, { recursive: true });
  const logPath = path.join(logDir, label + '.json');
  fs.writeFileSync(logPath, JSON.stringify(record, null, 2), 'utf8');
  const summary = { label, exitCode: code, timedOut, durationMs, sessionId, cliVersion, logPath };
  fs.writeFileSync(logPath.replace(/\.json$/, '.meta.json'), JSON.stringify(summary, null, 2), 'utf8');
  console.error('\nbridge-meta: ' + JSON.stringify(summary));
  process.exit(timedOut ? 124 : (code === null ? 1 : code));
});
