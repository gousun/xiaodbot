/* 小 S 控制台前端（设计 §9 / §9.1）—— 原生 JS，无框架、无 CDN，离线可用。
   关键帧插值 sampleAction() 与 xiaozhitemp/pc/action_model.sample 语义逐条对齐：
   起始全 90/0 中位、缺失关节沿用上一帧、线性插值、非 loop 钳到首末帧、loop 取模。 */
"use strict";

const JOINTS = ["left_arm_abduct", "left_arm_lift", "right_arm_abduct", "right_arm_lift", "head_lift"];
const TRACK_KEYS = ["linear", "turn"];
const JOINT_NEUTRAL = 90;
const TRACK_NEUTRAL = 0;

/* ---- 与 action_model.sample 完全一致的插值（硬要求） ---- */

function resolveFrames(spec) {
  const jointsState = {};
  const tracksState = {};
  JOINTS.forEach((j) => { jointsState[j] = JOINT_NEUTRAL; });
  TRACK_KEYS.forEach((t) => { tracksState[t] = TRACK_NEUTRAL; });
  const frames = [];
  for (const frame of (spec && Array.isArray(spec.keyframes) ? spec.keyframes : [])) {
    if (typeof frame !== "object" || frame === null) continue;
    const fj = typeof frame.joints === "object" && frame.joints !== null ? frame.joints : {};
    const ft = typeof frame.tracks === "object" && frame.tracks !== null ? frame.tracks : {};
    for (const [k, v] of Object.entries(fj)) if (JOINTS.includes(k)) jointsState[k] = v;
    for (const [k, v] of Object.entries(ft)) if (TRACK_KEYS.includes(k)) tracksState[k] = v;
    frames.push({ t: frame.t || 0, joints: { ...jointsState }, tracks: { ...tracksState } });
  }
  return frames;
}

function stateAt(frames, idx) {
  return { joints: { ...frames[idx].joints }, tracks: { ...frames[idx].tracks } };
}

function sampleAction(spec, tMs) {
  const frames = resolveFrames(spec);
  if (!frames.length) return null; // python 版抛 ValueError；前端回到 idle 即可
  const firstT = frames[0].t;
  const lastT = frames[frames.length - 1].t;
  let duration = spec.duration_ms;
  duration = Number.isInteger(duration) && duration > 0 ? duration : lastT;
  let t = tMs;
  if (spec.loop) t = ((tMs % duration) + duration) % duration;
  else t = Math.min(Math.max(tMs, firstT), lastT);
  if (t <= firstT) return stateAt(frames, 0);
  if (t >= lastT) return stateAt(frames, frames.length - 1);
  for (let i = 0; i < frames.length - 1; i++) {
    const f0 = frames[i];
    const f1 = frames[i + 1];
    if (!(f0.t <= t && t <= f1.t)) continue;
    if (t === f0.t) return stateAt(frames, i);
    if (t === f1.t) return stateAt(frames, i + 1);
    const u = (t - f0.t) / (f1.t - f0.t);
    const joints = {};
    const tracks = {};
    JOINTS.forEach((j) => { joints[j] = f0.joints[j] + (f1.joints[j] - f0.joints[j]) * u; });
    TRACK_KEYS.forEach((k) => { tracks[k] = f0.tracks[k] + (f1.tracks[k] - f0.tracks[k]) * u; });
    return { joints, tracks };
  }
  return stateAt(frames, frames.length - 1);
}

/* ---- API 访问（所有非 200 / ok:false 都显示红色错误行，不静默） ---- */

const errorLine = document.getElementById("error-line");
let errorTimer = null;

function showError(message) {
  errorLine.textContent = "出错了：" + message;
  errorLine.hidden = false;
  clearTimeout(errorTimer);
  errorTimer = setTimeout(() => { errorLine.hidden = true; }, 8000);
}

async function api(method, path, body) {
  let resp;
  try {
    resp = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    showError("网络错误：" + err.message);
    throw err;
  }
  let payload = null;
  try { payload = await resp.json(); } catch (err) { payload = null; }
  if (resp.status !== 200 || !payload || payload.ok !== true) {
    const message = payload && payload.error ? payload.error : "HTTP " + resp.status;
    showError(message);
    throw new Error(message);
  }
  return payload;
}

/* ---- 关节 / 履带驱动 ---- */

const faceWrap = document.getElementById("face-wrap");
const faceGroup = document.getElementById("face");
const bodyGroup = document.getElementById("body");
const mouthPath = document.getElementById("mouth");
const mouthOpen = document.getElementById("mouth-open");
const thinkingDots = document.getElementById("thinking-dots");
const actionHud = document.getElementById("action-hud");
const actionName = document.getElementById("action-name");
const progressFill = document.getElementById("progress-fill");

const MOUTH_BY_EMOTION = {
  idle: "M98 160 Q120 174 142 160",
  happy: "M94 154 Q120 182 146 154",
  sad: "M98 172 Q120 156 142 172",
  thinking: "M102 166 Q120 170 138 166",
  speaking: "M98 160 Q120 174 142 160",
};

function setEmotion(name) {
  faceGroup.dataset.emotion = name;
  mouthPath.setAttribute("d", MOUTH_BY_EMOTION[name] || MOUTH_BY_EMOTION.idle);
  thinkingDots.setAttribute("opacity", name === "thinking" ? "1" : "0");
  const happy = name === "happy";
  document.getElementById("blush-l").setAttribute("opacity", happy ? "0.8" : "0");
  document.getElementById("blush-r").setAttribute("opacity", happy ? "0.8" : "0");
}

function buildTrackRibs(id) {
  const group = document.getElementById(id);
  for (let y = 44; y <= 176; y += 16) {
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", "20");
    line.setAttribute("x2", "58");
    line.setAttribute("y1", String(y));
    line.setAttribute("y2", String(y));
    line.setAttribute("stroke", "#39434f");
    line.setAttribute("stroke-width", "4");
    group.appendChild(line);
  }
}

function applyState(state) {
  const j = state.joints;
  const leftAbduct = (j.left_arm_abduct - 90) * 0.8;   // 外展：绕肩点，左右镜像
  const rightAbduct = (90 - j.right_arm_abduct) * 0.8;
  const leftLift = (j.left_arm_lift - 90) * 0.6;       // 上下：绕肘点
  const rightLift = (90 - j.right_arm_lift) * 0.6;
  document.getElementById("left-arm-abduct").setAttribute("transform", `rotate(${leftAbduct.toFixed(2)} 39 52)`);
  document.getElementById("right-arm-abduct").setAttribute("transform", `rotate(${rightAbduct.toFixed(2)} 201 52)`);
  document.getElementById("left-arm-lift").setAttribute("transform", `rotate(${leftLift.toFixed(2)} 39 86)`);
  document.getElementById("right-arm-lift").setAttribute("transform", `rotate(${rightLift.toFixed(2)} 201 86)`);
  faceWrap.style.transform = `rotate(${((90 - j.head_lift) * 0.25).toFixed(2)}deg) translateY(${(-(90 - j.head_lift) * 0.06).toFixed(2)}px)`;

  const tracks = state.tracks;
  trackOffsets.left -= (tracks.linear * 3.2 + tracks.turn * 1.6);
  trackOffsets.right -= (tracks.linear * 3.2 - tracks.turn * 1.6);
  document.getElementById("track-left-ribs").setAttribute("transform", `translate(0 ${(trackOffsets.left % 16).toFixed(2)})`);
  document.getElementById("track-right-ribs").setAttribute("transform", `translate(0 ${(trackOffsets.right % 16).toFixed(2)})`);
  bodyGroup.setAttribute("transform", `rotate(${(tracks.turn * 3).toFixed(2)} 120 180) translate(${(tracks.linear * 2).toFixed(2)} 0)`);
}

const trackOffsets = { left: 0, right: 0 };
buildTrackRibs("track-left-ribs");
buildTrackRibs("track-right-ribs");

/* ---- 动作播放（requestAnimationFrame + 进度条） ---- */

const playback = { spec: null, start: 0, playing: false, onDone: null };

function showActionHud(spec) {
  actionHud.hidden = false;
  actionName.textContent = "动作：" + (spec.label || spec.name || "未命名");
  document.getElementById("current-action").textContent = "动作：" + (spec.label || spec.name || "未命名");
}

function playAction(spec, onDone) {
  if (!spec || !Array.isArray(spec.keyframes) || !spec.keyframes.length) {
    setEmotion("idle");
    if (typeof onDone === "function") onDone();
    return;
  }
  playback.spec = spec;
  playback.start = performance.now();
  playback.playing = true;
  playback.onDone = typeof onDone === "function" ? onDone : null;
  showActionHud(spec);
  requestAnimationFrame(tick);
}

function tick(now) {
  if (!playback.playing || !playback.spec) return;
  const t = now - playback.start;
  const state = sampleAction(playback.spec, t);
  if (state) applyState(state);
  const duration = Number.isInteger(playback.spec.duration_ms) && playback.spec.duration_ms > 0
    ? playback.spec.duration_ms : 0;
  const pct = playback.spec.loop && duration
    ? ((t % duration) / duration) * 100
    : Math.min(100, duration ? (t / duration) * 100 : 100);
  progressFill.style.width = pct.toFixed(1) + "%";
  if (!playback.spec.loop && duration && t >= duration) {
    playback.playing = false;
    progressFill.style.width = "100%";
    const done = playback.onDone;
    playback.onDone = null;
    setEmotion("idle");
    if (done) done();
    return;
  }
  requestAnimationFrame(tick);
}

/* ---- 语音（浏览器 speechSynthesis，说话时嘴动） ---- */

const voiceToggle = document.getElementById("voice-on");
let mouthTimer = null;

function setMouthOpen(open) {
  mouthOpen.setAttribute("ry", open ? "10" : "0");
  mouthPath.setAttribute("opacity", open ? "0.25" : "1");
}

function speak(text) {
  if (!voiceToggle.checked || !("speechSynthesis" in window) || !text) return;
  try {
    speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = "zh-CN";
    utterance.onstart = () => {
      setEmotion("speaking");
      mouthTimer = setInterval(() => setMouthOpen(Math.random() > 0.5), 140);
    };
    utterance.onend = () => {
      clearInterval(mouthTimer);
      setMouthOpen(false);
      setEmotion("idle");
    };
    speechSynthesis.speak(utterance);
  } catch (err) {
    showError("语音朗读失败：" + err.message);
  }
}

/* ---- 表情驱动：action.label 关键词 + agent 状态 ---- */

function driveEmotion(result) {
  if (result.used_agent) setEmotion("thinking");
  const label = result.action ? String(result.action.label || result.action.name || "") : "";
  if (/开心|高兴|太好了|happy/i.test(label)) setEmotion("happy");
  else if (/沮丧|难过|呜|sad/i.test(label)) setEmotion("sad");
  else if (!result.used_agent) setEmotion("idle");
}

/* ---- 对话区 ---- */

const historyBox = document.getElementById("history");
const routeBox = document.getElementById("route-lines");
const routeViz = document.getElementById("route-viz");
const satisfactionRow = document.getElementById("satisfaction-row");
const feedbackRow = document.getElementById("feedback-row");
let lastMemoryId = null;

function addBubble(role, text, meta) {
  const div = document.createElement("div");
  div.className = "bubble " + role;
  div.textContent = text;
  if (meta) {
    const metaLine = document.createElement("span");
    metaLine.className = "meta";
    const tags = [];
    tags.push(`<span class="tag ${meta.hit ? "hit" : "miss"}">${meta.hit ? "HIT" : "MISS"}</span>`);
    if (meta.memory_id != null) tags.push(`<span class="tag hit">记忆 #${meta.memory_id}</span>`);
    if (meta.used_agent) tags.push('<span class="tag agent">agent</span>');
    if (meta.fallback_used) tags.push('<span class="tag miss">兜底</span>');
    tags.push(`<span>${meta.latency_ms}ms</span>`);
    metaLine.innerHTML = tags.join(" ");
    div.appendChild(metaLine);
  }
  historyBox.appendChild(div);
  historyBox.scrollTop = historyBox.scrollHeight;
}

function renderRoute(trace) {
  routeBox.innerHTML = "";
  if (!Array.isArray(trace) || !trace.length) { routeViz.hidden = true; return; }
  trace.forEach((step) => {
    const row = document.createElement("div");
    row.className = "route-line";
    const passed = step.pass !== false;
    row.innerHTML =
      `<span>第 ${step.level} 层</span> ` +
      `<span>候选[${(step.criteria || []).join(" / ")}]</span> ` +
      `<span>选 ${step.choice ?? "—"}</span> ` +
      `<span>p1=${step.p1 != null ? Number(step.p1).toFixed(3) : "—"}</span> ` +
      `<span class="${passed ? "pass" : "fail"}">${passed ? "通过" : (step.reason || "未通过")}</span>`;
    routeBox.appendChild(row);
  });
  routeViz.hidden = false;
}

function showSatisfaction(memoryId) {
  if (memoryId == null) { satisfactionRow.hidden = true; return; }
  lastMemoryId = memoryId;
  satisfactionRow.hidden = false;
  feedbackRow.hidden = true;
}

async function submitSatisfaction(ok) {
  if (lastMemoryId == null) return;
  const feedback = document.getElementById("feedback-input").value.trim();
  try {
    const data = await api("POST", "/api/satisfaction", { memory_id: lastMemoryId, ok, feedback });
    if (ok) {
      satisfactionRow.hidden = true;
      addBubble("bot", "谢谢你的肯定！");
      return;
    }
    feedbackRow.hidden = true;
    if (data.action) {
      addBubble("bot", data.reply_text || "我重新学了一个动作，再看一次～");
      playAction(data.action);
    } else {
      addBubble("bot", data.reply_text || "好的，我会改进的。");
    }
    refreshState();
  } catch (err) { /* showError 已提示 */ }
}

document.getElementById("sat-ok").addEventListener("click", () => submitSatisfaction(true));
document.getElementById("sat-bad").addEventListener("click", () => { feedbackRow.hidden = false; });
document.getElementById("feedback-send").addEventListener("click", () => submitSatisfaction(false));

document.getElementById("input-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = document.getElementById("text-input");
  const text = input.value.trim();
  if (!text) { showError("先说点什么吧"); return; }
  input.value = "";
  addBubble("user", text);
  setEmotion("thinking");
  try {
    const data = await api("POST", "/api/input", { text });
    const result = data.result;
    lastMemoryId = result.memory_id;
    addBubble("bot", result.reply_text || "（小 S 沉默了一下）", result);
    renderRoute(result.trace);
    driveEmotion(result);
    const action = result.action;
    if (action) {
      playAction(action, () => showSatisfaction(result.memory_id));
    } else {
      showSatisfaction(result.memory_id);
      setEmotion("idle");
    }
    speak(result.reply_text);
    refreshState();
  } catch (err) {
    setEmotion("sad");
  }
});

/* ---- 记忆区 ---- */

function memoryCard(memory) {
  const div = document.createElement("div");
  div.className = "memory-card";
  const actionNameText = memory.action ? memory.action.label || memory.action.name : "无动作";
  const satisfaction = memory.satisfaction === 1 ? "满意" : memory.satisfaction === 0 ? "不满意" : "未评价";
  div.innerHTML =
    `<div class="title">${memory.title} <span class="meta">#${memory.id}</span></div>` +
    `<div class="fields">回复：${memory.reply_text || "—"} · 动作：${actionNameText} · ` +
    `命中 ${memory.hit_count} 次 · ${satisfaction} ` +
    `${memory.need_agent ? '<span class="need-agent">需 agent</span>' : ""}</div>`;
  return div;
}

async function searchMemories(event) {
  event.preventDefault();
  const q = document.getElementById("search-input").value.trim();
  if (!q) { showError("输入搜索词"); return; }
  const data = await api("GET", "/api/memory/search?q=" + encodeURIComponent(q));
  renderMemoryList(data.memories, `搜索“${q}”共 ${data.memories.length} 条`);
}

document.getElementById("search-form").addEventListener("submit", (e) => searchMemories(e).catch(() => {}));

function renderMemoryList(memories, heading) {
  const box = document.getElementById("memory-results");
  box.innerHTML = `<h3>${heading}</h3>`;
  if (!memories.length) box.innerHTML += "<div>（没有找到）</div>";
  memories.forEach((m) => box.appendChild(memoryCard(m)));
}

async function openNode(path) {
  const data = await api("GET", "/api/memory/node?path=" + encodeURIComponent(path));
  renderMemoryList(data.memories, `节点 ${path} 下的记忆`);
}

function renderTree(node, container) {
  (node.children || []).forEach((child) => {
    const row = document.createElement("div");
    row.className = "tree-node";
    row.textContent = `${child.path || "（根）"}（${child.memory_count}）`;
    row.addEventListener("click", () => openNode(child.path).catch(() => {}));
    container.appendChild(row);
    renderTree(child, container);
  });
}

async function refreshMemoryTree() {
  const data = await api("GET", "/api/memory/tree");
  const box = document.getElementById("memory-tree");
  box.innerHTML = "<h3>索引树</h3>";
  renderTree(data.tree, box);
}

/* ---- Agent 区 ---- */

document.getElementById("organize-btn").addEventListener("click", async () => {
  setEmotion("thinking");
  try {
    const data = await api("POST", "/api/agent/organize");
    const box = document.getElementById("organize-result");
    box.innerHTML = `<div>${data.summary || "整理完成"}</div>`;
    (data.changes || []).forEach((change) => {
      const item = document.createElement("div");
      item.className = "change-item";
      item.textContent = `· ${change.op} → ${change.target}`;
      box.appendChild(item);
    });
    setEmotion("idle");
    refreshState();
    refreshAgentJobs();
  } catch (err) { setEmotion("idle"); }
});

async function refreshAgentJobs() {
  const data = await api("GET", "/api/agent/jobs?limit=20");
  const box = document.getElementById("agent-jobs");
  box.innerHTML = "";
  (data.jobs || []).forEach((job) => {
    const row = document.createElement("div");
    row.className = "job-row";
    row.innerHTML = `<span class="${job.status}">${job.status}</span> ${job.trigger} · ${job.ts || ""} · ${job.summary || ""}`;
    box.appendChild(row);
  });
  if (!(data.jobs || []).length) box.textContent = "（还没有任务）";
}

/* ---- 状态条 + 空闲整理 tick ---- */

async function refreshState() {
  const data = await api("GET", "/api/state");
  const online = data.laya && data.laya.ok;
  document.getElementById("laya-dot").className = "dot " + (online ? "online" : "offline");
  document.getElementById("laya-label").textContent = online ? "Laya 在线" : "Laya 离线";
  document.getElementById("mem-count").textContent = "记忆 " + data.counts.memories + " 条";
}

setInterval(() => { api("POST", "/api/idle/tick").then(refreshState).catch(() => {}); }, 60000);

/* ---- 启动 ---- */

refreshState().catch(() => {});
refreshMemoryTree().catch(() => {});
refreshAgentJobs().catch(() => {});
setEmotion("idle");
