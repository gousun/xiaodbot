(() => {
  const tabs = document.querySelector('.tab-list');
  const inspector = document.getElementById('side-panel');
  if (!tabs || !inspector) return;
  const button = document.createElement('button');
  button.type = 'button'; button.role = 'tab'; button.dataset.tab = 'prompts';
  button.setAttribute('aria-selected', 'false'); button.textContent = '上下文与提示词';
  tabs.insertBefore(button, tabs.children[1] || null);
  const panel = document.createElement('section');
  panel.className = 'tab-content'; panel.dataset.panel = 'prompts'; panel.id = 'prompts-panel';
  const toolbar = document.createElement('div'); toolbar.className = 'llm-request-toolbar';
  const select = document.createElement('select'); select.setAttribute('aria-label', '请求范围');
  for (const [value, label] of [['turn', '选中会话'], ['all', '全部最近请求（含空闲观察）']]) {
    const option = document.createElement('option'); option.value = value; option.textContent = label; select.appendChild(option);
  }
  const refresh = document.createElement('button'); refresh.type = 'button'; refresh.textContent = '刷新';
  const note = document.createElement('p'); note.className = 'subtle';
  note.textContent = '显示本机保留的最近 100 次 LLM 请求。图片仅显示附带状态，不保留图像内容。';
  const list = document.createElement('div'); list.id = 'llm-request-list';
  toolbar.append(select, refresh); panel.append(toolbar, note, list); inspector.appendChild(panel);
  let turnId = null, key = null, generation = 0, focusRequestId = null;
  function textBlock(parent, title, value, open = false) {
    const details = document.createElement('details'); details.open = open;
    const summary = document.createElement('summary'); summary.textContent = title;
    const pre = document.createElement('pre'); pre.className = 'llm-request-text'; pre.textContent = value;
    details.append(summary, pre); parent.appendChild(details);
  }
  async function load() {
    const token = ++generation;
    if (select.value === 'turn' && !turnId) { list.textContent = '选择一轮会话，或切换到全部最近请求。'; return; }
    const query = select.value === 'turn' ? '&turn_id=' + encodeURIComponent(turnId) : '';
    try {
      const response = await fetch('/api/llm/requests?limit=100' + query);
      if (!response.ok) throw new Error('request_failed');
      const data = await response.json();
      if (token !== generation) return;
      list.replaceChildren();
      const rows = (Array.isArray(data.requests) ? data.requests : []).filter(row => !focusRequestId || row.request_id === focusRequestId);
      if (!rows.length) { list.textContent = '本轮暂无请求快照；更新前的历史请求不会补造。'; return; }
      for (const row of rows) {
        const card = document.createElement('article'); card.className = 'llm-request-card';
        const title = document.createElement('h3');
        const request = row.request || {};
        title.textContent = `${row.route === 'idle_observation' ? '空闲观察' : row.route === 'conversation_agent' ? '对话 Agent' : row.route === 'public_search' ? '联网对话' : '普通对话'} · ${request.model || '模型未知'} · 附图 ${row.image_count || 0} 张`;
        const id = document.createElement('p'); id.className = 'subtle mono'; id.textContent = row.request_id || '';
        card.append(title, id);
        if (row.result) {
          const outcome = row.result;
          textBlock(card, '模型结果 · ' + ({ silent:'选择保持安静', reply:'已生成回复', tool_calls:'模型提出工具调用', unavailable:'未获得有效结果' }[outcome.status] || outcome.status),
            outcome.text || (outcome.status === 'tool_calls' ? (outcome.tool_names || []).join(' → ') : outcome.status === 'silent' ? '模型选择不说话。' : '本次没有可用回复。'), true);
        }
        const parameters = { ...request }; delete parameters.messages;
        textBlock(card, '模型参数与输出格式', JSON.stringify(parameters, null, 2));
        for (const [index, message] of (request.messages || []).entries()) {
          const content = Array.isArray(message.content) ? message.content.map(part =>
            part.type === 'text' ? part.text : '[已附带当前照片；图像内容未留存]').join('\n') : String(message.content || '');
          textBlock(card, `${index + 1}. ${message.role || 'message'} · ${content.length} 字符`, content, message.role === 'system');
        }
        list.appendChild(card);
      }
    } catch (_) { if (token === generation) list.textContent = '请求快照暂不可用，请刷新重试。'; }
  }
  button.addEventListener('click', () => {
    document.querySelectorAll('[data-tab]').forEach(tab => tab.setAttribute('aria-selected', tab === button ? 'true' : 'false'));
    document.querySelectorAll('.tab-content').forEach(item => item.classList.toggle('active', item === panel));
    load();
  });
  select.addEventListener('change', () => { focusRequestId = null; load(); }); refresh.addEventListener('click', load);
  window.showLLMRequest = requestId => { focusRequestId = requestId; select.value = 'all'; button.click(); };
  window.addEventListener('robot:console-activity', () => { if (panel.classList.contains('active')) load(); });
  window.renderLLMRequests = turn => {
    if (turnId !== (turn && turn.id)) focusRequestId = null;
    turnId = turn && turn.id;
    const next = `${turnId || ''}:${turn && turn.result && turn.result.metrics && turn.result.metrics.llm_request_id || ''}`;
    if (next !== key) { key = next; if (panel.classList.contains('active')) load(); }
  };
})();
