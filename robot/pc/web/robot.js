/* 小 S 控制台前端（设计 §9 / §9.1，0013/0014 重构）—— 原生 JS，无框架、无 CDN。
 *
 * 两个采样器，语义与 Python 端逐条对齐：
 *   sampleAction()     ↔ robot/pc/action_model.sample（关节/履带，0010）
 *   sampleExpression() ↔ robot/pc/expression_model.sample（表情/眼睛，0012a）
 * 单 rAF 主循环同时驱动动作播放、表情播放（ttl_ms）、待机自然行为
 * （3~6s 随机眨眼、偶尔看别处）与说话时的眼睛节奏（0017 去嘴，说话改用眼睛反馈）。
 */
"use strict";

/* ================= 动作模型（与 action_model.sample 一致） ================= */

const JOINTS = ["left_arm_abduct", "left_arm_lift", "right_arm_abduct", "right_arm_lift", "head_lift"];
const TRACK_KEYS = ["linear", "turn"];
const JOINT_NEUTRAL = 90;
const TRACK_NEUTRAL = 0;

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
  if (!frames.length) return null;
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

/* ============ 表情模型（与 expression_model.sample 一致，0012a） ============ */

const EYE_SHAPES = ["round", "arc_up", "arc_down", "line", "star", "heart"];
const DEFAULT_COLOR = "#7CE0FF";
const EXPR_DEFAULTS = {
  openness: 0.75, width: 1.0, squint: 0.0, pupil_x: 0.0, pupil_y: 0.0,
  shape: "round", curve: 0.0, open: 0.1,
};

function isNum(v) { return typeof v === "number" && Number.isFinite(v); }
function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }
function posInt(v) { return Number.isInteger(v) && v > 0 ? v : null; }

function baseParams(expr) {
  const p = { ...EXPR_DEFAULTS };
  const eyes = expr && typeof expr === "object" ? expr.eyes : null;
  const mouth = expr && typeof expr === "object" ? expr.mouth : null;
  if (eyes && typeof eyes === "object") {
    for (const k of ["openness", "width", "squint", "pupil_x", "pupil_y"]) if (isNum(eyes[k])) p[k] = eyes[k];
    if (EYE_SHAPES.includes(eyes.shape)) p.shape = eyes.shape;
  }
  if (mouth && typeof mouth === "object") {
    for (const k of ["curve", "open"]) if (isNum(mouth[k])) p[k] = mouth[k];
  }
  return p;
}

function animPhase(tMs, periodMs) {
  const period = posInt(periodMs);
  return period === null ? null : ((tMs % period) / period) % 1;
}

function sampleExpression(expr, tMs) {
  expr = expr && typeof expr === "object" ? expr : {};
  const p = baseParams(expr);
  const color = /^#[0-9a-fA-F]{6}$/.test(expr.color) ? expr.color : DEFAULT_COLOR;
  const anim = expr.animation && typeof expr.animation === "object" ? expr.animation : {};
  const type = anim.type;
  const amplitude = isNum(anim.amplitude) ? clamp(anim.amplitude, 0, 1) : 0.15;
  const phase = animPhase(tMs, anim.period_ms);

  if (type === "blink") {
    const blinkMs = posInt(anim.blink_ms) || 3200;
    if (((tMs % blinkMs) / blinkMs) >= 0.88) p.openness = Math.min(p.openness, 0.05);
  } else if (type === "bounce" && phase !== null) {
    p.pupil_y = clamp(p.pupil_y + amplitude * Math.sin(2 * Math.PI * phase), -1, 1);
  } else if (type === "shake" && phase !== null) {
    p.pupil_x = clamp(p.pupil_x + amplitude * Math.sin(2 * Math.PI * phase), -1, 1);
  } else if (type === "pulse" && phase !== null) {
    p.openness = clamp(p.openness + amplitude * 0.5 * Math.sin(2 * Math.PI * phase), 0, 1);
  } else if (type === "look_around") {
    const period = posInt(anim.period_ms) || 1600;
    const dir = Math.floor(((tMs % period) / period) * 4) % 4;
    const dxdy = [[1, 0], [0, -1], [-1, 0], [0, 1]][dir];
    p.pupil_x = clamp(dxdy[0] * amplitude, -1, 1);
    p.pupil_y = clamp(dxdy[1] * amplitude, -1, 1);
  } else if (type === "sleepy") {
    const period = posInt(anim.period_ms) || 3000;
    const blinkMs = posInt(anim.blink_ms) || 3200;
    p.pupil_y = clamp(p.pupil_y + amplitude * ((tMs % period) / period), -1, 1);
    if (((tMs % blinkMs) / blinkMs) >= 0.92) p.openness = Math.min(p.openness, 0.05);
  } else if (type === "spin" && phase !== null) {
    p.curve = clamp(p.curve + amplitude * Math.sin(2 * Math.PI * phase), -1, 1);
  }
  return {
    eyes: { openness: p.openness, width: p.width, squint: p.squint, pupil_x: p.pupil_x, pupil_y: p.pupil_y, shape: p.shape },
    mouth: { curve: p.curve, open: p.open },
    color,
  };
}

/* 兜底表情（与 expression_model 内置库同名同值；package.expression 缺失时按关键词挑） */
const EXPRESSION_FALLBACKS = {
  neutral: { name: "neutral", label: "平静", eyes: { openness: 0.75, width: 1.0, squint: 0.0, shape: "round" }, mouth: { curve: 0.05, open: 0.1 }, color: "#7CE0FF", animation: { type: "blink", period_ms: 4000, blink_ms: 3600 }, ttl_ms: 3000 },
  happy: { name: "happy", label: "开心", eyes: { openness: 0.65, width: 1.0, squint: 0.35, shape: "arc_up" }, mouth: { curve: 0.9, open: 0.2 }, color: "#7CE0FF", animation: { type: "bounce", period_ms: 900, amplitude: 0.15, blink_ms: 3200 }, ttl_ms: 2500 },
  sad: { name: "sad", label: "难过", eyes: { openness: 0.45, width: 0.9, squint: -0.2, pupil_y: -0.3, shape: "arc_down" }, mouth: { curve: -0.7, open: 0.1 }, color: "#7CB8FF", animation: { type: "blink", period_ms: 4000, blink_ms: 3600 }, ttl_ms: 3000 },
  angry: { name: "angry", label: "生气", eyes: { openness: 0.6, width: 1.0, squint: -0.6, pupil_y: 0.15, shape: "line" }, mouth: { curve: -0.8, open: 0.15 }, color: "#FF6B6B", animation: { type: "shake", period_ms: 500, amplitude: 0.2, blink_ms: 3200 }, ttl_ms: 2500 },
  surprised: { name: "surprised", label: "惊讶", eyes: { openness: 0.98, width: 1.0, shape: "round" }, mouth: { curve: 0.1, open: 0.8 }, color: "#FFE066", animation: { type: "blink", period_ms: 4000, blink_ms: 3600 }, ttl_ms: 1500 },
  sleepy: { name: "sleepy", label: "犯困", eyes: { openness: 0.15, width: 0.9, shape: "line" }, mouth: { curve: 0.0, open: 0.05 }, color: "#A0B8C8", animation: { type: "sleepy", period_ms: 3000, amplitude: 0.1, blink_ms: 4000 }, ttl_ms: 4000 },
  tired: { name: "tired", label: "疲惫", eyes: { openness: 0.35, width: 0.9, squint: 0.2, shape: "round" }, mouth: { curve: -0.1, open: 0.1 }, color: "#9FB8C8", animation: { type: "blink", period_ms: 2500, blink_ms: 2200 }, ttl_ms: 3500 },
  love: { name: "love", label: "喜欢", eyes: { openness: 0.7, width: 1.0, shape: "heart" }, mouth: { curve: 0.7, open: 0.2 }, color: "#FF7D9C", animation: { type: "pulse", period_ms: 800, amplitude: 0.15, blink_ms: 3200 }, ttl_ms: 3000 },
  thinking: { name: "thinking", label: "思考中", eyes: { openness: 0.55, width: 1.0, pupil_x: 0.4, pupil_y: -0.2, shape: "round" }, mouth: { curve: 0.0, open: 0.05 }, color: "#7CE0FF", animation: { type: "look_around", period_ms: 1600, amplitude: 0.35, blink_ms: 3200 }, ttl_ms: 3500 },
  laugh: { name: "laugh", label: "大笑", eyes: { openness: 0.5, width: 1.0, squint: 0.45, shape: "arc_up" }, mouth: { curve: 0.95, open: 0.7 }, color: "#7CE0FF", animation: { type: "bounce", period_ms: 450, amplitude: 0.2, blink_ms: 3200 }, ttl_ms: 2000 },
};

const EXPRESSION_KEYWORDS = [
  [/开心|高兴|太好了|好呀|好耶/, "happy"],
  [/难过|伤心|沮丧|呜/, "sad"],
  [/生气|愤怒|哼/, "angry"],
  [/惊讶|震惊|哇/, "surprised"],
  [/困|瞌睡|累/, "sleepy"],
  [/爱你|喜欢|爱心/, "love"],
  [/想想|思考|琢磨|让我看/, "thinking"],
  [/哈哈|大笑|笑死/, "laugh"],
];

function pickExpressionName(text) {
  const t = String(text || "");
  for (const [pattern, name] of EXPRESSION_KEYWORDS) if (pattern.test(t)) return name;
  return "neutral";
}

/* ================= API 访问（错误不静默） ================= */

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

/* ================= 眼睛屏渲染（完全由 expression spec 驱动，0017 起纯眼睛脸） ================= */

const EYE_BALL_RX = 22;   // 0014 放大 ~40%；0025 再放大 ~1.22× 并下移居中（去嘴后脸部留白）
const EYE_BALL_RY = 31;
const PUPIL_REACH = 11;

const EYE_SHAPE_PATHS = {
  arc_up: "M -21 11 Q 0 -15 21 11",
  arc_down: "M -21 -7.5 Q 0 17.5 21 -7.5",
  line: "M -21 0 L 21 0",
  star: "M0,-26.2 L7.6,-10.6 25,-9.8 11.6,2.5 15.8,20.4 0,10.4 -15.8,20.4 -11.6,2.5 -25,-9.8 -7.6,-10.6 Z",
  heart: "M 0 18.8 C -23.8 3.1 -20 -20 -6.2 -20 C -1.6 -20 0 -15.6 0 -13.8 C 0 -15.6 1.6 -20 6.2 -20 C 20 -20 23.8 3.1 0 18.8 Z",
};

function renderEye(side, eyes, color) {
  const inner = document.getElementById(`eye-${side}-inner`);
  const ball = inner.querySelector(".eye-ball");
  const pupil = inner.querySelector(".eye-pupil");
  const shape = EYE_SHAPES.includes(eyes.shape) ? eyes.shape : "round";
  const width = Math.max(0.35, eyes.width);
  const openness = clamp(eyes.openness, 0.05, 1);

  if (shape === "round") {
    // 0026：切回圆眼时必须隐藏残留的表形路径——否则上一个表情（如 arc_up）的
    // 弧线会一直叠画在眼球上，看起来像一道与眼睛重叠的"眉毛/眼睑"环。
    const leftover = inner.querySelector("path.eye-shape");
    if (leftover) leftover.setAttribute("opacity", "0");
    ball.setAttribute("rx", (EYE_BALL_RX * width).toFixed(2));
    ball.setAttribute("ry", (EYE_BALL_RY * openness).toFixed(2));
    ball.setAttribute("fill", color);
    ball.setAttribute("opacity", "1");
    const showPupil = eyes.openness > 0.25;
    pupil.setAttribute("opacity", showPupil ? "1" : "0");
    pupil.setAttribute("transform", `translate(${(eyes.pupil_x * PUPIL_REACH).toFixed(2)} ${(eyes.pupil_y * PUPIL_REACH).toFixed(2)})`);
  } else {
    ball.setAttribute("opacity", "0");
    pupil.setAttribute("opacity", "0");
    let path = inner.querySelector("path.eye-shape");
    if (!path) {
      path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("class", "eye-shape");
      path.setAttribute("stroke-width", "7");
      path.setAttribute("stroke-linecap", "round");
      inner.appendChild(path);
    }
    path.setAttribute("opacity", "1");
    path.setAttribute("d", EYE_SHAPE_PATHS[shape]);
    const filled = shape === "star" || shape === "heart";
    path.setAttribute("fill", filled ? color : "none");
    path.setAttribute("stroke", color);
    path.setAttribute("transform", `scale(${width.toFixed(2)} ${Math.max(0.35, openness).toFixed(2)})`);
  }
  // squint：左右眼镜像内倾（angry 为负 → 眉心压）
  const tilt = (eyes.squint * 16) * (side === "left" ? 1 : -1);
  inner.setAttribute("transform", `rotate(${tilt.toFixed(1)})`);
}

function renderExpression(state) {
  const color = /^#[0-9a-fA-F]{6}$/.test(state.color) ? state.color : DEFAULT_COLOR;
  renderEye("left", state.eyes, color);
  renderEye("right", state.eyes, color);
  // 0017 去嘴：state.mouth 仍随 spec 返回（与 Python 端对齐）但不再渲染
  document.getElementById("chest-light").setAttribute("fill", color);
  document.getElementById("screen-glow").setAttribute("stroke", color + "30");
}

/* ================= 动作渲染（双手/履带/头/骨架调试） ================= */

const bodyGroup = document.getElementById("body");
const headGroup = document.getElementById("head");
const skeletonToggle = document.getElementById("skeleton-toggle");
const skeletonOverlay = document.getElementById("skeleton-overlay");
const trackOffsets = { left: 0, right: 0 };

function buildTrackRibs(id, x1, x2) {
  const group = document.getElementById(id);
    for (let y = 460; y <= 604; y += 16) {
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", String(x1));
    line.setAttribute("x2", String(x2));
    line.setAttribute("y1", String(y));
    line.setAttribute("y2", String(y));
    line.setAttribute("stroke", "#8296ad");
    line.setAttribute("stroke-width", "4");
    group.appendChild(line);
  }
}

function setGripper(side, lift) {
  // 夹爪开合由 lift 关节驱动：抬臂越高张得越开（wave 挥手 / 开心时可见）
  const d = (0.25 + Math.abs(lift - 90) / 90 * 0.75) * 5;
  document.getElementById(`hand-${side}-finger-a`).setAttribute("transform", `translate(${(-d).toFixed(2)} 0)`);
  document.getElementById(`hand-${side}-finger-b`).setAttribute("transform", `translate(${d.toFixed(2)} 0)`);
}

function updateSkeleton(j) {
  const rows = [
    ["dbg-left-abduct", "L-外展", j.left_arm_abduct],
    ["dbg-left-lift", "L-升降", j.left_arm_lift],
    ["dbg-right-abduct", "R-外展", j.right_arm_abduct],
    ["dbg-right-lift", "R-升降", j.right_arm_lift],
    ["dbg-head", "头", j.head_lift],
  ];
  for (const [id, label, value] of rows) {
    document.getElementById(id).textContent = `${label}: ${Math.round(value)}°`;
  }
}

function applyState(state) {
  const j = state.joints;
  // 外展：绕肩向两侧张开（含 10° 外倾的常驻角，双臂始终贴着机身两侧可见）
  const leftAbduct = -((90 - j.left_arm_abduct) * 0.5 + 10);
  const rightAbduct = (90 - j.right_arm_abduct) * 0.5 + 10;
  // 升降：绕肘上下摆
  const leftLift = (j.left_arm_lift - 90) * 0.6;
  const rightLift = (90 - j.right_arm_lift) * 0.6;
  document.getElementById("arm-left").setAttribute("transform", `rotate(${leftAbduct.toFixed(2)} 78 310)`);
  document.getElementById("arm-right").setAttribute("transform", `rotate(${rightAbduct.toFixed(2)} 242 310)`);
  document.getElementById("forearm-left").setAttribute("transform", `rotate(${leftLift.toFixed(2)} 78 388)`);
  document.getElementById("forearm-right").setAttribute("transform", `rotate(${rightLift.toFixed(2)} 242 388)`);
  setGripper("left", j.left_arm_lift);
  setGripper("right", j.right_arm_lift);
  // 头：绕颈关节抬起
  headGroup.setAttribute("transform", `rotate(${((90 - j.head_lift) * 0.25).toFixed(2)} 160 252)`);

  const tracks = state.tracks;
  trackOffsets.left -= (tracks.linear * 3.2 + tracks.turn * 1.6);
  trackOffsets.right -= (tracks.linear * 3.2 - tracks.turn * 1.6);
  document.getElementById("track-left-ribs").setAttribute("transform", `translate(0 ${(trackOffsets.left % 16).toFixed(2)})`);
  document.getElementById("track-right-ribs").setAttribute("transform", `translate(0 ${(trackOffsets.right % 16).toFixed(2)})`);
  bodyGroup.setAttribute("transform", `rotate(${(tracks.turn * 3).toFixed(2)} 160 600) translate(${(tracks.linear * 2).toFixed(2)} 0)`);

  if (skeletonToggle.checked) {
    skeletonOverlay.hidden = false;
    updateSkeleton(j);
  } else {
    skeletonOverlay.hidden = true;
  }
}

buildTrackRibs("track-left-ribs", 54, 130);
buildTrackRibs("track-right-ribs", 210, 286);

/* ================= 主循环：动作播放 + 表情播放 + 待机行为 ================= */

const actionHud = document.getElementById("action-hud");
const actionName = document.getElementById("action-name");
const progressFill = document.getElementById("progress-fill");
const playback = { spec: null, start: 0, playing: false, onDone: null };
const expressionState = { spec: null, start: 0, until: 0 };
const idleBehavior = {
  nextBlink: performance.now() + 1500 + Math.random() * 3000,
  blinkUntil: 0,
  nextLook: performance.now() + 4000 + Math.random() * 4000,
  lookUntil: 0,
  dir: [0, 0],
};
let speaking = false;   // 0017 去嘴：原 mouthOscillating，说话反馈改由眼睛承担

function showActionHud(spec) {
  actionHud.hidden = false;
  actionName.textContent = "动作：" + (spec.label || spec.name || "未命名");
  document.getElementById("current-action").textContent = "动作：" + (spec.label || spec.name || "未命名");
}

function playAction(spec, onDone) {
  if (!spec || !Array.isArray(spec.keyframes) || !spec.keyframes.length) {
    if (typeof onDone === "function") onDone();
    return;
  }
  playback.spec = spec;
  playback.start = performance.now();
  playback.playing = true;
  playback.onDone = typeof onDone === "function" ? onDone : null;
  showActionHud(spec);
}

function playExpression(spec) {
  const ttl = spec && Number.isInteger(spec.ttl_ms) && spec.ttl_ms > 0 ? spec.ttl_ms : 2500;
  expressionState.spec = spec && typeof spec === "object" ? spec : EXPRESSION_FALLBACKS.neutral;
  expressionState.start = performance.now();
  expressionState.until = expressionState.start + ttl;
  document.getElementById("current-expression").textContent = "表情：" + (expressionState.spec.label || expressionState.spec.name || "?");
}

function loop(now) {
  // 1) 动作
  if (playback.playing && playback.spec) {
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
      if (done) done();
    }
  }
  // 2) 表情：ttl 内播 spec，播完回待机自然行为
  if (expressionState.spec && now >= expressionState.until) {
    expressionState.spec = null;
    document.getElementById("current-expression").textContent = "表情：待机";
  }
  const exprSpec = expressionState.spec || EXPRESSION_FALLBACKS.neutral;
  const exprSample = sampleExpression(exprSpec, now);
  if (!expressionState.spec) {
    // 待机自然行为：随机眨眼（3~6s）+ 偶尔看向别处
    if (now >= idleBehavior.nextBlink) {
      idleBehavior.blinkUntil = now + 140;
      idleBehavior.nextBlink = now + 3000 + Math.random() * 3000;
    }
    if (now < idleBehavior.blinkUntil) exprSample.eyes.openness = Math.min(exprSample.eyes.openness, 0.05);
    if (now >= idleBehavior.nextLook) {
      idleBehavior.lookUntil = now + 500 + Math.random() * 400;
      idleBehavior.dir = [Math.random() * 0.7 - 0.35, Math.random() * 0.4 - 0.2];
      idleBehavior.nextLook = now + 5000 + Math.random() * 6000;
    }
    if (now < idleBehavior.lookUntil) {
      exprSample.eyes.pupil_x = clamp(exprSample.eyes.pupil_x + idleBehavior.dir[0], -1, 1);
      exprSample.eyes.pupil_y = clamp(exprSample.eyes.pupil_y + idleBehavior.dir[1], -1, 1);
    }
  }
  // 3) 说话反馈（去嘴后改用眼睛）：睁开度随说话节奏轻微缩放 + 瞳孔微动，
  //    与待机的偶发眨眼/看别处明显不同
  if (speaking) {
    const talk = Math.sin(now / 70);
    exprSample.eyes.openness = clamp(exprSample.eyes.openness * (0.88 + 0.14 * talk), 0.05, 1);
    exprSample.eyes.pupil_x = clamp(exprSample.eyes.pupil_x + 0.08 * Math.sin(now / 140), -1, 1);
  }
  renderExpression(exprSample);
  requestAnimationFrame(loop);
}
requestAnimationFrame(loop);

/* ================= 语音（浏览器 speechSynthesis） ================= */

const voiceToggle = document.getElementById("voice-on");

function speak(text, hooks) {
  // 0026：hooks = { onstart, onend, unavailable }——动作文字随语音显示用；
  // 语音关闭/不可用时立即回调 unavailable，由调用方决定兜底展示。
  if (!voiceToggle.checked || !("speechSynthesis" in window) || !text) {
    if (hooks && typeof hooks.unavailable === "function") hooks.unavailable();
    return;
  }
  try {
    speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = "zh-CN";
    utterance.onstart = () => {
      speaking = true;
      if (hooks && typeof hooks.onstart === "function") hooks.onstart();
    };
    utterance.onend = () => {
      speaking = false;
      if (hooks && typeof hooks.onend === "function") hooks.onend();
    };
    utterance.onerror = () => {
      speaking = false;
      if (hooks && typeof hooks.onend === "function") hooks.onend();
    };
    speechSynthesis.speak(utterance);
  } catch (err) {
    showError("语音朗读失败：" + err.message);
    if (hooks && typeof hooks.onend === "function") hooks.onend();
  }
}

/* ================= 对话区 ================= */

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

/* 0026：往最近一条机器人气泡里加动作小标签（随语音/动作播放淡入淡出） */
function addActionTag(label) {
  const last = historyBox.querySelector(".bubble.bot:last-of-type");
  if (!last) return null;
  const tag = document.createElement("span");
  tag.className = "action-tag";
  tag.textContent = "（动作：" + label + "）";
  const meta = last.querySelector(".meta");
  if (meta) last.insertBefore(tag, meta);
  else last.appendChild(tag);
  return tag;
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
      playExpression(EXPRESSION_FALLBACKS.happy);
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
  playExpression({ ...EXPRESSION_FALLBACKS.thinking, ttl_ms: 60000 });  // 等待回复期间
  try {
    const data = await api("POST", "/api/input", { text });
    const result = data.result;
    lastMemoryId = result.memory_id;
    addBubble("bot", result.reply_text || "（小 S 沉默了一下）", result);
    renderRoute(result.trace);
    const packaged = result.package && result.package.expression ? result.package.expression : null;
    const exprSpec = packaged || EXPRESSION_FALLBACKS[pickExpressionName(result.reply_text)];
    playExpression(exprSpec);
    // 0026：动作文字随语音一起展示——TTS 开始显示、结束淡出；
    // 语音关闭时在动作播放期间显示（播完隐藏）
    const action = result.action;
    let actionTag = null;
    if (action) {
      actionTag = addActionTag(action.label || action.name || "未命名");
      playAction(action, () => {
        if (actionTag) actionTag.classList.remove("show");
        showSatisfaction(result.memory_id);
      });
    } else {
      showSatisfaction(result.memory_id);
    }
    speak(result.reply_text, {
      onstart: () => { if (actionTag) actionTag.classList.add("show"); },
      onend: () => { if (actionTag) actionTag.classList.remove("show"); },
      unavailable: () => { if (actionTag) actionTag.classList.add("show"); },
    });
    refreshState();
  } catch (err) {
    playExpression(EXPRESSION_FALLBACKS.sad);
  }
});

/* ================= 记忆区 ================= */

function memoryCard(memory) {
  const div = document.createElement("div");
  div.className = "memory-card";
  const actionText = memory.action ? memory.action.label || memory.action.name : "无动作";
  const exprText = memory.expression ? memory.expression.label || memory.expression.name : "无表情";
  const satisfaction = memory.satisfaction === 1 ? "满意" : memory.satisfaction === 0 ? "不满意" : "未评价";
  div.innerHTML =
    `<div class="title">${memory.title} <span class="meta">#${memory.id}</span></div>` +
    `<div class="fields">回复：${memory.reply_text || "—"} · 动作：${actionText} · 表情：${exprText} · ` +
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

/* ================= Agent 区 ================= */

document.getElementById("organize-btn").addEventListener("click", async () => {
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
    refreshState();
    refreshAgentJobs();
  } catch (err) { /* showError 已提示 */ }
});

async function refreshAgentJobs() {
  const data = await api("GET", "/api/agent/jobs?limit=20");
  const box = document.getElementById("agent-jobs");
  box.innerHTML = "";
  (data.jobs || []).forEach((job) => {
    const row = document.createElement("div");
    row.className = "job-row";
    const summary = String(job.summary || "");
    row.innerHTML = `<span class="${job.status}">${job.status}</span> ${job.trigger} · ${job.ts || ""} · ` +
      (summary.length > 60 ? summary.slice(0, 60) + "…" : summary);
    box.appendChild(row);
  });
  if (!(data.jobs || []).length) box.textContent = "（还没有任务）";
}

/* ================= 设置抽屉（0013） ================= */

const SETTINGS_SCHEMA = [
  ["asr", [["provider", "文本"], ["base_url", "地址"], ["api_key", "密钥"], ["model", "模型"], ["language", "文本"]]],
  ["tts", [["provider", "文本"], ["base_url", "地址"], ["api_key", "密钥"], ["model", "模型"], ["voice", "文本"]]],
  ["llm", [["base_url", "地址"], ["api_key", "密钥"], ["model", "模型"], ["temperature", "数字"], ["thinking", "文本"]]],
  ["agent", [["base_url", "地址"], ["api_key", "密钥"], ["model", "模型"], ["thinking", "文本"],
             ["idle_interval_sec", "数字", "空闲整理的触发间隔（秒）；最短 60 秒，低于会被自动夹到 60"]]],
  ["laya", [["base_url", "地址"], ["enabled", "开关"]]],
];
const settingsDrawer = document.getElementById("settings-drawer");
const settingsForm = document.getElementById("settings-form");

async function openSettings() {
  settingsDrawer.hidden = false;
  try {
    const data = await api("GET", "/api/config");
    const cfg = data.config || {};
    settingsForm.innerHTML = "";
    SETTINGS_SCHEMA.forEach(([group, fields]) => {
      const box = document.createElement("fieldset");
      box.className = "settings-group";
      const legend = document.createElement("legend");
      legend.textContent = group.toUpperCase();
      box.appendChild(legend);
      fields.forEach(([field, kind, hint]) => {
        const row = document.createElement("div");
        row.className = "settings-row";
        const label = document.createElement("label");
        label.textContent = field;
        const input = document.createElement("input");
        input.dataset.group = group;
        input.dataset.field = field;
        input.dataset.kind = kind;
        const value = cfg[group] ? cfg[group][field] : undefined;
        if (kind === "开关") {
          input.type = "checkbox";
          input.checked = value === true;
        } else {
          input.type = kind === "密钥" ? "password" : kind === "数字" ? "number" : "text";
          input.value = value === undefined || value === null ? "" : String(value);
          if (kind === "密钥") input.placeholder = "保持打码值＝不修改";
        }
        row.append(label, input);
        box.appendChild(row);
        // 0021 (R6)：字段灰字提示（复用 drawer-hint 样式，不改 style.css）
        if (hint) {
          const hintLine = document.createElement("div");
          hintLine.className = "drawer-hint";
          hintLine.textContent = hint;
          box.appendChild(hintLine);
        }
      });
      settingsForm.appendChild(box);
    });
    document.getElementById("settings-result").innerHTML = "";
  } catch (err) { settingsDrawer.hidden = true; }
}

async function saveSettings() {
  const body = {};
  settingsForm.querySelectorAll("input").forEach((input) => {
    const group = input.dataset.group;
    const field = input.dataset.field;
    body[group] = body[group] || {};
    if (input.dataset.kind === "开关") {
      body[group][field] = input.checked;
      return;
    }
    const value = input.value.trim();
    if (value !== "") body[group][field] = input.dataset.kind === "数字" ? Number(value) : value;
  });
  // 0021 (R6)：低于 60 秒前端先提示（后端也会夹取）
  const idleSec = body.agent ? body.agent.idle_interval_sec : undefined;
  const preWarn = typeof idleSec === "number" && idleSec < 60
    ? '<div class="warn">空闲整理间隔低于 60 秒，后端会自动按 60 秒保存。</div>'
    : "";
  try {
    const data = await api("POST", "/api/config", body);
    const box = document.getElementById("settings-result");
    box.innerHTML = preWarn +
      `<div>已更新：${data.updated.length ? data.updated.join("、") : "（无变化）"}</div>` +
      (data.restart_required ? '<div class="warn">⚠ 含密钥改动，需要重启进程生效。</div>' : "");
  } catch (err) { /* showError 已提示 */ }
}

document.getElementById("settings-btn").addEventListener("click", () => openSettings().catch(() => {}));
document.getElementById("settings-close").addEventListener("click", () => { settingsDrawer.hidden = true; });
document.getElementById("settings-save").addEventListener("click", () => saveSettings().catch(() => {}));

/* ================= 状态条 + 对话历史 + 空闲整理 tick ================= */

async function refreshState() {
  const data = await api("GET", "/api/state");
  const online = data.laya && data.laya.ok;
  document.getElementById("laya-dot").className = "dot " + (online ? "online" : "offline");
  document.getElementById("laya-label").textContent = online ? "Laya 在线" : "Laya 离线";
  document.getElementById("mem-count").textContent = "记忆 " + data.counts.memories + " 条";
}

async function loadConversationHistory() {
  const data = await api("GET", "/api/conversation?limit=20");
  (data.turns || []).forEach((turn) => {
    addBubble(turn.role === "user" ? "user" : "bot", turn.text);
  });
}

setInterval(() => { api("POST", "/api/idle/tick").then(refreshState).catch(() => {}); }, 60000);

/* ================= 0040 回复优先：延迟动作轮询 ================= */

/* MISS 时先秒回、agent 在后台补动作；补发的动作经 /api/pending_actions 拉取：
 * 有内容即播放（复用现有动作链路）、在对话区追加一条动作气泡、更新表情。
 * 轮询失败静默——后台轮询不该弹错误框打扰用户。 */
async function pollPendingActions() {
  let data;
  try {
    data = await api("GET", "/api/pending_actions", undefined, { silent: true });
  } catch (err) {
    return;
  }
  (data.actions || []).forEach((item) => {
    if (item.expression) playExpression(item.expression);
    if (item.action) {
      const label = item.action.label || item.action.name || "未命名";
      addBubble("bot", "（动作：" + label + "）");
      playAction(item.action);
    }
  });
}
setInterval(() => { pollPendingActions(); }, 2000);

/* ================= 启动 ================= */

/* 0026：启动自检——关键动画/交互元素缺失时 console.warn 列出缺哪个 id，不静默失败 */
(function verifyCriticalElements() {
  const critical = [
    "body", "head", "arm-left", "arm-right", "forearm-left", "forearm-right",
    "hand-left-finger-a", "hand-left-finger-b", "hand-right-finger-a", "hand-right-finger-b",
    "track-left-ribs", "track-right-ribs", "eye-left-inner", "eye-right-inner",
    "chest-light", "screen-glow", "action-hud", "action-name", "progress-fill",
    "current-action", "current-expression", "history", "input-form", "text-input",
  ];
  const missing = critical.filter((id) => document.getElementById(id) === null);
  if (missing.length) {
    console.warn("[小S] 页面缺少关键元素，动作/表情动画可能不工作：", missing.join(", "));
  }
})();

refreshState().catch(() => {});
loadConversationHistory().catch(() => {});
refreshMemoryTree().catch(() => {});
refreshAgentJobs().catch(() => {});
playExpression(EXPRESSION_FALLBACKS.neutral);
