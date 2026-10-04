#!/usr/bin/env node
/**
 * 给 ZCode worker 发一段即席消息（续用主会话，除非 --fresh）。
 *
 *   node .agent-bridge/zcode-say.cjs "把这句话发给 zcode"
 *   node .agent-bridge/zcode-say.cjs --file .agent-bridge/msg.txt
 *   node .agent-bridge/zcode-say.cjs "..." --fresh --mode plan
 */
const { spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const BRIDGE = __dirname;
const argv = process.argv.slice(2);
let text = null, file = null, fresh = false, mode = 'build', label = 'say-' + Date.now();
for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (a === '--file') file = argv[++i];
  else if (a === '--fresh') fresh = true;
  else if (a === '--mode') mode = argv[++i];
  else if (a === '--label') label = argv[++i];
  else if (!a.startsWith('--') && text === null) text = a;
}
if (file) text = fs.readFileSync(path.resolve(file), 'utf8');
if (!text) { console.error('usage: node zcode-say.cjs "<message>" [--file f] [--fresh] [--mode m] [--label l]'); process.exit(2); }

let sessionId = null;
try { sessionId = JSON.parse(fs.readFileSync(path.join(BRIDGE, 'session.json'), 'utf8')).workerSessionId; } catch {}

const args = [path.join(BRIDGE, 'zcode-bridge.cjs'), '--prompt', text, '--mode', mode, '--json', '--label', label, '--timeout', '900000'];
if (!fresh && sessionId) args.push('--resume', sessionId);
console.log('[say] -> zcode session=' + (fresh ? 'FRESH' : sessionId) + ' chars=' + text.length);
const r = spawnSync(process.execPath, args, { stdio: 'inherit', cwd: BRIDGE });
process.exit(r.status === null ? 1 : r.status);
