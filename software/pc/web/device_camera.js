/* 同源低帧率摄像头预览。 ESP 地址和会话 token 始终只存在于 PC 服务端。 */
"use strict";

(() => {
  const statusNode = document.getElementById("device-camera-status");
  const metaNode = document.getElementById("device-camera-meta");
  const startButton = document.getElementById("device-camera-start");
  const stopButton = document.getElementById("device-camera-stop");
  const image = document.getElementById("device-camera-image");
  const placeholder = document.getElementById("device-camera-placeholder");
  if (!statusNode || !metaNode || !startButton || !stopButton || !image || !placeholder) return;

  const labels = {
    stopped: "已停止", starting: "启动中", running: "预览中",
    paused: "已暂停", stopping: "正在停止", error: "摄像头不可用",
    warm_standby: "摄像头已就绪，待机中",
  };
  const reasons = {
    disconnected: "设备已断开", unsupported: "设备未声明摄像头能力",
    manual: "手动控制期间暂停", maintenance: "固件维护期间暂停",
    provisioning: "设备配置期间暂停", voice: "设备录音或播放期间暂停",
    wake_required: "请先唤醒设备，摄像头只在唤醒会话内启用",
    device_paused: "设备端已暂停", connection_changed: "设备会话已更换，请重新开始",
    frame_not_ready: "等待第一帧", device_error: "设备摄像头报告错误",
    camera_error: "通信异常，请停止后重试",
  };
  let statusBusy = false;
  let frameBusy = false;
  let active = false;
  let supported = false;
  let currentFrameUrl = "";

  function clearImage() {
    currentFrameUrl = "";
    frameBusy = false;
    image.removeAttribute("src");
    image.hidden = true;
    placeholder.hidden = false;
  }

  function update(data) {
    supported = data.supported === true;
    active = data.active === true;
    const phase = labels[data.phase] || "状态未知";
    const reason = reasons[data.reason] || "";
    const diagnostic = data.phase === "error"
      ? [data.device_error_code, data.rtc_error_code, data.camera_init_stage ? `stage=${data.camera_init_stage}` : ""]
          .filter((value) => typeof value === "string" && value).join(" / ")
      : "";
    statusNode.textContent = [phase, reason, diagnostic ? `诊断 ${diagnostic}` : ""]
      .filter(Boolean).join(" · ");
    const wakeOnly = data.activation_policy === "wake_session_only";
    startButton.disabled = !supported || active || document.hidden ||
      (wakeOnly && data.reason === "wake_required");
    startButton.title = wakeOnly && data.reason === "wake_required"
      ? "请先唤醒设备" : "";
    stopButton.disabled = data.stop_available !== true;
    const age = Number.isFinite(data.frame_age_ms) ? `${(data.frame_age_ms / 1000).toFixed(1)} 秒前` : "—";
    const dimensions = data.frame_ready ? `${data.width}×${data.height}` : "—";
    const rtcActive = data.transport === "webrtc_jpeg_datachannel";
    const waitingForWake = wakeOnly && data.reason === "wake_required";
    const transport = rtcActive ? "RTC JPEG DataChannel（非RTP视频轨道）"
      : waitingForWake ? (data.rtc_supported
          ? (data.driver_initialized && data.warm_standby && data.held_frame &&
             !data.capture_active
              ? "相机已预热，待唤醒后通过 HTTP 获取 JPEG（待机不采集、不传输）"
              : "等待唤醒后通过 HTTP 获取 JPEG")
          : "等待唤醒后启用摄像头（设备未声明 RTC）")
        : data.transport === "inactive" ? "摄像头尚未启动"
          : data.transport === "http_jpeg" ? "HTTP JPEG"
            : "相机传输状态不可用";
    const received = Number.isFinite(data.received_fps) ? `${data.received_fps.toFixed(2)} fps` : "未测";
    const sampling = data.vision_sampling === "per_turn_cloud"
      ? "图像仅内存暂存，按对话取样进行云端识别"
      : "画面仅本机临时预览，不保存";
    const concurrent = data.audio_concurrent ? "收音并传 · 播放暂停" : "音频期间暂停（当前固件）";
    metaNode.textContent = `${transport} · ${concurrent} · 目标 ${data.target_fps || 2} fps · 收帧 ${received} · ${dimensions} · 帧 ${age} · ${sampling}`;

    if (!active || data.phase !== "running" || !data.frame_ready || document.hidden) {
      clearImage();
      if (!active) placeholder.textContent = "预览已停止";
      else if (reason) placeholder.textContent = reason;
      else placeholder.textContent = "正在等待画面";
      return;
    }
    placeholder.textContent = "正在等待画面";
    if (frameBusy) return;
    frameBusy = true;
    const url = `/api/device/camera/frame.jpg?t=${Date.now()}`;
    currentFrameUrl = url;
    image.onload = () => {
      if (currentFrameUrl !== url || document.hidden) return;
      frameBusy = false;
      image.hidden = false;
      placeholder.hidden = true;
    };
    image.onerror = () => {
      if (currentFrameUrl !== url) return;
      frameBusy = false;
      clearImage();
      placeholder.textContent = "画面已过期或暂停，正在更新状态";
    };
    image.hidden = false;
    image.src = url;
  }

  async function refresh() {
    if (statusBusy || document.hidden) return;
    statusBusy = true;
    try {
      const data = await api("GET", "/api/device/camera/status", undefined, {silent:true});
      update(data);
    } catch (_) {
      active = false;
      statusNode.textContent = "状态读取失败";
      metaNode.textContent = "图像采样状态暂不可用";
      clearImage();
      startButton.disabled = true;
      stopButton.disabled = true;
    } finally {
      statusBusy = false;
    }
  }

  startButton.addEventListener("click", async () => {
    startButton.disabled = true;
    try {
      await api("POST", "/api/device/camera/start");
    } catch (_) { /* api() 已显示可读错误 */ }
    await refresh();
  });

  stopButton.addEventListener("click", async () => {
    stopButton.disabled = true;
    clearImage();
    try {
      await api("POST", "/api/device/camera/stop");
    } catch (_) { /* api() 已显示可读错误 */ }
    await refresh();
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearImage();
      startButton.disabled = true;
    } else {
      refresh();
    }
  });

  refresh();
  window.setInterval(refresh, 500);
})();
