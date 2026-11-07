"use strict";
const errorLine = document.getElementById("error-line");
let errorTimer = null;

function showError(message) {
  errorLine.textContent = "出错了：" + message;
  errorLine.hidden = false;
  clearTimeout(errorTimer);
  errorTimer = setTimeout(() => { errorLine.hidden = true; }, 8000);
}

async function api(method, path, body, opts) {
  const silent = !!(opts && opts.silent);  // 后台轮询用：失败不弹错误框
  let resp;
  try {
    resp = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    if (!silent) showError("网络错误：" + err.message);
    throw err;
  }
  let payload = null;
  try { payload = await resp.json(); } catch (err) { payload = null; }
  if (resp.status !== 200 || !payload || payload.ok !== true) {
    const message = payload && payload.error ? payload.error : "HTTP " + resp.status;
    if (!silent) showError(message);
    throw new Error(message);
  }
  return payload;
}

let manualModeActive=false, otaModeActive=false, manualModeEpoch=0, deviceConsoleOnly=false, consoleModeKnown=false;
function applyAiConsoleGate(){const locked=!consoleModeKnown||deviceConsoleOnly||manualModeActive||otaModeActive;document.getElementById('text-input').disabled=locked;document.getElementById('send-btn').disabled=locked;}
const historyBox=document.getElementById('history');
const turnMap = new Map();
const liveTurnIds = new Set();
const manualBlockedTurnIds = new Set();
let eventCursor = 0;
let eventStreamId = null;
const retiredEventStreams = new Set();
let eventConnectionGeneration = 0;
let eventEpochRefreshTimer = null;
let turnsLoading = false;
let pendingTurnEvents = [];
let pendingTurnLookupAttempts = new Map();
let restoredTurnEvents = new Map();
let turnRetry = null;
let eventSource = null;
let eventRetry = null;
let activeCount = 0;
let selectedTurnId = null;
let latestTurnId = null;
function markLiveTurn(id) {
  if (!id) return;
  liveTurnIds.add(id);
  const turn = turnMap.get(id);
  if (turn && turn.restored) {
    turn.restored = false; turn.replyFinished = false; turn.result = null;
    turn.accumulated = ""; turn.sentenceBuffer = ""; turn.body.textContent = "";
    turn.status = "queued"; setTag(turn.tag, "排队中", "queued");
    turn.answer.classList.remove("partial"); ensureTurnCancel(turn);
    const buffered = restoredTurnEvents.get(id) || [];
    restoredTurnEvents.delete(id); pendingTurnEvents.push(...buffered);
  }
  while (liveTurnIds.size > 500) liveTurnIds.delete(liveTurnIds.values().next().value);
}
function bufferRestoredEvent(event) {
  const events = restoredTurnEvents.get(event.turn_id) || [];
  if (events.length < 100) events.push(event);
  restoredTurnEvents.delete(event.turn_id); restoredTurnEvents.set(event.turn_id, events);
  while (restoredTurnEvents.size > 50) restoredTurnEvents.delete(restoredTurnEvents.keys().next().value);
}
function replayPendingTurnEvents(id) {
  if (!turnMap.has(id)) return;
  const ready = [], waiting = [];
  pendingTurnEvents.forEach((event) => (event.turn_id === id ? ready : waiting).push(event));
  pendingTurnEvents = waiting;
  pendingTurnLookupAttempts.delete(id);
  clearTimeout(turnRetry);
  ready.sort((a,b)=>(Number(a.id)||0)-(Number(b.id)||0)).forEach((event) => onRuntimeEvent(event, {internalReplay:true}));
}
function setTurnStatus(text) { document.getElementById("turn-status").textContent = text; }
function setTag(node, text, state) { node.textContent = text; node.className = "tag " + (state || ""); }
function updateQueueLabel() {
  activeCount = Array.from(turnMap.values()).filter((t) => t.status === "queued" || t.status === "running" || t.status === "waiting_action").length;
  document.getElementById("queue-label").textContent = "队列 " + activeCount;

}
function makeRow(label, value) {
  const row = document.createElement("div");
  row.className = "metric-row";
  const a = document.createElement("span"); a.textContent = label;
  const b = document.createElement("span"); b.textContent = value;
  row.append(a, b); return row;
}
function renderMetrics(metrics) {
  const box = document.getElementById("metrics-view");
  box.replaceChildren();
  const names = [["眼睛表情","eye_expression"],["排队","queue_ms"],["检索","retrieval_ms"],["首 token","first_token_ms"],["回复","reply_ms"],["总耗时","total_ms"],["Agent","agent_ms"],["动作生成","local_action_ms"],["云端回复","cloud_ms"],["云端首内容","first_content_ms"],["等待新图","vision_wait_ms"],["语音就绪","speech_ready_ms"],["人格版本","persona_revision"],["输入 token","input_tokens"],["输出 token","output_tokens"],["总 token","total_tokens"]];
  if (!metrics || typeof metrics !== "object") { box.className = "empty-state"; box.textContent = "性能信息尚未返回"; return; }
  box.className = "";
  names.forEach(([label,key]) => box.appendChild(makeRow(label, metrics[key] == null ? "—" : String(metrics[key]) + (key.endsWith("_ms") ? " ms" : ""))));
    if (metrics.local_action_attempts != null) box.appendChild(makeRow("动作推理轮次", String(metrics.local_action_attempts)));
    if (metrics.local_action_repair_reason) box.appendChild(makeRow("模型纠正原因", String(metrics.local_action_repair_reason)));
    if (metrics.decision_wait_ms != null) box.appendChild(makeRow("决策等待", `${metrics.decision_wait_ms} ms`));
  if (metrics.emotion_mode === "parallel") box.appendChild(makeRow("情绪表情", "并行判断，不阻塞语音"));
  if (metrics.agent_tools && typeof metrics.agent_tools === "object") {
    const agent = metrics.agent_tools;
    box.appendChild(makeRow("对话工具循环", `${agent.steps || 0} 步 · ${agent.calls || 0} 次调用${agent.partial ? " · 部分完成" : ""}`));
    const chain = (agent.events || []).map(e => `${e.name}（${e.status === "error" ? "失败" : "成功"}）`).join(" → ");
    if (chain) box.appendChild(makeRow("本轮工具结果", chain));
  }
  if (metrics.eye_selection && typeof metrics.eye_selection === "object") {
    const eye = metrics.eye_selection;
    box.appendChild(makeRow("表情选择结果", [eye.status, eye.name, eye.reason,
      eye.latency_ms == null ? "" : `${eye.latency_ms} ms`].filter(Boolean).join(" · ")));
  }
  if (metrics.camera_policy === "every_turn") box.appendChild(makeRow("相机策略", "每轮附图，由程序采集"));
  if (metrics.reply_context && typeof metrics.reply_context === "object") {
    box.appendChild(makeRow("本轮历史上下文", `${metrics.reply_context.history_messages || 0} 条消息`));
    box.appendChild(makeRow("本轮记忆上下文", `${metrics.reply_context.memory_chars || 0} 字符`));
    const people = Array.isArray(metrics.reply_context.people) ? metrics.reply_context.people : [];
    box.appendChild(makeRow("本轮带入人物", people.length ? people.map(p =>
      [p.name || "未命名", p.relationship ? `与主人关系：${p.relationship}` : "", "人脸确认在场；未确认说话者"].filter(Boolean).join(" · ")
    ).join("；") : "无已确认人物带入"));
  }
  if (metrics.conversation_end && metrics.conversation_end.requested === true) box.appendChild(makeRow("会话退出", "对话 LLM 已请求，播完后退出"));
  if (metrics.decision_wait_policy === "program_clock_bypass") box.appendChild(makeRow("回复路径", "程序时钟直答"));
  const replyInput = metrics.reply_input;
  if (replyInput && typeof replyInput === "object") {
    box.appendChild(makeRow("回复模型图像", replyInput.image_included === true ? "已携带本轮有效图像" : "未携带"));
    box.appendChild(makeRow("回复路由", ({conversation_agent:"对话 Agent",multimodal_reply:"图文回复",text_reply:"文字回复",public_search:"联网回复",program_clock:"程序时钟",search_disabled:"联网已关闭"})[replyInput.route] || "—"));
  }
  const keyword = metrics.keyword_index;
  if (keyword && typeof keyword === "object") {
    box.appendChild(makeRow("人物索引", String(keyword.state || "—") + (keyword.entity_hit ? " · 命中" : "")));
    for (const [label, key, suffix] of [
      ["人物查询", "query_ms", " ms"], ["已解析人物", "resolved_count", ""],
      ["歧义人物", "ambiguous_count", ""], ["歧义候选", "candidate_count", ""], ["使用来源", "included_sources", ""],
      ["省略来源", "omitted_sources", ""], ["上下文长度", "context_chars", ""],
      ["源水位", "source_watermark", ""], ["索引水位", "index_watermark", ""],
      ["省略原因", "omission_reason", ""], ["降级原因", "degraded_reason", ""]
    ]) {
      if (keyword[key] != null && keyword[key] !== "") box.appendChild(makeRow(label, String(keyword[key]) + suffix));
    }
    const omittedProfiles = Number(keyword.omitted_profiles);
    if (Number.isFinite(omittedProfiles) && omittedProfiles > 0) {
      box.appendChild(makeRow("省略人物简介", String(omittedProfiles) + " · 上下文预算"));
    }
  }
}

function renderDetails(turn) {
  if (turn.id !== selectedTurnId) return;
  document.getElementById("selected-turn-label").textContent = turn.text.slice(0, 80);
  document.getElementById("selected-turn-id").textContent = turn.id;

  renderActionDiagnostics(turn);
  renderMetrics(turn.result && (turn.result.metrics || turn.result.timings));
  if (typeof window.renderLLMRequests === 'function') window.renderLLMRequests(turn);
  const metrics=turn.result?.metrics || turn.metrics || {};
  renderWebSearchSources(document.getElementById('metrics-view'),turn,metrics);
}

function renderWebSearchSources(container, turn, metrics) {
  const existing = container.querySelector(".web-search-sources");
  if (existing) existing.remove();
  const webSearch = (metrics && metrics.web_search) ||
    (turn.result && turn.result.metrics && turn.result.metrics.web_search) ||
    (turn.metrics && turn.metrics.web_search);
  if (!webSearch || !Array.isArray(webSearch.sources)) return;
  const seen = new Set();
  const sources = [];
  webSearch.sources.forEach((source) => {
    if (!source || typeof source !== "object" || typeof source.url !== "string") return;
    let url;
    try { url = new URL(source.url); } catch (_) { return; }
    if ((url.protocol !== "https:" && url.protocol !== "http:") || url.username || url.password || seen.has(url.href)) return;
    seen.add(url.href);
    sources.push({source, url});
  });
  if (!sources.length) return;
  const section = document.createElement("section");
  section.className = "web-search-sources";
  const heading = document.createElement("h3"); heading.textContent = "网页来源"; section.appendChild(heading);
  sources.forEach(({source, url}) => {
    const row = document.createElement("div"); row.className = "entity-memory-source";
    const link = document.createElement("a");
    link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
    link.textContent = String(source.title || url.href);
    row.appendChild(link);
    if (source.date != null && String(source.date)) {
      const date = document.createElement("span"); date.textContent = " · " + String(source.date); row.appendChild(date);
    }
    section.appendChild(row);
  });
  container.appendChild(section);
}
function actionReasonText(reason) {
  const value = String(reason || "").trim();
  const labels = {
    unsupported_action: "动作类型不受支持",
    action_not_allowed: "当前未允许此动作",
    unsafe_action: "动作未通过安全检查",
    agent_error: "后台动作处理失败",
    background_queue_full: "后台任务队列已满",
    ambiguous: "动作意图不明确，需要澄清",
  };
  return labels[value] || value || "本轮没有安排动作";
}
const ACTION_DETAIL_EVENTS = ["action.candidate", "action.validation", "action.dispatch", "action.device"];
const JOINT_LABELS = {left_arm_lift:"左臂抬举", left_arm_abduct:"左臂外展", right_arm_lift:"右臂抬举", right_arm_abduct:"右臂外展", head_lift:"头部俯仰", head_yaw:"左右转头"};
function actionDetailLabel(kind, data = {}) {
  if (kind === "action.candidate") return data.action ? "辅助模型生成候选" : "辅助模型未返回可执行候选";
  if (kind === "action.validation") return ({ready:"校验通过", no_candidate:"空动作", rejected_schema:"格式校验未通过", rejected_authorization:"授权校验未通过", timeout:"规划超时", failed:"规划失败", cancelled:"本轮已取消", connection_changed:"设备连接已变化"})[data.status] || String(data.status || "校验中");
  if (kind === "action.dispatch") return ({queued:"已进入发送队列", sent:"已发送，等待设备回执", send_error:"发送失败"})[data.stage] || "等待发送";
  return ({accepted:"设备已接受", running:"设备正在执行", done:"设备报告动作完成", cancelled:"设备已取消动作", error:"设备拒绝或执行出错"})[data.status] || "等待设备回执";
}
function applyActionDetailEvent(turn, event) {
  if (Number.isSafeInteger(event.id) && event.id > 0 && event.id <= (turn.actionDetails?.last_event_id || 0)) return;
  const data = event.data || {}, kind = event.type;
  const slots = {"action.candidate":"candidate", "action.validation":"validation", "action.dispatch":"dispatch", "action.device":"device"};
  const details = { ...(turn.actionDetails || {}) };
  const slot = slots[kind], prior = details[slot] || {};
  const ranks = {queued:0, sent:1, send_error:2};
  if (!(slot === "dispatch" && data.seq === prior.seq && (ranks[data.stage] ?? -1) < (ranks[prior.stage] ?? -1))) details[slot] = {...prior, ...data};
  details.timeline = [...(details.timeline || []), {time:event.time, kind, ...Object.fromEntries(Object.entries(data).filter(([key]) => !["action", "compact"].includes(key)))}].slice(-24);
  if (Number.isSafeInteger(event.id) && event.id > 0) details.last_event_id = event.id;
  turn.actionDetails = details;
  renderDetails(turn);
}
function renderLocalActionDetails(box, turn) {
  const details = turn.actionDetails;
  if (!details) return;
  const section = document.createElement("section"); section.className = "local-action-details";
  const heading = document.createElement("h4"); heading.textContent = "动作生成与设备执行"; section.appendChild(heading);
  const addLine = (label, value) => { const line = document.createElement("p"); line.className = "action-detail-line"; line.textContent = `${label}：${value}`; section.appendChild(line); };
  const addJson = (label, value, open = false) => {
    if (value == null) return;
    const disclosure = document.createElement("details"); disclosure.className = "action-plan-details"; disclosure.open = open;
    const summary = document.createElement("summary"); summary.textContent = label;
    const pre = document.createElement("pre"); pre.textContent = JSON.stringify(value, null, 2);
    disclosure.append(summary, pre); section.appendChild(disclosure);
  };
  const candidate = details.candidate || {}, validation = details.validation || {}, dispatch = details.dispatch || {}, device = details.device || {};
  if (candidate.model) addLine("辅助模型", candidate.model + (candidate.elapsed_ms == null ? "" : ` · ${candidate.elapsed_ms} ms`));
  if (validation.status) addLine("校验结果", actionDetailLabel("action.validation", validation) + (validation.reason && validation.reason !== "none" ? ` · ${actionReasonText(validation.reason)}` : ""));
  const effective = validation.action || candidate.action;
  if (effective) {
    const channels = [...new Set((effective.keyframes || []).flatMap((frame) => Object.keys(frame.joints || {})))];
    addLine("控制关节", channels.length ? channels.map((name) => JOINT_LABELS[name] || name).join("、") : "无（不改变关节位置）");
    addLine("动作时长 / 帧数", `${effective.duration_ms} ms / ${(effective.keyframes || []).length} 帧`);
    addLine("未列出的关节", "保持当前位置");
  }
  addJson("模型原始动作（稀疏轨迹）", candidate.compact || candidate.action, true);
  addJson("校验后动作（逻辑角）", validation.action);
  if (dispatch.stage) addLine("发送状态", dispatch.stage === "sent" && device.status ? "已发送" : actionDetailLabel("action.dispatch", dispatch));
  addJson(dispatch.stage === "sent" ? "实际发送内容（硬件角）" : "待发送内容（硬件角）", dispatch.action);
  if (device.status) addLine("设备回执", actionDetailLabel("action.device", device) + (device.error && device.error !== "none" ? ` · ${device.error}` : ""));
  if (device.seq != null || dispatch.seq != null) addLine("指令序号 / 连接代次", `${device.seq ?? dispatch.seq} / ${device.connection_generation ?? dispatch.connection_generation ?? "—"}`);
  const timeline = document.createElement("ol"); timeline.className = "action-detail-timeline";
  for (const event of details.timeline || []) {
    const item = document.createElement("li");
    const time = typeof event.time === "number" ? new Date(event.time * 1000).toLocaleTimeString("zh-CN", {hour12:false}) : "—";
    item.textContent = `${time} · ${actionDetailLabel(event.kind, event)}${event.seq == null ? "" : ` · seq ${event.seq}`}`;
    timeline.appendChild(item);
  }
  section.appendChild(timeline); box.appendChild(section);
}
function renderActionDiagnostics(turn) {
  const box = document.getElementById("action-diagnostics");
  box.replaceChildren();
  const title = document.createElement("strong");
  title.textContent = "动作诊断";
  box.appendChild(title);
  const status = document.createElement("div");
  status.className = "action-diagnostic-line";
  const outcome = turn.actionOutcome;
  const labels = {planning:"正在规划动作", ready:"动作校验通过，设备状态见下方回执", ambiguous:"动作意图不明确", refused:"动作被拒绝", failed:"动作处理失败", cancelled:"动作已取消", completed:"后台处理结束（不表示设备已执行）", partial:"后台处理不完整", none:"未安排动作"};
  const actualDevice = turn.actionDetails?.device;
  status.textContent = "动作状态：" + (actualDevice?.status ? actionDetailLabel("action.device", actualDevice) : labels[outcome] || "未安排动作");
  box.appendChild(status);
  if (turn.actionIntent) {
    const intent = document.createElement("div"); intent.className = "action-diagnostic-line";
    intent.textContent = "识别意图：" + String(turn.actionIntent); box.appendChild(intent);
  }
  if (turn.actionPlan != null && !turn.actionDetails) {
    const plan = document.createElement("div"); plan.className = "action-diagnostic-line";
    let summary = "";
    try { summary = typeof turn.actionPlan === "string" ? turn.actionPlan : JSON.stringify(turn.actionPlan); } catch (_) { summary = "（计划详情无法显示）"; }
    plan.textContent = "计划/候选：" + summary; box.appendChild(plan);
  }
  if (turn.actionReason) {
    const reason = document.createElement("div");
    reason.className = "action-diagnostic-line";
    reason.textContent = "原因：" + actionReasonText(turn.actionReason);
    box.appendChild(reason);
  }
  if (turn.agentStatus != null) {
    const agentStatus = document.createElement("div");
    agentStatus.className = "action-diagnostic-line";
    agentStatus.textContent = "Agent 状态：" + String(turn.agentStatus);
    box.appendChild(agentStatus);
  }
  if (turn.agentError) {
    const agentError = document.createElement("div");
    agentError.className = "action-diagnostic-line";
    agentError.textContent = "Agent 原因：" + actionReasonText(turn.agentError);
    box.appendChild(agentError);
  }
  if (turn.actionDiagnostics && turn.actionDiagnostics.length) {
    const history = document.createElement("div");
    history.className = "action-diagnostic-line action-diagnostic-history";
    history.textContent = "历史诊断：" + turn.actionDiagnostics.join("；");
    box.appendChild(history);
  }
  renderLocalActionDetails(box, turn);
  box.className = "action-diagnostics" + (["refused", "failed", "partial", "ambiguous"].includes(outcome) ? " attention" : "");
}
function applyActionPlan(turn, plan = {}) {
  if (!plan || typeof plan !== "object" || turn.cancelled || turn.terminalError) return;
  let status = String(plan.status || plan.state || "").toLowerCase();
  if (status === "no_action") status = "none";
  if (status === "unsupported") status = "refused";
  const allowed = ["planning", "ready", "ambiguous", "refused", "failed", "cancelled", "none"];
  if (allowed.includes(status)) turn.actionOutcome = status;
  if (plan.reason != null) turn.actionReason = String(plan.reason);
  if (plan.intent != null) turn.actionIntent = typeof plan.intent === "string" ? plan.intent : JSON.stringify(plan.intent);
  if (plan.action_plan != null) turn.actionPlan = plan.action_plan;
  else if (plan.plan != null) turn.actionPlan = plan.plan;
  if (status === "ready") turn.actionPlan = turn.actionPlan || plan.action;
  if (status === "cancelled") { turn.cancelled = true; turn.status = "cancelled";  showCancelledActionFeedback(turn); }
  if (status === "refused" || status === "failed" || status === "ambiguous") setActionOutcome(turn, status, plan.reason);
  else {
    const tags = {planning:["动作规划中","queued"], ready:["动作校验通过","queued"], refused:["动作未执行","failed"], failed:["动作处理失败","failed"], ambiguous:["动作意图不明确","failed"], cancelled:["动作已取消","cancelled"]};
    if (tags[status]) setTag(turn.tag, tags[status][0], tags[status][1]);
    renderDetails(turn);
  }
}
function setActionOutcome(turn, outcome, reason) {
  if (turn.cancelled || turn.terminalError) return;
  if (["refused", "failed", "partial"].includes(outcome)) {
    const note = (outcome === "refused" ? "未执行" : outcome === "partial" ? "后台处理不完整" : "处理失败") + (reason ? "：" + actionReasonText(reason) : "");
    turn.actionDiagnostics = turn.actionDiagnostics || [];
    if (turn.actionDiagnostics[turn.actionDiagnostics.length - 1] !== note) turn.actionDiagnostics.push(note);
  }
  turn.actionOutcome = outcome;
  turn.actionReason = reason == null ? "" : String(reason);
  if (outcome === "refused") setTag(turn.tag, "动作未执行", "failed");
  else if (outcome === "ambiguous") setTag(turn.tag, "动作意图不明确", "failed");
  else if (outcome === "failed") setTag(turn.tag, "动作处理失败", "failed");
  else if (outcome === "partial") setTag(turn.tag, "后台处理不完整", "failed");
  else if (outcome === "ready") setTag(turn.tag, "动作校验通过", "queued");
  else if (outcome === "completed" && turn.status === "done") setTag(turn.tag, "本轮完成 · 后台处理结束", "done");
  renderDetails(turn);
}
function renderActionFeedback(turn, feedback) {
  if (!feedback || !["ready", "refused", "failed", "cancelled"].includes(feedback.status) || typeof feedback.text !== "string") return;
  if (turn.cancelled || turn.terminalError) return;
  const text = feedback.text.trim().slice(0, 240);
  if (!text) return;
  turn.actionFeedback = {status: feedback.status, text};
  upsertActionFeedbackNote(turn, feedback.status, text);
}
function upsertActionFeedbackNote(turn,status,text){turn.actionFeedback={status,text};renderDetails(turn);}
function showCancelledActionFeedback(turn) {
  turn.actionFeedback = {status:"cancelled", text:"本轮请求已取消。"};
  upsertActionFeedbackNote(turn, turn.actionFeedback.status, turn.actionFeedback.text);
}
function ensureTurnCancel(turn) {
  if (turn.answer.querySelector(".turn-cancel")) return;
  const cancel = document.createElement("button"); cancel.type = "button"; cancel.className = "turn-cancel"; cancel.textContent = "取消";
  cancel.addEventListener("click", () => cancelTurn(turn.id));
  turn.meta.appendChild(cancel);
}
function makeTurn(text, id, status) {
  const existing = turnMap.get(id);
  if (existing) return existing;
  const user = document.createElement("div"); user.className = "bubble user"; user.textContent = text;
  const answer = document.createElement("div"); answer.className = "bubble bot"; answer.dataset.turnId = id; answer.tabIndex = 0;
  const body = document.createElement("span"); body.className = "reply-text";
  const meta = document.createElement("span"); meta.className = "meta";
  const tag = document.createElement("span"); tag.className = "tag"; tag.textContent = status || "排队中";
  const turn = {id, text, answer, body, tag, meta, status: status || "queued", cancelled:false, accumulated:"", sentenceBuffer:"", result:null, actionOutcome:"none", actionReason:"", actionIntent:"", actionPlan:null, agentStatus:null, agentError:"", actionDiagnostics:[]};
  meta.append(tag); ensureTurnCancel(turn);
  answer.append(body, meta); historyBox.append(user, answer);
  turnMap.set(id, turn); latestTurnId = id;
  const select = () => {
    selectedTurnId = id;
    historyBox.querySelectorAll(".bubble.bot").forEach((node) => node.classList.toggle("selected", node.dataset.turnId === id));
    renderDetails(turn);
  };
  answer.addEventListener("click", select);
  answer.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") select(); });
  select(); historyBox.scrollTop = historyBox.scrollHeight; updateQueueLabel(); return turn;
}
function addDelta(turn, text) {
  if (!text || turn.cancelled) return;
  turn.accumulated += text; turn.body.textContent = turn.accumulated; turn.sentenceBuffer += text;
  const parts = turn.sentenceBuffer.match(/[^。！？!?；;\r\n]+[。！？!?；;]+|[^\r\n]+\r?\n/g) || [];
  turn.sentenceBuffer = turn.sentenceBuffer.slice(parts.join("").length);

}
function finishTurn(turn, result) {
  if (turn.cancelled || turn.replyFinished) return;
  turn.replyFinished = true;
  turn.result = result || {};
  const full = String(turn.result.reply_text || "");
  if (full && full !== turn.accumulated) {
    const tail = full.startsWith(turn.accumulated) ? full.slice(turn.accumulated.length) : "";
    if (!turn.accumulated) turn.sentenceBuffer = full;
    else turn.sentenceBuffer += tail;
    turn.accumulated = full; turn.body.textContent = full;
  }

  turn.sentenceBuffer = "";
  if (["ready", "planning", "ambiguous", "refused", "failed", "cancelled"].includes(turn.actionOutcome)) {
    const tags = {ready:["动作校验通过","queued"], planning:["动作规划中","queued"], ambiguous:["动作意图不明确","failed"], refused:["动作被拒绝","failed"], failed:["动作处理失败","failed"], cancelled:["动作已取消","cancelled"]};
    const tag = tags[turn.actionOutcome]; setTag(turn.tag, tag[0], tag[1]);
  } else if (turn.status !== "waiting_action") setTag(turn.tag, "回复完成", "done");
  const expr = turn.result.package && turn.result.package.expression;

  renderDetails(turn); updateQueueLabel();
}
async function cancelTurn(id) {
  const turn = turnMap.get(id); if (!turn || turn.cancelled || turn.status === "done") return;
  turn.cancelled = true; turn.status = "cancelled";

  showCancelledActionFeedback(turn);
  turn.answer.classList.add("partial"); setTag(turn.tag, "已取消 · 部分回复", "cancelled");
  const button = turn.answer.querySelector(".turn-cancel"); if (button) button.remove();
  try { await fetch("/api/turns/" + encodeURIComponent(id) + "/cancel", {method:"POST"}); } catch (_) {}
  updateQueueLabel();
}
function resetForEventStream(streamId) {
  if (!streamId) return false;
  const next = String(streamId);
  if (!next) return false;
  if (eventStreamId === null) {
    eventStreamId = next;
    // A live page may have accumulated legacy cursors before the server began
    // tagging events with epochs. Reset that cursor once the new epoch appears.
    if (eventCursor <= 0) return false;
    eventStreamId = null;
  }
  if (next === eventStreamId) return false;
  if (retiredEventStreams.has(next)) return "retired";
  if (eventStreamId) {
    retiredEventStreams.add(eventStreamId);
    while (retiredEventStreams.size > 64) {
      retiredEventStreams.delete(retiredEventStreams.values().next().value);
    }
  }
  eventStreamId = next;
  eventCursor = 0;
  pendingTurnEvents = [];
  pendingTurnLookupAttempts.clear();
  restoredTurnEvents.clear();
  liveTurnIds.clear();
  clearTimeout(turnRetry);
  clearTimeout(eventEpochRefreshTimer);
  eventEpochRefreshTimer = setTimeout(() => {
    eventEpochRefreshTimer = null;
    if (turnsLoading) {
      eventEpochRefreshTimer = setTimeout(() => resetSnapshotForCurrentStream(), 25);
      return;
    }
    loadTurns({historical:true});
  }, 0);
  if (eventSource) {
    const generation = eventConnectionGeneration;
    clearTimeout(eventRetry);
    eventRetry = setTimeout(() => {
      if (generation === eventConnectionGeneration) connectEvents();
    }, 0);
  }
  return true;
}
function resetSnapshotForCurrentStream() {
  eventEpochRefreshTimer = null;
  if (turnsLoading) {
    eventEpochRefreshTimer = setTimeout(resetSnapshotForCurrentStream, 25);
    return;
  }
  loadTurns({historical:true});
}
function onRuntimeEvent(event, options = {}) {
  const streamId = event && event.stream_id;
  let streamChanged = false;
  if (streamId != null && String(streamId)) {
    if (retiredEventStreams.has(String(streamId))) return false;
    streamChanged = resetForEventStream(streamId);
    if (streamChanged === "retired") return false;
  }
  const eventId = event && event.id;
  const hasEventId = typeof eventId === "number" && Number.isSafeInteger(eventId) && eventId > 0;
  // SSE is at-least-once across reconnects. Suppress only duplicate valid
  // cursors; idless legacy/mock events retain their old behavior.
  if (!options.internalReplay && hasEventId && eventId <= eventCursor) return false;
  if (hasEventId) eventCursor = Math.max(eventCursor, eventId);
  if ((manualModeActive || otaModeActive) && event.turn_id) {
    manualBlockedTurnIds.add(event.turn_id);
    return true;
  }
  if (event.turn_id && manualBlockedTurnIds.has(event.turn_id)) return true;
  const turn = event.turn_id && turnMap.get(event.turn_id), data = event.data || {};
  if (event.type === "resync") {
    // A stream change already schedules a fresh snapshot after any in-flight
    // turn load. Same-stream resyncs still need to reload immediately.
    if (!streamChanged && !manualModeActive && !otaModeActive) loadTurns({historical:true});
    return true;
  }
  if (event.type === "stop") {

    if (manualModeActive) {
      window.dispatchEvent(new CustomEvent("robot:runtime-stop", {
        detail: { id: event.id, stream_id: event.stream_id, data },
      }));
    }
    setTurnStatus("运行时已停止"); return true;
  }
  if (!turn) {
    if (event.turn_id) {
      markLiveTurn(event.turn_id);
      pendingTurnEvents.push(event);
      if (!turnsLoading) loadTurns({historical:false});
    }
    return true;
  }
  if (ACTION_DETAIL_EVENTS.includes(event.type)) {
    if (!turn.cancelled || event.type === "action.device") applyActionDetailEvent(turn, event);
    return true; // Read-only diagnostics never replay animation or change turn lifecycle.
  }
  if (turn.terminalError || (turn.cancelled && event.type !== "turn.cancelled")) return true;
  if (turn.restored && ["done", "cancelled", "error"].includes(turn.status)) { bufferRestoredEvent(event); return true; }
  if (event.type === "turn.queued") { turn.status = "queued"; setTag(turn.tag,"排队中","queued"); }
  if (event.type === "turn.started") { turn.status = "running"; setTag(turn.tag,"生成中","running"); setTurnStatus("正在生成回复"); }
  if (event.type === "reply.delta") addDelta(turn, data.text);
  if (event.type === "reply.done") finishTurn(turn, data.result || data);
  if (event.type === "action.plan") applyActionPlan(turn, data);
  if (event.type === "action.pending") { turn.actionPending = true; turn.status = "waiting_action"; setTag(turn.tag,"动作规划中","queued"); }
  if (event.type === "action.ready") {
    renderActionFeedback(turn, data.action_feedback);
    if (data.status != null) turn.agentStatus = data.status;
    const readyState = String(data.status || data.action_status || "").toLowerCase();
    const isReadyCandidate = !!data.action && (!readyState || readyState === "ready");
    if (["planning", "ready", "ambiguous", "refused", "failed", "cancelled", "no_action", "unsupported"].includes(readyState)) {
      applyActionPlan(turn, {status:readyState, reason:data.reason, intent:data.intent, action_plan:data.action_plan || data.action || null});
    } else if (!isReadyCandidate) {
      turn.agentError = data.reason || turn.agentError;
      setActionOutcome(turn, "refused", data.reason);
    } else {
      setActionOutcome(turn, "ready", "");
      turn.actionPlan = turn.actionPlan || data.action;
      renderDetails(turn);

    }
  }
  if (event.type === "action.complete") {
    renderActionFeedback(turn, data.action_feedback);
    turn.actionPending = false;
    if (!turn.cancelled) turn.status = "done";
    const actionStatus = String(data.action_status || data.status || "").toLowerCase();
    if (data.agent_status != null || data.status != null) turn.agentStatus = data.agent_status ?? data.status;
    if (data.error) turn.agentError = String(data.error);
    const reason = data.action_rejection_reason || data.reason || data.error;
    if (data.required_action_missing) {
      turn.actionDiagnostics = turn.actionDiagnostics || [];
      const note = "动作未执行：未满足必须执行动作要求";
      if (turn.actionDiagnostics[turn.actionDiagnostics.length - 1] !== note) turn.actionDiagnostics.push(note);
    }
    if (Array.isArray(data.action_rejections) && data.action_rejections.length) {
      turn.actionDiagnostics = turn.actionDiagnostics || [];
      const note = "动作拒绝记录：" + data.action_rejections.map((item) => typeof item === "string" ? item : JSON.stringify(item)).join("；");
      if (turn.actionDiagnostics[turn.actionDiagnostics.length - 1] !== note) turn.actionDiagnostics.push(note);
    }
    if (data.steps_exhausted) {
      turn.actionDiagnostics = turn.actionDiagnostics || [];
      const note = "后台步骤达到上限";
      if (turn.actionDiagnostics[turn.actionDiagnostics.length - 1] !== note) turn.actionDiagnostics.push(note);
    }
    if (reason) turn.actionReason = String(reason);
    if (["refused", "failed", "partial"].includes(actionStatus)) {
      setActionOutcome(turn, actionStatus, reason);
    } else if (["ready", "completed", "complete", "succeeded", "success"].includes(actionStatus)) {
      setActionOutcome(turn, actionStatus === "ready" ? "ready" : "completed", "");
    } else {
      renderDetails(turn);
    }
    const cancel = turn.answer.querySelector(".turn-cancel"); if (cancel) cancel.remove();
  }
  if (event.type === "turn.done") {
    if (!turn.replyFinished) finishTurn(turn, {});
    const awaitingAction = turn.actionPending && !["refused", "failed", "partial", "completed"].includes(turn.actionOutcome);
    turn.status = awaitingAction ? "waiting_action" : "done";
    if (!turn.cancelled && !["refused", "failed", "partial", "ambiguous"].includes(turn.actionOutcome)) {
      const activeAction = {planning:["动作规划中","queued"], ready:["动作校验通过","queued"], completed:["本轮完成 · 后台处理结束","done"]}[turn.actionOutcome];
      const label = awaitingAction ? ["回复完成 · 动作处理中","queued"] : activeAction || ["本轮完成","done"];
      setTag(turn.tag, label[0], label[1]);
    }
    if (!awaitingAction) { const cancel = turn.answer.querySelector(".turn-cancel"); if (cancel) cancel.remove(); }
    setTurnStatus("本轮完成");
  }
  if (event.type === "turn.error") {
    turn.status="error"; turn.answer.classList.add("partial"); setTag(turn.tag,"失败 · 部分回复","failed");
    if (data.error) turn.body.textContent += (turn.body.textContent ? " / " : "") + "请求失败：" + data.error;
    setTurnStatus("请求失败");
  }
  if (event.type === "turn.cancelled") {
    turn.cancelled=true; turn.status="cancelled";
    showCancelledActionFeedback(turn);
    turn.answer.classList.add("partial"); setTag(turn.tag,"已取消 · 部分回复","cancelled");
  }
  updateQueueLabel();
  return true;
}
function connectEvents() {
  if (!("EventSource" in window)) return;
  const generation = ++eventConnectionGeneration;
  if (eventSource) eventSource.close();
  const source = new EventSource("/api/events?after=" + eventCursor);
  eventSource = source;
  source.onmessage = (e) => {
    if (generation !== eventConnectionGeneration || source !== eventSource) return;
    try { onRuntimeEvent(JSON.parse(e.data)); } catch (_) { setTurnStatus("事件解析失败"); }
  };
  source.onerror = () => {
    if (generation !== eventConnectionGeneration || source !== eventSource) return;
    setTurnStatus("实时事件断开，正在重连"); source.close(); eventSource=null; clearTimeout(eventRetry);
    eventRetry=setTimeout(() => { if (generation === eventConnectionGeneration) connectEvents(); },1200);
  };
}
async function loadTurns(options = {}) {
  if (deviceConsoleOnly) return false;
  if (turnsLoading) return false;
  turnsLoading = true;
  const loadManualEpoch = manualModeEpoch;
  try {
    const response = await fetch("/api/turns?limit=100");
    if (!response.ok) return false;
    const data = await response.json();
    if (manualModeActive || loadManualEpoch !== manualModeEpoch) return false;
    (data.turns || []).slice().reverse().forEach((item) => {
      let turn = turnMap.get(item.turn_id);
      const isNew = !turn;
      if (isNew) turn = makeTurn(item.text || "", item.turn_id, item.status);
      const queuedEvents = pendingTurnEvents.some((event) => event.turn_id === item.turn_id);
      const replayingLive = liveTurnIds.has(item.turn_id) && queuedEvents;
      turn.text = item.text || turn.text;
      if (item.status === "cancelled") { turn.cancelled = true; turn.status = "cancelled"; }
      if (item.status === "error") { turn.terminalError = true; turn.status = "error"; }
      if (turn.cancelled) showCancelledActionFeedback(turn);
      if (!turn.cancelled && !turn.terminalError) turn.status = replayingLive ? (turn.status === "running" ? "running" : "queued") : (item.status || turn.status);
      if (options.historical && ["done", "cancelled", "error"].includes(item.status) && !liveTurnIds.has(item.turn_id)) turn.restored = true;
      if (item.action_details) {
        const oldTime = turn.actionDetails?.timeline?.at(-1)?.time || 0;
        const newTime = item.action_details.timeline?.at(-1)?.time || 0;
        if (!turn.actionDetails || newTime >= oldTime) turn.actionDetails = item.action_details;
      }
      const snapshotMetrics = item.metrics || (item.result && item.result.metrics) || {};
      if (!replayingLive && !turn.cancelled && !turn.terminalError) renderActionFeedback(turn, snapshotMetrics.action_feedback);
      if (item.result && !replayingLive) {
        turn.result = item.result;
        turn.accumulated = String(item.result.reply_text || "");
        turn.body.textContent = turn.accumulated;
        turn.replyFinished = true;
        const savedMetrics = snapshotMetrics;
        const savedPlan = item.result.action_plan || savedMetrics.action_plan;
        const savedPlanStatus = savedMetrics.action_plan_status;
        if (!turn.cancelled && !turn.terminalError && (savedPlan || savedPlanStatus)) applyActionPlan(turn, {
          action_plan: savedPlan,
          status: savedPlanStatus || (savedPlan && (savedPlan.status || savedPlan.state)),
          reason: (savedPlan && savedPlan.reason) || savedMetrics.action_plan_reason,
          intent: (savedPlan && savedPlan.intent) || savedMetrics.action_intent || savedMetrics.intent,
        });
        const savedIntent = item.result.intent || savedMetrics.action_intent || savedMetrics.intent;
        if (savedIntent != null) turn.actionIntent = typeof savedIntent === "string" ? savedIntent : JSON.stringify(savedIntent);
        const legacyActionStatus = String(savedMetrics.action_result_status || item.result.action_status || savedMetrics.action_status || savedMetrics.agent_status || "").toLowerCase();
        const terminalPlanStatuses = ["ambiguous", "refused", "failed", "cancelled", "ready", "none"];
        const actionStatus = String(
          terminalPlanStatuses.includes(savedPlanStatus) ? savedPlanStatus :
          ["refused", "failed", "partial", "ambiguous", "ready", "completed"].includes(legacyActionStatus) ? legacyActionStatus :
          savedPlanStatus || legacyActionStatus
        ).toLowerCase();
        if (turn.cancelled || turn.terminalError) {
          // Cancel/error snapshots outrank action plan and agent diagnostics.
        } else
        if (!["refused", "failed", "partial"].includes(actionStatus) && ["ready", "completed"].includes(actionStatus)) turn.actionOutcome = actionStatus === "ready" ? "ready" : "completed";
        if (!turn.cancelled && !turn.terminalError && ["refused", "failed", "partial", "ambiguous"].includes(actionStatus)) {
          turn.actionOutcome = actionStatus;
          turn.actionReason = String(item.result.action_rejection_reason || item.result.action_reason || savedMetrics.action_rejection_reason || savedMetrics.agent_error || "");
          turn.agentStatus = item.result.agent_status || savedMetrics.agent_status || actionStatus;
          turn.agentError = String(item.result.agent_error || savedMetrics.agent_error || "");
          turn.actionDiagnostics = [];
          if (turn.actionReason) turn.actionDiagnostics.push((actionStatus === "refused" ? "未执行：" : actionStatus === "partial" ? "后台处理不完整：" : actionStatus === "ambiguous" ? "意图不明确：" : "处理失败：") + actionReasonText(turn.actionReason));
          const rejections = item.result.action_rejections || savedMetrics.action_rejections;
          if (Array.isArray(rejections) && rejections.length) turn.actionDiagnostics.push("动作拒绝记录：" + rejections.map((entry) => typeof entry === "string" ? entry : JSON.stringify(entry)).join("；"));
          if (item.result.steps_exhausted || savedMetrics.steps_exhausted) turn.actionDiagnostics.push("后台步骤达到上限");
        }
      } else if (item.error && !replayingLive) turn.body.textContent = "请求失败：" + item.error;
      const labels = {queued:["排队中","queued"], running:["生成中","running"], waiting_action:["回复完成 · 动作处理中","queued"], done:["本轮完成","done"], cancelled:["已取消 · 部分回复","cancelled"], error:["失败 · 部分回复","failed"]};
      const label = turn.cancelled ? ["已取消 · 部分回复","cancelled"] : labels[turn.status];
      if (label) setTag(turn.tag, label[0], label[1]);
      if (turn.cancelled) setTag(turn.tag, "已取消 · 部分回复", "cancelled");
      else if (turn.terminalError) setTag(turn.tag, "失败 · 部分回复", "failed");
      else if (["refused", "failed", "partial", "ambiguous"].includes(turn.actionOutcome)) setTag(turn.tag, turn.actionOutcome === "refused" ? "动作未执行" : turn.actionOutcome === "ambiguous" ? "动作意图不明确" : turn.actionOutcome === "partial" ? "后台处理不完整" : "动作处理失败", "failed");
      else if (!turn.cancelled && turn.actionOutcome === "ready") setTag(turn.tag, "动作校验通过", "queued");
      else if (!turn.cancelled && turn.actionOutcome === "planning") setTag(turn.tag, "动作规划中", "queued");
      else if (!turn.cancelled && turn.actionOutcome === "completed") setTag(turn.tag, "本轮完成 · 后台处理结束", "done");
      if (turn.status === "cancelled" || turn.status === "error") turn.answer.classList.add("partial");
      if (["done", "cancelled", "error"].includes(turn.status)) {
        const cancel = turn.answer.querySelector(".turn-cancel"); if (cancel) cancel.remove();
      }
      if (turn.id === selectedTurnId) renderDetails(turn);
    });
    updateQueueLabel();
    return true;
  } catch (_) { return false; }
  finally {
    turnsLoading = false;
    if (manualModeActive) pendingTurnEvents = [];
    else if (pendingTurnEvents.length) {
      const queued = pendingTurnEvents.splice(0).sort((a,b)=>(Number(a.id)||0)-(Number(b.id)||0));
      queued.forEach((event) => {
        if (turnMap.has(event.turn_id)) onRuntimeEvent(event, {internalReplay:true});
        else pendingTurnEvents.push(event);
      });
      const unknownIds = new Set(pendingTurnEvents.filter((event) => !turnMap.has(event.turn_id)).map((event) => event.turn_id));
      unknownIds.forEach((id) => {
        const attempts = (pendingTurnLookupAttempts.get(id) || 0) + 1;
        if (attempts > 5) {
          pendingTurnLookupAttempts.delete(id);
          pendingTurnEvents = pendingTurnEvents.filter((event) => event.turn_id !== id);
        } else pendingTurnLookupAttempts.set(id, attempts);
      });
      if (pendingTurnEvents.length && !turnsLoading) {
        clearTimeout(turnRetry); turnRetry = setTimeout(() => loadTurns({historical:false}), 1000);
      }
    }
  }
}
document.getElementById("input-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (manualModeActive || otaModeActive || deviceConsoleOnly || !consoleModeKnown) { setTurnStatus(otaModeActive ? "Wi‑Fi 固件维护中 · AI 输入已暂停" : deviceConsoleOnly ? "硬件控制台未启用 AI 输入" : "手动模式已开启，AI 输入已暂停"); return; }
  const input=document.getElementById("text-input"), button=document.getElementById("send-btn"), text=input.value.trim();
  if(!text){showError("先输入一条消息");return;}
  button.disabled=true; button.textContent="提交中…";
  try {
    const response=await fetch("/api/turns",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({text})});
    if (manualModeActive || otaModeActive || deviceConsoleOnly) return;
    {
      const data=await response.json(); if(!response.ok||!data.ok||!data.turn_id)throw new Error(data.error||"提交失败");
      markLiveTurn(data.turn_id); makeTurn(text,data.turn_id,"排队中"); replayPendingTurnEvents(data.turn_id); input.value=""; setTurnStatus("请求已排队");
    }
  } catch(err){showError("提交失败："+err.message);setTurnStatus("提交失败 · 输入已保留");}
  finally{button.disabled=manualModeActive || otaModeActive || deviceConsoleOnly || !consoleModeKnown;button.textContent="发送";if(!button.disabled)input.focus();updateQueueLabel();}
});
document.getElementById("stop-btn").addEventListener("click",async()=>{

  turnMap.forEach((turn)=>{if(turn.status==="queued"||turn.status==="running"||turn.status==="waiting_action"){
    turn.cancelled=true;turn.status="cancelled";turn.answer.classList.add("partial");setTag(turn.tag,"已停止 · 部分回复","cancelled");
    const cancel=turn.answer.querySelector(".turn-cancel");if(cancel)cancel.remove();
  }});
  setTurnStatus("正在停止…");
  try{const response=await fetch('/api/stop',{method:'POST'});const data=await response.json();if(!response.ok||data.ok!==true)throw Error(data.error||'停止未确认');setTurnStatus('已发送停止指令');}
  catch(error){setTurnStatus('停止未确认，请重试');showError('停止未确认：'+error.message);}
  updateQueueLabel();
});
document.querySelectorAll("[data-tab]").forEach((button)=>button.addEventListener("click",()=>{
  document.querySelectorAll("[data-tab]").forEach((tab)=>tab.setAttribute("aria-selected",String(tab===button)));
  document.querySelectorAll(".tab-content").forEach((panel)=>panel.classList.toggle("active",panel.dataset.panel===button.dataset.tab));
}));

async function refreshState(){
 try {const data=await api('GET','/api/state',null,{silent:true});
 deviceConsoleOnly=data.device_console===true;consoleModeKnown=true;
 document.getElementById('runtime-label').textContent='服务在线';
 document.getElementById('runtime-dot').className='dot online';
 document.getElementById('restart-required').hidden=!(data.runtime?.restart_required);
 } catch(_){consoleModeKnown=false;document.getElementById('runtime-label').textContent='服务离线 · 正在重连';document.getElementById('runtime-dot').className='dot offline';}
 applyAiConsoleGate();
}
window.addEventListener('robot:device-status',event=>{const d=event.detail;const locked=!!d.manual?.enabled||!!d.maintenance?.active;if(locked!==manualModeActive){manualModeEpoch++;manualModeActive=locked;}applyAiConsoleGate();});
applyAiConsoleGate();refreshState().finally(()=>{loadTurns({historical:true});connectEvents();});
setInterval(refreshState,5000);
