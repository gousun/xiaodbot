"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const phaseNode = $("device-voice-phase");
  const capabilityNode = $("device-voice-capability");
  const asrButton = $("device-voice-asr");
  const conversationButton = $("device-voice-conversation");
  const speakButton = $("device-voice-speak");
  const stopButton = $("device-voice-stop");
  const volumeSlider = $("device-voice-volume");
  const volumeValue = $("device-voice-volume-value");
  const volumeStatus = $("device-voice-volume-status");
  // Optional control: absent in the current page, guarded everywhere below.
  const sessionNode = $("device-voice-session");
  const endpointStatusNode = $("device-voice-endpoint-status");
  const activePhases = new Set(["recording", "recognizing", "thinking", "synthesizing", "playing"]);
  const state = {
    voice: null, connected: false, supported: false, runtimeAvailable: false,
    manual: false, manualEventActive: false, manualStatusActive: false,
    ota: false, otaEventActive: false,
    otaStatusActive: false, lockActive: false, pollBusy: false,
    requestEpoch: 0, expectedJobId: null, localBusy: false, cancelPending: false,
    statusAvailable: false,
    volumePercent: null, volumeEditing: false, volumePending: 0,
    volumeRequestSeq: 0, volumeDesired: null, volumeSending: false,
    speechSettings: null, settingsSaving: false, settingsLoaded: false,
  };
  const phaseLabels = {
    idle: "待机", recording: "设备录音中", listening: "间隙采样中", recognizing: "语音识别中", thinking: "对话处理中",
      enrolling: "录脸引导中（收音已暂停）", synthesizing: "语音合成中", playing: "设备扬声器播放中", done: "已完成",
    cancelled: "已取消", error: "错误",
  };

  async function readJson(response) {
    let data = null;
    try { data = await response.json(); } catch (_) { /* malformed or empty response */ }
    if (!response.ok || !data || data.ok !== true) {
      throw new Error((data && (data.error || data.message)) || `HTTP ${response.status}`);
    }
    return data;
  }
  async function requestJson(url, options, timeoutMs) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, { ...options, signal: controller.signal });
      return await readJson(response);
    } catch (error) {
      if (error && error.name === "AbortError") throw new Error(`请求超时（${timeoutMs} ms）`);
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }
  async function post(path, body) {
    return requestJson(path, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }, 8000);
  }
  function get(path) {
    return requestJson(path, { cache: "no-store" }, 2500);
  }
  function isBusy() {
    return state.localBusy || state.cancelPending || !!(state.voice && state.voice.busy === true);
  }
  function isLocked() { return state.manual || state.ota; }
  function updateButtons() {
    const ready = state.statusAvailable && state.supported && state.connected && !isLocked() && !isBusy();
    asrButton.disabled = !ready;
    conversationButton.disabled = !ready || !state.runtimeAvailable;
    speakButton.disabled = !ready || !$("device-voice-text").value.trim();
    stopButton.disabled = !isBusy();
    volumeSlider.disabled = !state.statusAvailable || !state.connected || !state.supported || state.ota;
  }
  function renderSettings(data) {
    const speech = data && data.speech && typeof data.speech === "object" ? data.speech : {};
    const conversation = speech.conversation || {};
    const endpointing = speech.endpointing || {};
    const sessionData = data && data.session && typeof data.session === "object" ? data.session : {};
    const session = data.session || {};
    const unbounded = session.unbounded === true || session.mode === "continuous";
    const idleSeconds = Number(session.idle_timeout_ms || 120000)/1000;
    const idleLimit = idleSeconds % 60 === 0 ? `${idleSeconds/60}分钟` : `${idleSeconds}秒`;
    if (session.turn_active === true) {
      sessionNode.textContent = unbounded
        ? "本轮处理中 · 回答后保持连接"
        : "本轮处理中 · 回答后开始续聊计时";
    } else if (session.active === true) {
      if (unbounded) {
        const idle = Math.ceil(Math.max(0,Number(session.idle_remaining_ms || 0))/1000);
        sessionNode.textContent = session.idle_paused
          ? "任务执行中 · 完成后重新计算静默时间"
          : `会话进行中 · 无对话 ${idle} 秒后退出唤醒`;
      } else {
        const remaining = Math.max(0, Number(session.remaining_ms || 0));
        sessionNode.textContent = `会话进行中 · ${Math.ceil(remaining / 1000)} 秒后到期`;
      }
    } else if (conversation.enabled !== false) {
      sessionNode.textContent = unbounded
        ? (session.reason === "idle_timeout" ? `${idleLimit}无对话 · 已退出唤醒` : `连续对话已开启 · 无对话${idleLimit}自动退出唤醒`)
        : `连续对话已开启 · 窗口 ${Math.round(Number(conversation.followup_window_ms || 30000)/1000)} 秒`;
    } else {
      sessionNode.textContent = "连续对话已关闭";
    }
    const endpoint = data.endpoint || {};
    const backend = String(endpoint.backend || endpoint.backend_requested || "unavailable");
    const ready = endpoint.ready === true;
    const degraded = endpoint.degraded === true || (endpoint.ready === false && endpointing.enabled !== false);
    if (endpointing.enabled === false) endpointStatusNode.textContent = "句尾检测：关闭";
    else if (ready && !degraded) endpointStatusNode.textContent = "句尾检测：Silero + Smart Turn 本地就绪";
    else if (backend === "silero_vad" && ready) endpointStatusNode.textContent = "句尾检测：Silero VAD 就绪";
    else if (backend === "silero_vad" || (endpoint.vad_ready && !endpoint.smart_turn_ready)) endpointStatusNode.textContent = "句尾检测：Silero VAD 降级模式（Smart Turn 未就绪）";
    else if (backend === "energy_fallback") endpointStatusNode.textContent = "句尾检测：能量兜底（降级）";
    else endpointStatusNode.textContent = `句尾检测：本地模型不可用，自动句尾未就绪（${endpoint.degraded_reason || "需安装模型"}）`;
    if (state.connected) {
      if (endpointing.enabled !== false && session.device_auto_capture_supported === false) {
        endpointStatusNode.textContent += " \u00b7 \u9700\u66f4\u65b0\u8bbe\u5907\u56fa\u4ef6\u4ee5\u652f\u6301\u81ea\u52a8\u6536\u97f3/\u53e5\u5c3e";
      }
      if (conversation.enabled !== false && session.device_wake_word_supported === false) {
        sessionNode.textContent += " \u00b7 \u5f53\u524d\u56fa\u4ef6\u4e0d\u652f\u6301\u514d\u5524\u9192\u7eed\u804a";
      }
    } else {
      const pendingCapability = " \u00b7 \u8bbe\u5907\u672a\u8fde\u63a5\uff0c\u8fde\u63a5\u540e\u68c0\u6d4b\u80fd\u529b";
      endpointStatusNode.textContent += pendingCapability;
      sessionNode.textContent += pendingCapability;
    }
    state.speechSettings = speech;
    state.settingsLoaded = true;
  }
  async function pollVoiceSettings() {
    try { renderSettings(await get("/api/device/voice/settings")); }
    catch (_) {
      if (!state.settingsLoaded) {
        sessionNode.textContent = "会话设置暂不可用";
        endpointStatusNode.textContent = "句尾状态暂不可用";
      }
    }
  }
  function metricText(value, suffix = "") {
    return typeof value === "number" && Number.isFinite(value) ? `${value}${suffix}` : "—";
  }
  function renderMetrics(voice) {
    const metrics = voice.metrics && typeof voice.metrics === "object" ? voice.metrics : {};
    $("device-voice-streaming").textContent = voice.streaming === true ? "流式音频" : "—";
    $("device-voice-capture-bytes").textContent = metricText(metrics.capture_bytes);
    $("device-voice-capture-chunks").textContent = metricText(metrics.capture_chunks);
    $("device-voice-sent-bytes").textContent = metricText(metrics.sent_audio_bytes);
    $("device-voice-sent-chunks").textContent = metricText(metrics.sent_audio_chunks);
    $("device-voice-first-audio").textContent = metricText(metrics.first_audio_ms, " ms");
    $("device-voice-tts-finished").textContent = metricText(metrics.tts_finished_ms, " ms");
    const upload = $("device-voice-asr-upload");
    if (upload) upload.textContent = metrics.asr_input_streaming === true
      ? `边收边传 · ${metricText(metrics.asr_upload_bytes)} 字节` : "收音后上传";
    const partial = $("device-voice-asr-partial");
    if (partial) partial.textContent = metricText(metrics.asr_first_partial_ms, " ms（从本轮收音起）");
    const asrWait = $("device-voice-asr-wait");
    if (asrWait) asrWait.textContent = metricText(metrics.asr_ms, " ms");
    const replyWait = $("device-voice-reply-wait");
    if (replyWait) replyWait.textContent = metricText(metrics.reply_wait_ms, " ms");
  }
  function renderVoice(voice) {
    state.voice = voice;
    const phase = String(voice.phase || "idle");
    renderMetrics(voice);
    if (!state.volumeEditing && state.volumePending === 0) {
      if (Number.isInteger(voice.volume_percent) && voice.volume_percent >= 0 && voice.volume_percent <= 100) {
        state.volumePercent = voice.volume_percent;
        volumeSlider.value = String(voice.volume_percent);
        volumeValue.textContent = `${voice.volume_percent}%`;
        volumeStatus.textContent = voice.volume_synced === true ? "设备已确认" : "设备音量已读取，等待同步";
      } else if (Number.isInteger(voice.volume_target_percent)) {
        volumeSlider.value = String(voice.volume_target_percent);
        volumeValue.textContent = `${voice.volume_target_percent}%`;
        volumeStatus.textContent = !state.connected
          ? `设备离线，尚未同步（保存值 ${voice.volume_target_percent}%）`
          : !state.supported ? "当前固件不支持设备音量控制"
            : "正在读取设备确认值…";
      } else {
        volumeStatus.textContent = "设备音量尚未确认";
      }
    }
    const modeReason = state.ota ? "固件维护中，语音已锁定" : state.manual ? "手动控制中，语音已锁定" : "";
    if (modeReason) phaseNode.textContent = modeReason;
    else phaseNode.textContent = phaseLabels[phase] || phase;

    if (voice.transcript != null) $("device-voice-transcript").textContent = String(voice.transcript) || "—";
    else if (phase === "recording" || phase === "recognizing") $("device-voice-transcript").textContent = "识别处理中…";
    if (voice.reply != null) $("device-voice-reply").textContent = String(voice.reply) || "—";
    if (voice.error != null) $("device-voice-error").textContent = String(voice.error) || "—";
    else if (["done", "cancelled", "idle"].includes(phase)) $("device-voice-error").textContent = "—";

    if (!state.statusAvailable) capabilityNode.textContent = "设备语音状态服务暂不可用。";
    else if (!state.connected) capabilityNode.textContent = "设备未连接；请先连接设备 WS。";
    else if (!state.supported) capabilityNode.textContent = "当前设备固件不支持设备语音。";
    else if (modeReason) capabilityNode.textContent = `${modeReason}；模式结束后不会恢复旧录音或播报。`;
    else if (!state.runtimeAvailable) capabilityNode.textContent = "ASR 与 TTS 试听可单独使用；对话按钮需完整机器人运行模式。";
    else if (isBusy()) capabilityNode.textContent = `语音任务进行中：${phaseLabels[phase] || phase}。可停止当前任务。`;
    else capabilityNode.textContent = "就绪：设备麦克风录音，设备扬声器播放。";
    updateButtons();
  }
  function updateLockState() {
    const locked = isLocked();
    if (locked && !state.lockActive) {
      state.lockActive = true;
      cancelOnceForLock();
    } else if (!locked) state.lockActive = false;
    updateButtons();
  }
  function cancelOnceForLock() {
    const epoch = ++state.requestEpoch;
    state.expectedJobId = null;
    state.localBusy = false;
    state.cancelPending = true;
    phaseNode.textContent = state.ota ? "固件维护中 · 正在取消语音" : "手动控制中 · 正在取消语音";
    updateButtons();
    post("/api/device/voice/stop", {}).then(() => {
      if (epoch !== state.requestEpoch) return;
      state.cancelPending = false;
      pollStatus();
    }).catch((error) => {
      if (epoch !== state.requestEpoch) return;
      state.cancelPending = false;
      $("device-voice-error").textContent = `取消语音失败：${error.message}`;
      updateButtons();
    });
  }
  async function pollStatus() {
    if (state.pollBusy) return;
    state.pollBusy = true;
    const epoch = state.requestEpoch;
    const volumeSeq = state.volumeRequestSeq;
    try {
      const [voiceData, deviceData] = await Promise.all([
        get("/api/device/voice/status"),
        get("/api/device/status"),
      ]);
      if (epoch !== state.requestEpoch) return;
      pollVoiceSettings();
      state.connected = !!(deviceData.device && deviceData.device.connected === true);
      state.otaStatusActive = deviceData.maintenance?.active === true;
      state.ota = state.otaEventActive || state.otaStatusActive;
      state.manualStatusActive = !!(deviceData.manual && deviceData.manual.enabled === true);
      state.manual = state.manualEventActive || state.manualStatusActive;
      const voice = voiceData.voice || {};
      const statusJobId = voice.job_id == null ? "" : String(voice.job_id);
      state.supported = voice.supported === true;
      state.runtimeAvailable = voice.runtime_available === true;
      state.statusAvailable = true;
      // A stop request may have timed out or returned before cancellation
      // finished. Let the authoritative status release the pending lock.
      if (state.cancelPending && voice.busy === false) state.cancelPending = false;
      if (state.expectedJobId && statusJobId !== state.expectedJobId) {
        updateLockState();
        updateButtons();
        return;
      }
      if (state.expectedJobId && statusJobId === state.expectedJobId && voice.busy === false
          && !activePhases.has(String(voice.phase || "idle"))) {
        state.localBusy = false;
        state.cancelPending = false;
        state.expectedJobId = null;
      }
      updateLockState();
      if (epoch !== state.requestEpoch) return;
      if (volumeSeq !== state.volumeRequestSeq) {
        // This response began before a newer volume request completed. Keep
        // its stale volume fields away from both the slider and cached state.
        state.voice = { ...(state.voice || {}), busy: voice.busy, phase: voice.phase };
        renderMetrics(voice);
        updateButtons();
      } else {
        renderVoice(voice);
      }
    } catch (error) {
      if (epoch !== state.requestEpoch) return;
      state.statusAvailable = false;
      state.connected = false;
      phaseNode.textContent = "状态服务不可用";
      capabilityNode.textContent = `无法读取设备语音状态：${error.message}`;
      updateButtons();
    } finally {
      state.pollBusy = false;
    }
  }
  async function startJob(path, body, initialPhase) {
    if (isLocked() || isBusy() || !state.connected || !state.supported || !state.statusAvailable) return;
    if (path.endsWith("/speak") && !body.text.trim()) return;
    const epoch = ++state.requestEpoch;
    state.expectedJobId = null;
    state.localBusy = true;
    state.cancelPending = false;
    renderMetrics({});
    $("device-voice-transcript").textContent = "—";
    $("device-voice-reply").textContent = "—";
    $("device-voice-error").textContent = "—";
    phaseNode.textContent = phaseLabels[initialPhase] || initialPhase;
    capabilityNode.textContent = "任务已提交到设备语音服务…";
    updateButtons();
    try {
      const data = await post(path, body);
      if (epoch !== state.requestEpoch) return;
      if (!data.job_id) throw new Error("服务未返回 job_id");
      state.expectedJobId = String(data.job_id);
      await pollStatus();
    } catch (error) {
      if (epoch !== state.requestEpoch) return;
      state.localBusy = false;
      $("device-voice-error").textContent = error.message;
      phaseNode.textContent = "任务提交失败";
      updateButtons();
    }
  }
  async function stopVoice() {
    if (!isBusy()) return;
    const epoch = ++state.requestEpoch;
    state.expectedJobId = null;
    state.localBusy = false;
    state.cancelPending = true;
    updateButtons();
    try {
      const data = await post("/api/device/voice/stop", {});
      if (epoch !== state.requestEpoch) return;
      if (data.voice && data.voice.phase) {
        renderVoice(data.voice);
        state.cancelPending = data.voice.busy === true;
      } else {
        // Keep controls locked until a status poll confirms the task stopped.
        state.cancelPending = true;
      }
      phaseNode.textContent = "正在停止语音任务…";
      updateButtons();
      await pollStatus();
    } catch (error) {
      if (epoch !== state.requestEpoch) return;
      state.cancelPending = false;
      $("device-voice-error").textContent = `停止失败：${error.message}`;
      updateButtons();
    }
  }
  function handleManualMode(event) {
    state.manualEventActive = !!(event.detail && event.detail.active);
    state.manual = state.manualEventActive || state.manualStatusActive;
    updateLockState();
  }
  function handleOtaMode(event) {
    state.otaEventActive = !!(event.detail && event.detail.active);
    state.ota = state.otaEventActive || state.otaStatusActive;
    updateLockState();
  }

  function queueVolumeChange() {
    const volume = Number(volumeSlider.value);
    if (!Number.isInteger(volume) || volume < 0 || volume > 100) return;
    ++state.volumeRequestSeq;
    state.volumeDesired = volume;
    state.volumePending = 1;
    volumeStatus.textContent = "正在提交音量…";
    updateButtons();
    if (state.volumeSending) return;
    state.volumeSending = true;
    (async () => {
      while (state.volumeDesired != null) {
        const requested = state.volumeDesired;
        const seq = state.volumeRequestSeq;
        state.volumeDesired = null;
        try {
          const data = await post("/api/device/voice/volume", { volume: requested });
          if (seq === state.volumeRequestSeq && !state.volumeEditing) {
            state.volumePercent = data.volume;
            volumeSlider.value = String(data.volume);
            volumeValue.textContent = `${data.volume}%`;
            volumeStatus.textContent = "设备已确认并保存";
          }
        } catch (error) {
          if (seq === state.volumeRequestSeq && !state.volumeEditing) {
            if (state.volumePercent != null) {
              volumeSlider.value = String(state.volumePercent);
              volumeValue.textContent = `${state.volumePercent}%`;
            }
            volumeStatus.textContent = `音量未确认：${error.message}`;
          }
        }
      }
      state.volumeSending = false;
      state.volumePending = 0;
      updateButtons();
    })().catch(() => {
      state.volumeSending = false;
      state.volumePending = 0;
      updateButtons();
    });
  }

  asrButton.addEventListener("click", () => startJob("/api/device/voice/listen", {
    mode: "asr", duration_ms: Number($("device-voice-duration").value),
  }, "recording"));
  conversationButton.addEventListener("click", () => startJob("/api/device/voice/listen", {
    mode: "conversation", duration_ms: Number($("device-voice-duration").value),
  }, "recording"));
  speakButton.addEventListener("click", () => startJob("/api/device/voice/speak", {
    text: $("device-voice-text").value.trim(),
  }, "synthesizing"));
  stopButton.addEventListener("click", stopVoice);
  $("device-voice-text").addEventListener("input", updateButtons);
  volumeSlider.addEventListener("pointerdown", () => { state.volumeEditing = true; });
  volumeSlider.addEventListener("pointercancel", () => { state.volumeEditing = false; });
  volumeSlider.addEventListener("pointerup", () => {
    setTimeout(() => { if (state.volumeEditing) { state.volumeEditing = false; queueVolumeChange(); } }, 0);
  });
  volumeSlider.addEventListener("input", () => {
    state.volumeEditing = true;
    volumeValue.textContent = `${volumeSlider.value}%`;
  });
  volumeSlider.addEventListener("change", () => {
    state.volumeEditing = false;
    queueVolumeChange();
  });
  window.addEventListener("robot:manual-mode", handleManualMode);
  window.addEventListener("robot:ota-mode", handleOtaMode);

  updateButtons();
  pollStatus();
  setInterval(pollStatus, 800);
})();
