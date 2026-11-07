// Browser-level EventSource duplicate/restart QA against an isolated in-memory mock.
const { chromium } = require('/home/gousun/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const webRoot = path.resolve(__dirname, '../web');
let streamId = crypto.randomUUID();
let eventId = 0;
let events = [];
let turns = [];
let clients = new Set();
let eventRequests = [];
let turnsReads = 0;
let nextTurn = 0;

function sendJson(res, payload, status = 200) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  res.end(JSON.stringify(payload));
}
function writeEvent(client, event) {
  client.res.write(`id: ${event.id}\nevent: message\ndata: ${JSON.stringify(event)}\n\n`);
  client.cursor = Math.max(client.cursor, Number(event.id) || 0);
}
function publish(type, turn_id = null, data = {}, duplicate = false) {
  const event = { id: ++eventId, stream_id: streamId, type, turn_id, time: new Date().toISOString(), data };
  events.push(event);
  for (const client of clients) {
    if (!client.res.destroyed && event.id > client.cursor) {
      writeEvent(client, event);
      if (duplicate) writeEvent(client, event);
    }
  }
  return event;
}
function closeStreams() {
  for (const client of [...clients]) client.res.end();
  clients.clear();
}
function route(req, res) {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (url.pathname === '/api/events') {
    const headerCursor = req.headers['last-event-id'];
    const cursor = Number(headerCursor ?? url.searchParams.get('after') ?? 0) || 0;
    eventRequests.push({ streamId, query: url.searchParams.get('after'), header: headerCursor || null, cursor });
    res.writeHead(200, { 'content-type': 'text/event-stream; charset=utf-8', 'cache-control': 'no-cache', connection: 'keep-alive' });
    res.flushHeaders();
    const client = { res, cursor };
    clients.add(client);
    res.on('close', () => clients.delete(client));
    if (cursor > eventId) {
      writeEvent(client, { id: eventId, stream_id: streamId, type: 'resync', turn_id: null, time: new Date().toISOString(), data: {} });
    } else if (cursor === 0 && events.length === 0) {
      writeEvent(client, { id: 0, stream_id: streamId, type: 'resync', turn_id: null, time: new Date().toISOString(), data: {} });
    } else {
      for (const event of events) if (event.id > cursor) writeEvent(client, event);
    }
    return;
  }
  if (url.pathname === '/api/turns' && req.method === 'GET') {
    turnsReads++;
    return sendJson(res, { ok: true, turns: turns.slice(-50) });
  }
  if (url.pathname === '/api/turns' && req.method === 'POST') {
    let body = '';
    req.on('data', chunk => body += chunk);
    req.on('end', () => {
      const turn_id = `mock-turn-${++nextTurn}`;
      const item = { turn_id, text: JSON.parse(body || '{}').text || '', status: 'queued' };
      turns.push(item);
      sendJson(res, { ok: true, turn_id });
    });
    return;
  }
  if (url.pathname === '/api/state') return sendJson(res, { ok: true, laya: { ok: false }, runtime: { ready: true }, counts: { memories: 0 } });
  if (url.pathname === '/api/persona') return sendJson(res, { ok: true, persona: { text: '', revision: 0 } });
  if (url.pathname === '/api/conversation') return sendJson(res, { ok: true, turns: [] });
  if (url.pathname.startsWith('/api/')) return sendJson(res, { ok: true, jobs: [], tree: [], result: {} });
  const rel = url.pathname === '/' ? 'index.html' : decodeURIComponent(url.pathname.slice(1));
  const file = path.resolve(webRoot, rel);
  if (!file.startsWith(webRoot + path.sep)) return sendJson(res, { ok: false }, 404);
  fs.readFile(file, (err, bytes) => {
    if (err) return sendJson(res, { ok: false }, 404);
    const type = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html';
    res.writeHead(200, { 'content-type': `${type}; charset=utf-8`, 'cache-control': 'no-store' });
    res.end(bytes);
  });
}

(async () => {
  const server = http.createServer(route);
  let browser;
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const origin = `http://127.0.0.1:${server.address().port}`;
    browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', headless: true, args: ['--no-sandbox'] });
    const context = await browser.newContext();
    await context.addInitScript(() => {
      Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: { speak() {}, cancel() {} } });
    });
    const pages = [await context.newPage(), await context.newPage()];
    const errors = [];
    for (const page of pages) page.on('pageerror', e => errors.push(e.message));
    await Promise.all(pages.map(page => page.goto(origin)));
    await Promise.all(pages.map(page => page.waitForFunction(() => eventSource && eventStreamId)));
    for (const page of pages) await page.evaluate(() => { window.__playCount = 0; window.playAction = () => { window.__playCount++; }; });

    await pages[0].locator('#text-input').fill('first turn');
    await pages[0].locator('#send-btn').click();
    const firstId = await pages[0].locator('.bubble.bot[data-turn-id]').last().getAttribute('data-turn-id');
    publish('turn.queued', firstId);
    await pages[1].waitForFunction(id => turnMap.has(id), firstId);
    publish('reply.delta', firstId, { text: 'once' }, true);
    await Promise.all(pages.map(page => page.waitForFunction(id => turnMap.get(id)?.body.textContent === 'once', firstId)));
    const duplicateDeltaOnce = await Promise.all(pages.map(page => page.evaluate(id => turnMap.get(id).body.textContent, firstId)));

    publish('turn.cancelled', firstId, {});
    await Promise.all(pages.map(page => page.waitForFunction(id => turnMap.get(id)?.cancelled === true, firstId)));
    publish('action.ready', firstId, { status: 'ready', action: { name: 'mock' } });
    await new Promise(resolve => setTimeout(resolve, 100));
    const lateOldCandidateIgnored = await pages[0].evaluate(() => window.__playCount === 0);

    await pages[0].locator('#text-input').fill('next turn');
    await pages[0].locator('#send-btn').click();
    await pages[0].waitForFunction(() => document.querySelectorAll('.bubble.bot[data-turn-id]').length >= 2);
    const secondId = await pages[0].locator('.bubble.bot[data-turn-id]').last().getAttribute('data-turn-id');
    publish('action.ready', secondId, { status: 'ready', action: { name: 'mock' } }, true);
    try { await pages[0].waitForFunction(() => window.__playCount === 1, null, { timeout: 3000 }); }
    catch (_) { throw new Error(`ready not applied (${firstId} -> ${secondId}): ${JSON.stringify(await pages[0].evaluate(id => ({ count: window.__playCount, latestTurnId, eventCursor, turn: turnMap.get(id) && { status: turnMap.get(id).status, cancelled: turnMap.get(id).cancelled, actionOutcome: turnMap.get(id).actionOutcome } }), secondId))}`); }
    const duplicateReadyOnce = await pages[0].evaluate(() => window.__playCount === 1);

    // A same-epoch disconnect exercises reconnect with the current event cursor.
    const sentBeforeDisconnect = eventId;
    closeStreams();
    await new Promise(resolve => setTimeout(resolve, 1400));
    const sameEpochReconnect = eventRequests.some(item => item.streamId === streamId && item.cursor >= sentBeforeDisconnect);

    // Simulate a service restart: old future cursors must trigger resync, then
    // the browser must reconnect from zero and accept the new stream's low IDs.
    const previousStream = streamId;
    streamId = crypto.randomUUID(); eventId = 0; events = [];
    turns = [{ turn_id: 'restart-snapshot', text: 'snapshot marker', status: 'queued' }];
    const readsBeforeRestart = turnsReads;
    closeStreams();
    await Promise.all(pages.map(page => page.waitForFunction(id => eventStreamId === id, streamId, { timeout: 5000 })));
    await Promise.all(pages.map(page => page.waitForFunction(() => turnMap.has('restart-snapshot'), null, { timeout: 5000 })));
    publish('reply.delta', 'restart-snapshot', { text: 'new epoch' });
    await Promise.all(pages.map(page => page.waitForFunction(() => turnMap.get('restart-snapshot')?.body.textContent === 'new epoch')));
    const restartStream = streamId;
    const restartRecovered = eventRequests.some(item => item.streamId === streamId && item.query === '0') && turnsReads >= readsBeforeRestart + 2;
    const perTabEpoch = await Promise.all(pages.map(page => page.evaluate(() => ({ stream: eventStreamId, cursor: eventCursor }))));

    // Invalid/idless IDs retain legacy behavior; valid duplicate IDs are dropped.
    const compatibility = await pages[0].evaluate(id => {
      const before = turnMap.get(id).body.textContent;
      onRuntimeEvent({ type: 'reply.delta', turn_id: id, data: { text: ' legacy' } });
      const afterIdless = turnMap.get(id).body.textContent;
      const result = onRuntimeEvent({ id: true, type: 'reply.delta', turn_id: id, data: { text: ' invalid' } });
      pendingTurnEvents.push({ id: 1, stream_id: eventStreamId, type: 'reply.delta', turn_id: id, data: { text: ' replay' } });
      eventCursor = 20;
      replayPendingTurnEvents(id);
      const replayCursor = eventCursor;
      const duplicateReplayDropped = onRuntimeEvent({ id: 1, stream_id: eventStreamId, type: 'reply.delta', turn_id: id, data: { text: ' duplicate' } }) === false;
      return { before, afterIdless, invalidAccepted: result, replayCursor, duplicateReplayDropped };
    }, 'restart-snapshot');
    const legacyReadsBefore = turnsReads;
    const legacyRequestsBefore = eventRequests.length;
    streamId = crypto.randomUUID(); eventId = 0; events = [];
    closeStreams();
    const legacyEpochUpgrade = await pages[0].evaluate(id => {
      // Model an already-open legacy page that had a high cursor before the
      // server began tagging a newly restarted stream with an epoch.
      eventStreamId = null;
      eventCursor = 88;
      return onRuntimeEvent({ id: 0, stream_id: id, type: 'resync', turn_id: null, data: {} });
    }, streamId);
    await Promise.all(pages.map(page => page.waitForFunction(id => eventStreamId === id, streamId, { timeout: 3000 })));
    for (let tries = 0; tries < 60 && (turnsReads < legacyReadsBefore + 2 || eventRequests.length <= legacyRequestsBefore + 1); tries++) await new Promise(resolve => setTimeout(resolve, 25));
    publish('reply.delta', 'restart-snapshot', { text: ' legacy epoch' });
    await Promise.all(pages.map(page => page.waitForFunction(() => eventCursor === 1)));
    const legacyEpochRebased = legacyEpochUpgrade && turnsReads >= legacyReadsBefore + 2 && eventRequests.slice(legacyRequestsBefore).filter(item => item.streamId === streamId && item.query === '0').length >= 2;
    const result = {
      duplicateDeltaOnce: duplicateDeltaOnce.every(value => value === 'once'),
      lateOldCandidateIgnored,
      duplicateReadyOnce,
      sameEpochReconnect,
      restartRecovered,
      previousStreamRetired: previousStream !== restartStream && perTabEpoch.every(item => item.stream === restartStream),
      perTabEpoch,
      compatibility: compatibility.afterIdless === 'new epoch legacy' && compatibility.invalidAccepted === true && compatibility.replayCursor === 20 && compatibility.duplicateReplayDropped,
      legacyEpochRebased,
      eventRequests: eventRequests.map(item => ({ streamId: item.streamId, query: item.query, cursor: item.cursor })),
      turnsReads,
      errors,
    };
    result.passed = result.duplicateDeltaOnce && result.lateOldCandidateIgnored && result.duplicateReadyOnce && result.sameEpochReconnect && result.restartRecovered && result.previousStreamRetired && result.compatibility && result.legacyEpochRebased && errors.length === 0;
    console.log(JSON.stringify(result, null, 2));
    if (!result.passed) process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    closeStreams();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
