const { chromium } = require('/home/gousun/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const { spawn } = require('child_process');
const fs = require('fs');
const artifactDir = '/home/gousun/.codex/artifacts/spheribot-20261008-followup/ui';
fs.mkdirSync(artifactDir, { recursive: true });

(async () => {
  const server = spawn('python', ['robot/pc/tests/ui_refusal_server.py'], { cwd: process.cwd(), stdio: ['ignore', 'pipe', 'pipe'] });
  let serverOutput = '';
  server.stdout.on('data', chunk => { serverOutput += chunk.toString(); });
  server.stderr.on('data', chunk => { serverOutput += chunk.toString(); });
  const waitForServer = async () => {
    for (let i = 0; i < 60; i++) {
      if (server.exitCode != null) throw new Error(`fake server exited: ${serverOutput}`);
      try { const response = await fetch('http://127.0.0.1:7866/api/state'); if (response.ok) return; } catch (_) {}
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error(`fake server did not start: ${serverOutput}`);
  };
  let browser;
  try {
    await waitForServer();
    browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      window.__spoken = [];
      Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: { speak(utterance) { __spoken.push(utterance.text); setTimeout(() => utterance.onend && utterance.onend(), 5); }, cancel() {} } });
    });
    await page.goto('http://127.0.0.1:7866');
    await page.waitForTimeout(250);
    const submit = async text => {
      await page.locator('#text-input').fill(text);
      await page.locator('#send-btn').click();
      return page.locator('.bubble.bot[data-turn-id]').last();
    };
    const waitTag = async (locator, predicate, timeout = 8000) => {
      const end = Date.now() + timeout;
      while (Date.now() < end) {
        const value = await locator.locator('.tag').textContent().catch(() => '');
        if (predicate(value || '')) return value;
        await page.waitForTimeout(30);
      }
      throw new Error(`tag did not reach expected state; saw: ${await locator.locator('.tag').textContent().catch(() => '')}`);
    };
    const refused = await submit('拒绝');
    const refusedText = await waitTag(refused, text => text === '动作未执行');
    const refusedId = await refused.getAttribute('data-turn-id');
    const refusedDetails = await page.locator('#action-diagnostics').textContent();
    await page.screenshot({ path: `${artifactDir}/ui-state-1440.png`, fullPage: true });
    const deviceState = await page.locator('#device-state').textContent();
    const failed = await submit('失败');
    await waitTag(failed, text => text === '动作处理失败');
    const failedId = await failed.getAttribute('data-turn-id');
    const failedDetails = await page.locator('#action-diagnostics').textContent();
    const recovery = await submit('拒绝后恢复');
    const recoveryText = await waitTag(recovery, text => text.includes('后台处理结束'));
    await submit('迟到取消');
    const cancelled = page.locator('.bubble.bot[data-turn-id]').last();
    await cancelled.locator('.turn-cancel').waitFor({ state: 'visible', timeout: 700 });
    const cancelButtonBefore = await cancelled.locator('.turn-cancel').count();
    await cancelled.locator('.turn-cancel').click();
    const cancelButtonAfter = await cancelled.locator('.turn-cancel').count();
    await waitTag(cancelled, text => text.startsWith('已取消'));
    const cancelledId = await cancelled.getAttribute('data-turn-id');
    const cancelledTurn = page.locator(`.bubble.bot[data-turn-id="${cancelledId}"]`);
    await page.evaluate(id => {
      window.onRuntimeEvent({ type: 'action.ready', turn_id: id, data: { action: null, status: 'refused', reason: '迟到的拒绝' } });
      window.onRuntimeEvent({ type: 'action.complete', turn_id: id, data: { status: 'refused', reason: '迟到的拒绝' } });
    }, cancelledId);
    await page.waitForTimeout(1300);
    const cancelledText = await cancelled.locator('.tag').textContent();
    const ambiguous = await submit('含糊');
    const ambiguousText = await waitTag(ambiguous, text => text === '动作意图不明确');
    const ambiguousDetails = await page.locator('#action-diagnostics').textContent();
    const ambiguousId = await ambiguous.getAttribute('data-turn-id');
    await page.evaluate(id => window.onRuntimeEvent({ type: 'action.plan', turn_id: id, data: { status: 'ready', intent: '迟到结果', action_plan: { source: 'late' } } }), cancelledId);
    await page.waitForTimeout(80);
    const postPlanTag = await cancelledTurn.locator('.tag').textContent();
    const postPlanCancelledFlag = await page.evaluate(id => turnMap.get(id)?.cancelled, cancelledId);
    const cancellationWinsPlan = postPlanTag.startsWith('已取消') && postPlanCancelledFlag === true;
    await page.reload();
    const restoredRefused = page.locator(`.bubble.bot[data-turn-id="${refusedId}"]`);
    const restoredFailed = page.locator(`.bubble.bot[data-turn-id="${failedId}"]`);
    const restoredCancelled = page.locator(`.bubble.bot[data-turn-id="${cancelledId}"]`);
    await restoredRefused.waitFor();
    await restoredFailed.waitFor();
    await restoredCancelled.waitFor();
    await waitTag(restoredRefused, text => text === '动作未执行');
    await waitTag(restoredFailed, text => text === '动作处理失败');
    await waitTag(restoredCancelled, text => text.startsWith('已取消'));
    await page.evaluate(id => window.onRuntimeEvent({ type: 'action.plan', turn_id: id, data: { status: 'ready', intent: '迟到候选', action_plan: { source: 'late' } } }), cancelledId);
    await page.evaluate(id => window.onRuntimeEvent({ type: 'action.ready', turn_id: id, data: { status: 'failed', reason: '迟到失败' } }), cancelledId);
    await page.waitForTimeout(60);
    const cancellationSnapshotWins = (await restoredCancelled.locator('.tag').textContent()).startsWith('已取消');
    const restoredAmbiguous = page.locator(`.bubble.bot[data-turn-id="${ambiguousId}"]`);
    await restoredAmbiguous.waitFor();
    await waitTag(restoredAmbiguous, text => text === '动作意图不明确');
    const restoredPlanDetails = await page.locator('#action-diagnostics').textContent();
    const resyncAction = await page.locator('#current-action').textContent();
    await page.evaluate(() => window.onRuntimeEvent({ type: 'resync', turn_id: null, data: {} }));
    await page.waitForTimeout(100);
    const resyncTag = await restoredAmbiguous.locator('.tag').textContent();
    await page.setViewportSize({ width: 768, height: 900 });
    await page.screenshot({ path: `${artifactDir}/ui-state-768.png`, fullPage: true });
    const restoredTags = await page.locator('.bubble.bot[data-turn-id]').evaluateAll(nodes => nodes.map(node => ({text: node.previousElementSibling?.textContent, tag: node.querySelector('.tag')?.textContent})));
    const result = {
      refused: refusedText === '动作未执行' && refusedDetails.includes('安全策略未允许此动作'),
      deviceExplicitlyDisconnected: deviceState === '设备：未连接',
      failed: failedDetails.includes('Agent 状态：failed') && failedDetails.includes('安全校验失败'),
      recovered: recoveryText.includes('后台处理结束') && !(await recovery.textContent()).includes('旧拒绝提示'),
      ambiguous: ambiguousText === '动作意图不明确' && ambiguousDetails.includes('请说明方向'),
      restoredActionPlan: restoredPlanDetails.includes('请说明方向') && resyncTag === '动作意图不明确' && resyncAction.includes('待机'),
      restoredRefusalAndFailure: (await restoredRefused.locator('.tag').textContent()) === '动作未执行' && (await restoredFailed.locator('.tag').textContent()) === '动作处理失败',
      cancellationSnapshotWins,
      cancellationWins: cancelledText.startsWith('已取消'),
      cancelledText,
      cancelButtonBefore, cancelButtonAfter,
      cancellationWinsPlan, postPlanTag, postPlanCancelledFlag, ambiguousId,
      restoredTags,
      errors,
    };
    result.passed = result.refused && result.failed && result.recovered && result.ambiguous && result.restoredActionPlan && result.restoredRefusalAndFailure && result.cancellationWins && result.cancellationWinsPlan && result.cancellationSnapshotWins && result.deviceExplicitlyDisconnected && errors.length === 0;
    console.log(JSON.stringify(result, null, 2));
    fs.writeFileSync(`${artifactDir}/ui-refusal-qa-result.json`, JSON.stringify(result, null, 2));
    if (!result.passed) process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    server.kill('SIGTERM');
    await new Promise(resolve => {
      if (server.exitCode != null) return resolve();
      const timer = setTimeout(() => { server.kill('SIGKILL'); resolve(); }, 3000);
      server.once('exit', () => { clearTimeout(timer); resolve(); });
    });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
