/* Final host page: agent/session status + manual guided enrollment.
 *
 * Talks only to the documented routes; never renders photos, biometric
 * vectors, raw memory text or credentials.
 */
(function () {
  "use strict";

  var POLL_MS = 1000;
  var $ = function (id) { return document.getElementById(id); };

  function log(message) {
    var box = $("log");
    if (!box) { return; }
    var stamp = new Date().toLocaleTimeString();
    box.textContent = "[" + stamp + "] " + message + "\n" + box.textContent;
    var lines = box.textContent.split("\n");
    if (lines.length > 40) { box.textContent = lines.slice(0, 40).join("\n"); }
  }

  function request(method, path, body) {
    var options = { method: method, headers: { "Content-Type": "application/json" } };
    if (body !== undefined) { options.body = JSON.stringify(body); }
    return fetch(path, options).then(function (response) {
      return response.json().catch(function () { return { ok: false, error: "bad_json" }; })
        .then(function (payload) { return { status: response.status, payload: payload }; });
    });
  }

  function text(id, value) {
    var node = $(id);
    if (node) { node.textContent = value === null || value === undefined ? "—" : String(value); }
  }

  function paintEnroll(enrollment) {
    var state = enrollment || {};
    var value = state.state || "idle";
    var label = {
      idle: "空闲", collecting_name: "等待姓名", acquiring_head: "获取头部",
      waiting_center: "等待回中", guiding: "引导中", saving: "保存中",
      releasing: "释放中", done: "已完成", cancelled: "已取消", error: "错误"
    }[value] || value;
    var badge = $("enroll-state");
    if (badge) {
      badge.textContent = label;
      badge.className = "pill " + (value === "done" ? "ok" : value === "cancelled" ? "warn"
        : value === "error" ? "err" : "");
    }
    var check = state.sample_check || {};
    var checks = {no_worker_frame:"尚未收到人脸分析帧",not_single_face:"请让镜头中只有一张人脸",quality_below_threshold:"人脸清晰度或检测分数不足",pose_mismatch:"当前角度未达到要求",stale_frame:"人脸帧已过期",before_prompt_finished:"等待提示播放后的新帧",accepted:"本角度已采集",features_missing:"缺少人脸特征",waiting_for_prompt:"等待引导",before_pose_sequence:"等待本角度的新画面",identity_mismatch:"与前一角度的人脸不一致"};
    var detail = checks[check.reason] || check.reason || "—";
    if (typeof check.face_count === "number") { detail += " · 人脸 " + check.face_count + " · 检测 " + check.det_score + " · 清晰度 " + check.blur_score + " · 俯仰 " + check.pitch + " · 左右 " + check.yaw; }
    var box = $("enroll-sample-check");
    if (!box && $("enroll-reason")) { box = document.createElement("p"); box.id="enroll-sample-check"; box.setAttribute("role","status"); $("enroll-reason").parentElement.after(box); }
    if (box) { box.textContent = detail; }
    text("enroll-pose", ({front:"正视",left:"左转",right:"右转",up:"抬头",down:"低头"})[state.pose] || "—");
    text("enroll-angles", (state.sampled_angles || []).join("、") || "—");
    text("enroll-head", state.head_owned ? (state.head_released ? "已释放" : "占用中") : "无");
    text("enroll-cleanup", state.cleanup_pending ? "是（" + (state.reason || "") + "）" : "否");
    var reasons = {none:"—", completed:"录入完成", center_receipt_error:"头部回中未完成",
      timeout_center:"等待头部回中超时", timeout_pose:"当前角度采集超时", voice_error:"语音引导未完成",
      save_failed:"人物资料保存失败", user_cancel:"已手动取消", user_exit:"已退出", head_error:"无法取得头部控制"};
    text("enroll-reason", (reasons[state.reason] || state.reason || "—") +
      (state.center_error ? "（" + state.center_error + "）" : "") +
      (state.guide_error ? "（" + state.guide_error + "）" : ""));
    var running = ["collecting_name", "acquiring_head", "waiting_center",
                   "guiding", "saving", "releasing"].indexOf(value) >= 0;
    enrollmentRunning = running;
    if ($("owner-enroll-start")) { $("owner-enroll-start").disabled = running || ownerExists; }
    if ($("enroll-start")) { $("enroll-start").disabled = running; }
    if ($("enroll-cancel")) { $("enroll-cancel").disabled = !running; }
    if ($("enroll-name-submit")) {
      $("enroll-name-submit").disabled = value !== "collecting_name";
    }
  }

  function paintAttribution(body) {
    var attribution = (body && body.attribution) || {};
    var region = (body && body.person_region) || {};
    var value = attribution.state || "idle";
    var label = {
      idle: "未确认", await_name: "等待姓名", await_confirm: "等待确认",
      bound: "已归属", unavailable: "不可用"
    }[value] || value;
    var badge = $("attr-state");
    if (badge) {
      badge.textContent = label;
      badge.className = "pill " + (value === "bound" ? "ok"
        : value === "unavailable" ? "err" : "warn");
    }
    text("attr-result", attribution.result || "未确认");
    text("attr-person", attribution.person
      ? (attribution.person.person_name || "—") + "（" + String(attribution.person.person_id || "").slice(0, 8) + "…）"
      : "—");
    text("attr-row", attribution.person ? attribution.person.confirm_source_row_id : "—");
    text("attr-region", region.has_text
      ? (("已注入" + (region.person_name ? "：" + region.person_name : "")) +
         (region.refresh_needed ? "（待刷新）" : ""))
      : "未注入");
    text("attr-prompt", attribution.prompt || "");
    if ($("attr-start")) { $("attr-start").disabled = value !== "idle"; }
    if ($("attr-cancel")) { $("attr-cancel").disabled = value === "idle" || value === "unavailable"; }
    if ($("attr-confirm")) { $("attr-confirm").disabled = value === "unavailable"; }
  }

  function pollAttribution() {
    return request("GET", "/api/memory/attribution").then(function (result) {
      if (result.status === 200 && result.payload && result.payload.ok) {
        paintAttribution(result.payload);
      }
    }).catch(function () {});
  }

  function startAttribution() {
    request("POST", "/api/memory/attribution", { action: "start", source: "ui" }).then(function (result) {
      log("归属确认 → " + result.status + " " + (result.payload.error || result.payload.result || "ok"));
      pollAttribution();
    }).catch(function () { log("归属确认启动失败（网络）"); });
  }

  function confirmAttribution() {
    var input = $("attr-name");
    var name = input ? String(input.value || "").trim() : "";
    if (!name) { log("请填写已录入姓名"); return; }
    request("POST", "/api/memory/attribution", { action: "confirm", name: name }).then(function (result) {
      log("归属提交 → " + result.status + " " + (result.payload.error || result.payload.result || "ok"));
      pollAttribution();
    }).catch(function () { log("归属提交失败（网络）"); });
  }

  function cancelAttribution() {
    request("POST", "/api/memory/attribution", { action: "cancel", reason: "user_cancel" }).then(function (result) {
      log("归属取消 → " + result.status + " " + (result.payload.result || "ok"));
      pollAttribution();
    }).catch(function () { log("归属取消失败（网络）"); });
  }

  function paint(state) {
    var agent = state.agent || {};
    var wiring = state.wiring || {};
    var session = agent.session;
    var badge = $("svc-state");
    if (badge) {
      badge.textContent = session ? "会话中" : "待机";
      badge.className = "pill " + (session ? "ok" : "warn");
    }
    text("svc-token", session ? String(session.token || "").slice(0, 8) + "…" : "—");
    text("svc-epoch", session ? session.epoch + " / " + session.connection_generation : "—");
    text("svc-turn", agent.turn_index);
    text("svc-foreground", (agent.foreground || []).join(", ") || "无");
    text("svc-frames", (wiring.frames_forwarded || 0) + " / " + (wiring.frames_dropped || 0));
    text("svc-writes", (wiring.turn_writes || 0) + " / " + (wiring.turn_write_errors || 0));
    text("svc-features", "记忆" + (agent.counters ? "（检索 " + (agent.counters.retrieval_calls || 0) + "）" : "")
      + " · 人脸" + (agent.enrollment_sink ? "已接线" : "未接线"));
    var reasons = state.reasons || {};
    text("svc-reasons", Object.keys(reasons).length
      ? Object.keys(reasons).map(function (key) { return key + ": " + reasons[key]; }).join("；")
      : "");
    paintEnroll(agent.enrollment || agent.enrollment_result);
  }

  function poll() {
    return request("GET", "/api/agent/status").then(function (result) {
      if (result.status === 200 && result.payload && result.payload.ok) {
        paint(result.payload);
        if (result.payload.reasons) { paintReasons(result.payload.reasons); }
        pollAttribution();
        pollPersons();
      } else {
        var badge = $("svc-state");
        if (badge) { badge.textContent = "不可用"; badge.className = "pill err"; }
      }
    }).catch(function () {
      var badge = $("svc-state");
      if (badge) { badge.textContent = "连接失败"; badge.className = "pill err"; }
    });
  }

  function paintReasons(reasons) {
    var keys = Object.keys(reasons);
    text("svc-reasons", keys.length ? keys.map(function (k) { return k + ": " + reasons[k]; }).join("；") : "");
  }

  var ownerExists = false;
  var personsSnapshot = "";
  var enrollmentRunning = false;
  var errors = {
    wake_required: "请先说唤醒词，保持会话开启，再点击录入",
    capture_pause_failed: "未能暂停收音，尚未开始录入；请结束当前说话后重试",
    capture_hold_busy: "录入正在准备，请稍候",
    stale_session: "会话已结束，请重新唤醒后录入",
    console_details_required: "请在控制台填写完整资料", invalid_name: "姓名或关系需为1至32个字符",
    duplicate_name: "此姓名已存在", owner_exists: "已录入主人，请在下方修改资料",
    no_session: "设备会话尚未就绪，请先唤醒后重试", voice_unavailable: "语音通道未就绪，请检查设备连接",
    user_turn_active: "正在对话，请等本轮结束后再开始", already_running: "已有录入正在进行",
    attribution_active: "请先结束记忆归属流程", not_available: "人脸服务未就绪",
    stale_revision: "资料已变化，已刷新，请核对后再保存", not_found: "未找到此人物"
  };
  function problem(value) { return errors[value] || "操作未完成，请查看设备连接与录入状态"; }
  function pollPersons() {
    return request("GET", "/api/face/persons").then(function (result) {
      if (result.status !== 200 || !result.payload.ok) { return; }
      var persons = result.payload.persons || [];
      ownerExists = persons.some(function (p) { return p.role === "owner"; });
      if ($("owner-enroll-start")) { $("owner-enroll-start").disabled = ownerExists || enrollmentRunning; }
      var snapshot = JSON.stringify(persons);
      if (snapshot === personsSnapshot) { return; }
      personsSnapshot = snapshot;
      var box = $("face-persons");
      if (!box) { return; }
      box.replaceChildren();
      if (!persons.length) { box.textContent = "尚未录入人物。请先录入主人，或填写其他人物资料后开始录入。"; return; }
      var poses = { front: "正面", left: "左侧", right: "右侧", up: "抬头", down: "低头" };
      persons.forEach(function (p) {
        var card = document.createElement("div"); card.className = "face-person-card";
        var title = document.createElement("strong"); title.textContent = p.role === "owner" ? "主人 · 管理员" : "人物资料";
        var name = document.createElement("input"); name.type = "text"; name.maxLength = 32; name.value = p.name;
        name.setAttribute("aria-label", "修改姓名");
        var relation = document.createElement("input"); relation.type = "text"; relation.maxLength = 32;
        relation.value = p.relationship; relation.disabled = p.role === "owner";
        relation.setAttribute("aria-label", "修改与主人的关系");
        var controls = document.createElement("div"); controls.className = "device-voice-controls";
        var save = document.createElement("button"); save.type = "button"; save.textContent = "保存资料";
        var resultText = document.createElement("span"); resultText.setAttribute("role", "status");
        save.addEventListener("click", function () {
          save.disabled = true; resultText.textContent = "保存中…";
          request("POST", "/api/face/person/update", { person_id: p.person_id, name: name.value.trim(),
            relationship: relation.value.trim(), expected_updated_at: p.updated_at }).then(function (r) {
            resultText.textContent = r.payload.ok ? "已保存" : problem(r.payload.error);
            save.disabled = false; pollPersons();
          }).catch(function () { save.disabled = false; resultText.textContent = "连接失败，请重试"; });
        });
        controls.append(name, relation, save, resultText);
        var detail = document.createElement("p"); detail.className = "manual-hint";
        detail.textContent = "模板 " + p.template_count + " 份 · " + (p.angles || []).map(function (a) {
          return (poses[a.angle] || a.angle) + " " + a.count;
        }).join(" / ") + " · 录入 " + new Date(p.created_at * 1000).toLocaleString() +
          " · 更新 " + new Date(p.updated_at * 1000).toLocaleString();
        card.append(title, controls, detail); box.appendChild(card);
      });
    }).catch(function () {});
  }
  function startEnrollment(owner) {
    var name = $(owner ? "owner-name" : "enroll-name").value.trim();
    var relationship = owner ? "主人" : $("enroll-relationship").value.trim();
    if (!name || !relationship) { log("请填写姓名和与主人的关系"); return; }
    var button = $(owner ? "owner-enroll-start" : "enroll-start"); button.disabled = true;
    log("正在等待当前收音结束，准备录入…");
    request("POST", owner ? "/api/face/enroll/owner" : "/api/face/enroll",
      { source: "ui", name: name, relationship: relationship }).then(function (result) {
      log(result.payload.started ? "录入已启动，请听语音引导" : problem(result.payload.reason || result.payload.error));
      button.disabled = false; poll(); pollPersons();
    }).catch(function () { button.disabled = false; log("开始录入失败，请检查连接"); });
  }

  function cancelEnrollment() {
    request("POST", "/api/face/enroll/cancel", { reason: "user_cancel" }).then(function (result) {
      log("取消录入 → " + result.status + " " + (result.payload.cancelled ? "已取消" : "无可取消"));
      poll();
    }).catch(function () { log("取消失败（网络）"); });
  }

  function sendChat() {
    var input = $("chat-input");
    var value = input ? input.value.trim() : "";
    if (!value) { return; }
    var out = $("chat-out");
    if (out) { out.textContent = "发送中…"; }
    request("POST", "/api/input", { text: value }).then(function (result) {
      var payload = result.payload || {};
      var reply = payload.reply_text || payload.reply || payload.error || "";
      if (out) { out.textContent = reply || "（无回复）"; }
      log("对话 → " + result.status + " " + (payload.error || "ok"));
      if (input) { input.value = ""; }
      poll();
    }).catch(function () {
      if (out) { out.textContent = "发送失败（网络）"; }
    });
  }

  function bind() {
    var attrStart = $("attr-start");
    if (attrStart) { attrStart.addEventListener("click", startAttribution); }
    var attrConfirm = $("attr-confirm");
    if (attrConfirm) { attrConfirm.addEventListener("click", confirmAttribution); }
    var attrCancel = $("attr-cancel");
    if (attrCancel) { attrCancel.addEventListener("click", cancelAttribution); }
    var start = $("enroll-start");
    if (start) { start.addEventListener("click", function () { startEnrollment(false); }); }
    if ($("owner-enroll-start")) { $("owner-enroll-start").addEventListener("click", function () { startEnrollment(true); }); }
    var cancel = $("enroll-cancel");
    if (cancel) { cancel.addEventListener("click", cancelEnrollment); }
    var send = $("chat-send");
    if (send) { send.addEventListener("click", sendChat); }
    var chatInput = $("chat-input");
    if (chatInput) {
      chatInput.addEventListener("keydown", function (event) {
        if (event.key === "Enter") { event.preventDefault(); sendChat(); }
      });
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    bind();
    poll();
    window.setInterval(poll, POLL_MS);
    log("页面已加载");
  });
}());

