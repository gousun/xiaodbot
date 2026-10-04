#!/usr/bin/env node
/**
 * Convenience dispatcher: hand one numbered brief (outbox/NNNN-*.md) to the ZCode worker
 * on the persistent worker session, then report where the receipt (inbox/NNNN-*.md) must land.
 *
 * Usage: node zcode-dispatch.cjs outbox/0002-foo.md [--fresh] [--discuss] [--write]
 *   默认 --mode build（只读）；--write 显式放开为 --mode edit；--yolo 仅在 Lead 明确批准时用
 */
const { spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const BRIDGE = __dirname;
const args = process.argv.slice(2);
const briefRel = args.find(a => !a.startsWith('--'));
if (!briefRel) { console.error('usage: node zcode-dispatch.cjs <brief-file> [--fresh] [--discuss] [--write]'); process.exit(2); }
const fresh = args.includes('--fresh');
const discuss = args.includes('--discuss');
const mode = args.includes('--yolo') ? 'yolo' : (args.includes('--write') ? 'edit' : 'build');
const timeoutMin = Number((args.find(a => a.startsWith('--timeout-min=')) || '--timeout-min=20').split('=')[1]) || 20;

const briefPath = path.resolve(BRIDGE, '..', briefRel.replace(/^\.agent-bridge[\\/]/, ''));
const base = path.basename(briefPath);
const num = (base.match(/^(\d+)/) || [, ''])[1];
if (!num) { console.error('brief file must start with a number, e.g. 0002-foo.md'); process.exit(2); }
const inboxPath = path.join(BRIDGE, 'inbox', base);

const sessionFile = path.join(BRIDGE, 'session.json');
let sessionId = null;
try { sessionId = JSON.parse(fs.readFileSync(sessionFile, 'utf8')).workerSessionId; } catch {}

function extractResponse(stdout) {
  const starts = [];
  for (let i = stdout.indexOf('\n{'); i !== -1; i = stdout.indexOf('\n{', i + 1)) starts.push(i + 1);
  if (stdout.startsWith('{')) starts.unshift(0);
  for (let i = starts.length - 1; i >= 0; i--) {
    try { const o = JSON.parse(stdout.slice(starts[i])); if (o && typeof o.response === 'string') return o.response; } catch {}
  }
  return null;
}

const rel = p => path.relative(path.resolve(BRIDGE, '..'), p).replace(/\\/g, '/');
const canWrite = (mode === 'edit' || mode === 'yolo');

const prompt = [
  ...(fresh ? ['新会话：先完整读 .agent-bridge/HANDOFF.md（交接文档，替代旧会话上下文），再读简报。'] : []),
  discuss
    ? '讨论轮：先读完下面文件，然后给出你的判断、反对意见与替代方案，不要直接执行。'
    : '执行轮：严格按任务简报执行，不要扩大范围。',
  '简报: ' + rel(briefPath),
  canWrite
    ? '回执写到: ' + rel(inboxPath) + '（格式见 .agent-bridge/PROTOCOL.md 第 6 节）'
    : '本轮权限档是 ' + mode + '（只读），你没有写文件权限：不要尝试写任何文件，' +
      '把完整报告作为你的最终回复正文输出，Lead 会替你落盘到 ' + rel(inboxPath),
  '只允许新建/覆盖你自己的回执文件与简报允许的交付物；禁止改动其它已有文件。',
  canWrite
    ? '完成后只回复: DONE / BLOCKED / FAILED（不要长篇复述）。'
    : '报告正文用 Markdown，第一行标题为: ' + base,
].join('\n');

const label = num + '-' + base.replace(/^\d+-|\.md$/g, '');
const cliArgs = [path.join(BRIDGE, 'zcode-bridge.cjs'), '--prompt', prompt, '--mode', mode, '--json', '--label', label, '--timeout', String(timeoutMin * 60000)];
if (!fresh && sessionId) cliArgs.push('--resume', sessionId);
else cliArgs.push('--fresh');

console.log('[dispatch] brief=' + base + ' mode=' + mode + ' session=' + (fresh ? 'FRESH' : sessionId));
const r = spawnSync(process.execPath, cliArgs, { stdio: 'inherit', cwd: BRIDGE });

// build/plan 档下 Worker 没有写权限：由 Lead 把它的回复正文落盘成回执
if (!canWrite) {
  try {
    const rec = JSON.parse(fs.readFileSync(path.join(BRIDGE, 'logs', label + '.json'), 'utf8'));
    const resp = extractResponse(rec.stdout || '');
    if (resp && resp.trim()) {
      fs.writeFileSync(inboxPath, resp.trim() + '\n', 'utf8');
      console.log('[dispatch] 回执已由 Lead 落盘: ' + rel(inboxPath) + ' (' + resp.length + ' chars)');
    } else console.error('[dispatch] 未从回复中取到正文，回执未落盘');
  } catch (e) { console.error('[dispatch] capture 失败: ' + e.message); }
}
process.exit(r.status === null ? 1 : r.status);
