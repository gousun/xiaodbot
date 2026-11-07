(() => {
  const chat = document.getElementById('chat-panel'), history = document.getElementById('history');
  if (!chat || !history) return;
  const face = document.createElement('section'); face.className = 'recognition-live'; face.setAttribute('aria-live', 'polite');
  chat.insertBefore(face, history);
  const observations = document.createElement('details'); observations.className = 'observation-timeline';
  const heading = document.createElement('summary'); heading.textContent = '空闲观察 · 等待记录';
  const list = document.createElement('div'); observations.append(heading, list); chat.insertBefore(observations, history);
  const peopleCard = document.getElementById('device-enroll-title')?.closest('section');
  const faceDetail = document.createElement('section'); faceDetail.className = 'recognition-live recognition-detail';
  if (peopleCard) peopleCard.insertBefore(faceDetail, peopleCard.children[1] || null);
  const eyes = document.createElement('section'); eyes.className='recognition-live'; eyes.id='eyes-live'; eyes.setAttribute('aria-live','polite'); chat.insertBefore(eyes, history);
  const actionSession = document.createElement('section'); actionSession.className='recognition-live'; actionSession.setAttribute('aria-live','polite'); chat.insertBefore(actionSession, history);
  function paintActionSession(state) {
    const labels={idle:'未接管',preparing_camera:'等待收音让出相机',starting:'开始接管',thinking:'观察与规划中',acting:'动作执行中',observing:'持续观察中',completed:'目标已完成',blocked:'需要帮助',failed:'中断',cancelled:'已取消',unavailable:'不可用'};
    actionSession.replaceChildren();
    const title=document.createElement('strong'); title.textContent=(state.mode==='observation'?'云端连续观察':'云端连续行动')+' · '+(labels[state.state]||state.state||'未接管'); actionSession.appendChild(title);
    if(state.task_id){const line=document.createElement('div');line.textContent=`第 ${state.step||0} 步 · 已完成 ${state.actions_completed||0} 个动作 · 已送图 ${state.frames_sent||0} 张 · 每0.5秒复用相机画面`;actionSession.appendChild(line);}
    if(state.reason){const line=document.createElement('div');line.textContent=state.reason;actionSession.appendChild(line);}
    if(state.active){const line=document.createElement('div');line.textContent='连续行动期间暂缓收音以使用相机，结束后自动恢复。可用下方按钮或机器人按键停止。';actionSession.appendChild(line);}
    if(state.active){const stop=document.createElement('button');stop.type='button';stop.textContent=state.mode==='observation'?'停止连续观察':'停止连续行动';stop.onclick=async()=>{await fetch('/api/continuous-action/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});poll();};actionSession.appendChild(stop);}
  }
  const bubbles = new Map(); let busy = false, signature = '', requestSignature = '';
  const statuses = { queued:'等待播放', playing:'正在播放', played:'已完整播放', failed:'播放失败', dropped:'已取消／让路' };
  const stages = { idle:'未唤醒', unconfirmed:'尚未确认人物', confirming:'匹配确认中', confirmed:'已确认在场', revoked:'在场确认已失效', unavailable:'识别状态暂不可用' };
  function paintFace(payload) {
    const state = payload.recognition || {}, presence = payload.presence || {}, counts = state.counts || {};
    const people = Array.isArray(presence.people) ? presence.people : [];
    const stage = state.session_active === false ? 'idle' : state.stage;
    const lines = [ '人脸识别 · ' + (stages[stage] || stage || '等待状态'),
      `检测 ${counts.last_faces || 0} · 已知 ${counts.last_known || 0} · 未知 ${counts.last_unknown || 0} · 稳定帧 ${counts.stable_frames || 0}` ];
    if (people.length && (stage === 'confirmed' || state.recent_context?.people_count > 0)) lines.push('最近5秒识别：' + people.map(p => [p.name || '未命名', p.relationship || ''].filter(Boolean).join('（') + (p.relationship ? '）' : '')).join('、'));
    const reasons = { confirmed:'有效画面匹配已确认', no_face:'没有检测到人脸', unknown_appeared:'出现未识别的人脸',
      stale_timeout:'画面超时，已撤销在场确认', streak_started:'正在确认匹配结果', set_changed:'画面中的人物发生变化',
      no_session:'当前会话未唤醒', session_started:'等待本轮识别帧', session_changed:'会话已切换' };
    if (state.reason) lines.push('状态原因：' + (reasons[state.reason] || state.reason));
    lines.push('人脸确认在场不等于确认说话者。');
    for (const box of [face, faceDetail]) {
      box.replaceChildren();
      lines.forEach((text, i) => { const line = document.createElement(i === 0 ? 'strong' : 'div'); line.textContent = text; box.appendChild(line); });
    }
  }
  function paintObservations(rows) {
    heading.textContent = `空闲观察 · 最近 ${rows.length} 次（点击展开）`;
    list.replaceChildren();
    if (!rows.length) { list.textContent = '唤醒后，在空闲时段收到观察照片才会新增记录。'; return; }
    for (const row of rows.slice(0, 15)) {
      const item = document.createElement('article'); item.className = 'observation-item';
      const result = row.result || {};
      const title = document.createElement('strong');
      const timeLabel = Number.isFinite(row.at) && row.at > 0 ? new Date(row.at * 1000).toLocaleTimeString() : '时间未记录';
      title.textContent = `${timeLabel} · 附图 ${row.image_count || 0} 张 · ` +
        ({silent:'模型选择安静',reply:'模型生成主动发言',unavailable:'本次无有效结果'}[result.status] || (row.state === 'submitted' ? '请求已发送／旧版未保存结果' : row.state));
      const body = document.createElement('div'); body.textContent = result.text || (result.status === 'silent' ? '保持安静' : '');
      const inspect = document.createElement('button'); inspect.type = 'button'; inspect.textContent = '查看上下文与提示词';
      inspect.addEventListener('click', () => window.showLLMRequest?.(row.request_id));
      item.append(title, body, inspect); list.appendChild(item);
    }
  }
  function paintSpeech(rows) {
    const current = new Set();
    for (const row of rows.slice().reverse()) {
      current.add(row.activity_id); let bubble = bubbles.get(row.activity_id);
      if (!bubble) {
        bubble = document.createElement('div'); bubble.className = 'bubble bot proactive-bubble';
        const body = document.createElement('span'); body.className = 'reply-text';
        const meta = document.createElement('span'); meta.className = 'meta'; bubble.append(body, meta);
        bubbles.set(row.activity_id, bubble); history.appendChild(bubble);
      }
      bubble.querySelector('.reply-text').textContent = row.text || '';
      bubble.querySelector('.meta').textContent = `小D 主动发言 · ${statuses[row.status] || row.status}`;
    }
    for (const [id, bubble] of bubbles) if (!current.has(id)) { bubble.remove(); bubbles.delete(id); }
  }
  const eyeNames = {neutral:'平静',happy:'开心',amused:'逗趣',curious:'好奇',surprised:'惊讶',comfort:'关切安慰',sad:'难过',sleepy:'困倦',thinking:'思考',attentive:'专注'};
  function paintEyes(turns, device) {
    const row = turns.find(t => (t.metrics?.eye_selection || t.result?.metrics?.eye_selection || t.metrics?.eye_expression || t.result?.metrics?.eye_expression));
    const metrics = {...(row?.result?.metrics || {}), ...(row?.metrics || {})};
    const choice = metrics.eye_selection || {}, selected = choice.name || metrics.eye_expression;
    const reported = device?.device?.eyes;
    eyes.replaceChildren();
    const title=document.createElement('strong'); title.textContent='眼睛表情 · '+(selected ? (eyeNames[selected] || selected)+'（'+selected+'）' : '等待选择'); eyes.appendChild(title);
    const lines = ['模型选择：'+(choice.status || '尚无记录')+' · '+(choice.reason || '—')];
    if (reported) lines.push('设备表情：'+(eyeNames[reported.name] || reported.name)+' · '+({queued:'等待下发',accepted:'设备已接受',done:'设备已确认',error:'设备拒绝'}[reported.status] || reported.status)+(reported.turn_id===row?.turn_id?'（对应本轮）':'（其他轮次）'));
    else lines.push('设备表情：暂无当前连接确认，不能视为已经显示');
    if (reported?.error) lines.push('设备错误：'+reported.error);
    if (row?.created_at) lines.push('选择轮次时间：'+row.created_at);
    lines.push('设备接受命令不等于屏幕像素已验收。');
    for (const text of lines) {const line=document.createElement('div');line.textContent=text;eyes.appendChild(line);}
  }
  async function poll() {
    if (busy || document.hidden) return; busy = true;
    try {
      const responses = await Promise.all(['/api/llm/requests?limit=100&summary=1', '/api/console/activity?limit=100', '/api/face/presence', '/api/turns?limit=20', '/api/device/status', '/api/continuous-action/status'].map(async url => {
        const response = await fetch(url); if (!response.ok) throw new Error('unavailable'); return response.json();
      }));
      const [requests, activity, presence, turns, device, continuous] = responses;
      paintActionSession(continuous);
      paintEyes(turns.turns || [], device);
      const idle = (requests.requests || []).filter(row => row.route === 'idle_observation');
      const next = JSON.stringify([idle.map(row => [row.request_id, row.result]), activity.activities || [], presence]);
      if (next !== signature) {
        signature = next; paintObservations(idle); paintSpeech(activity.activities || []); paintFace(presence);
        const nextRequests = JSON.stringify(idle.map(row => [row.request_id, row.result]));
        if (nextRequests !== requestSignature) { requestSignature = nextRequests; window.dispatchEvent(new Event('robot:console-activity')); }
      }
    } catch (_) { face.textContent = '人脸与观察状态暂不可用，正在重试。'; }
    finally { busy = false; }
  }
  poll(); setInterval(poll, 2000);
})();
