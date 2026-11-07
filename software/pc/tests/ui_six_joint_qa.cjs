const { chromium } = require('/home/gousun/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const { spawn } = require('child_process');
const fs = require('fs');
const artifactDir = '/home/gousun/.codex/artifacts/spheribot-20261008-followup/ui';
fs.mkdirSync(artifactDir, { recursive: true });

(async () => {
  const server = spawn('python', ['robot/pc/tests/ui_six_joint_server.py'], { cwd: process.cwd(), stdio: ['ignore', 'pipe', 'pipe'] });
  let serverOutput = '';
  server.stdout.on('data', chunk => { serverOutput += chunk.toString(); });
  server.stderr.on('data', chunk => { serverOutput += chunk.toString(); });
  const waitForServer = async () => {
    for (let i = 0; i < 60; i++) {
      if (server.exitCode != null) throw new Error(`fake server exited: ${serverOutput}`);
      try { const response = await fetch('http://127.0.0.1:7867/api/state'); if (response.ok) return; } catch (_) {}
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error(`fake server did not start: ${serverOutput}`);
  };
  let browser;
  try {
    await waitForServer();
    browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', headless: true, args: ['--no-sandbox'] });
    const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      window.__spoken = [];
      Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: { speak(u) { __spoken.push(u.text); setTimeout(() => u.onend && u.onend(), 5); }, cancel() {} } });
    });
    await page.goto('http://127.0.0.1:7867');
    await page.waitForTimeout(250);
    await page.locator('#skeleton-toggle').check();

    const submit = async text => {
      await page.locator('#text-input').fill(text);
      await page.locator('#send-btn').click();
      const bubble = page.locator('.bubble.bot[data-turn-id]').last();
      await bubble.waitFor();
      return bubble;
    };
    const waitFor = async (fn, label, timeout = 4000) => {
      const end = Date.now() + timeout;
      while (Date.now() < end) {
        if (await fn()) return true;
        await page.waitForTimeout(25);
      }
      throw new Error(`timeout waiting for ${label}`);
    };
    const transform = async () => page.locator('#head-yaw-projection').getAttribute('transform');
    const leftTurn = await submit('左转头');
    await waitFor(async () => (await page.locator('#dbg-head-yaw').textContent()).includes('130°'), 'left yaw diagnostic');
    const leftTransform = await transform();
    const pitchBeforeYaw = await page.locator('#head').getAttribute('transform');
    await waitFor(async () => (await leftTurn.locator('.tag').textContent()).includes('本轮完成'), 'left action completion');

    const rightTurn = await submit('右转头');
    await waitFor(async () => (await page.locator('#dbg-head-yaw').textContent()).includes('60°'), 'right yaw diagnostic');
    const rightTransform = await transform();
    await waitFor(async () => (await rightTurn.locator('.tag').textContent()).includes('本轮完成'), 'right action completion');

    const shake = await submit('摇头');
    await waitFor(async () => {
      const value = Number((await transform()).match(/^translate\((-?[0-9.]+)/)?.[1]);
      return Number.isFinite(value) && value < -2.5;
    }, 'shake left phase');
    const shakeLeft = await transform();
    await waitFor(async () => {
      const value = Number((await transform()).match(/^translate\((-?[0-9.]+)/)?.[1]);
      return Number.isFinite(value) && value > 2.5;
    }, 'shake right phase');
    const shakeRight = await transform();
    await waitFor(async () => (await shake.locator('.tag').textContent()).includes('本轮完成'), 'shake completion');

    await page.evaluate(() => applyState({ joints: { left_arm_abduct: 90, left_arm_lift: 90, right_arm_abduct: 90, right_arm_lift: 90, head_lift: 90 }, tracks: { linear: 0, turn: 0 } }));
    const legacyYaw = await page.locator('#dbg-head-yaw').textContent();
    const legacyTransform = await transform();

    const cancelTurn = await submit('取消归中');
    await cancelTurn.locator('.turn-cancel').waitFor({ state: 'visible', timeout: 1000 });
    await waitFor(async () => {
      const angle = Number((await page.locator('#dbg-head-yaw').textContent()).match(/(\d+)°/)?.[1]);
      return Number.isFinite(angle) && angle > 90 && angle < 135;
    }, 'cancel action starts');
    const currentTurnBeforeCancel = await page.evaluate(() => currentActionTurn);
    await cancelTurn.locator('.turn-cancel').click();
    await waitFor(async () => (await cancelTurn.locator('.tag').textContent()).startsWith('已取消'), 'turn cancellation');
    const cancelYaw = await page.locator('#dbg-head-yaw').textContent();
    const cancelTransform = await transform();
    const currentTurnAfterCancel = await page.evaluate(() => currentActionTurn);
    const actionLabelAfterCancel = await page.locator('#current-action').textContent();

    const historyTurn = await submit('左转头');
    const historyId = await historyTurn.getAttribute('data-turn-id');
    await waitFor(async () => (await historyTurn.locator('.tag').textContent()).includes('本轮完成'), 'historical seed completion');
    await context.newPage();
    const observer = context.pages()[1];
    const observerErrors = [];
    observer.on('pageerror', error => observerErrors.push(error.message));
    await observer.goto('http://127.0.0.1:7867');
    await observer.locator('#skeleton-toggle').check();
    await waitFor(async () => (await observer.locator(`.bubble.bot[data-turn-id="${historyId}"]`).count()) === 1, 'second observer history');
    const observerSawCurrent = await observer.locator(`.bubble.bot[data-turn-id="${historyId}"]`).count();
    const second = await submit('左转头');
    const secondId = await second.getAttribute('data-turn-id');
    await waitFor(async () => (await observer.locator(`.bubble.bot[data-turn-id="${secondId}"]`).count()) === 1, 'second observer live event');
    await waitFor(async () => (await observer.locator('#dbg-head-yaw').textContent()).includes('130°'), 'observer yaw diagnostic');
    const observerLiveYaw = await observer.locator('#dbg-head-yaw').textContent();
    await waitFor(async () => (await second.locator('.tag').textContent()).includes('本轮完成'), 'second observer action complete');
    await observer.waitForTimeout(100);
    await page.evaluate(() => { __spoken.length = 0; });
    await page.reload();
    await page.waitForTimeout(500);
    const reloadCurrentAction = await page.locator('#current-action').textContent();
    const reloadSpeech = await page.evaluate(() => __spoken.slice());

    const layout = {};
    for (const width of [1440, 1024, 768]) {
      await page.setViewportSize({ width, height: 900 });
      await page.waitForTimeout(60);
      layout[width] = await page.evaluate(() => ({ viewport: innerWidth, document: document.documentElement.scrollWidth, input: document.querySelector('#text-input').getBoundingClientRect().width, stop: document.querySelector('#stop-btn').getBoundingClientRect().width }));
    }
    const result = {
      sixAxisDiagnostic: legacyYaw.includes('90°') && (await page.locator('#dbg-head-yaw').count()) === 1,
      observedTransforms: { leftTransform, rightTransform, shakeLeft, shakeRight, legacyTransform, cancelTransform, cancelYaw },
      cancelState: { currentTurnBeforeCancel, currentTurnAfterCancel, actionLabelAfterCancel },
      leftYawProjectsLeft: Number(leftTransform.match(/^translate\((-?[0-9.]+)/)?.[1]) < 0 && Math.abs(Number(leftTransform.match(/^translate\((-?[0-9.]+)/)?.[1]) + 3.11) <= 0.5,
      rightYawProjectsRight: Number(rightTransform.match(/^translate\((-?[0-9.]+)/)?.[1]) > 0,
      pitchTransformIndependent: pitchBeforeYaw === 'rotate(0.00 160 252)',
      shakeOscillatesBothSides: Number(shakeLeft.match(/^translate\((-?[0-9.]+)/)?.[1]) < -2.5 && Number(shakeRight.match(/^translate\((-?[0-9.]+)/)?.[1]) > 2.5,
      missingYawDefaultsNeutral: legacyYaw.includes('90°') && legacyTransform.includes('scale(1.000 1)'),
      cancelResetsYawNeutral: cancelYaw.includes('90°') && cancelTransform.includes('scale(1.000 1)'),
      historicalTurnsDoNotReplay: reloadCurrentAction.includes('待机') && reloadSpeech.length === 0,
      secondObserverSeesHistoryAndLiveTurn: observerSawCurrent === 1 && observerLiveYaw.includes('130°'),
      responsiveNoOverflow: Object.values(layout).every(v => v.document <= v.viewport && v.input > 0 && v.stop > 0),
      layout, errors, observerErrors,
    };
    result.passed = Object.entries(result).filter(([k, v]) => typeof v === 'boolean' && k !== 'passed').every(([, v]) => v) && errors.length === 0 && observerErrors.length === 0;
    console.log(JSON.stringify(result, null, 2));
    fs.writeFileSync(`${artifactDir}/ui-six-joint-qa-result.json`, JSON.stringify(result, null, 2));
    if (!result.passed) process.exitCode = 1;
    await context.close();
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
