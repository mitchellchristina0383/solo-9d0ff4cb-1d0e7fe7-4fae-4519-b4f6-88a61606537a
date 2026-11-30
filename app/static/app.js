"use strict";

const $ = (selector, root = document) => root.querySelector(selector);

const ui = {
  drillId: $("#drill-id"),
  phasePill: $("#phase-pill"),
  phaseText: $("#phase-text"),
  extensionToggle: $("#extension-toggle"),
  extensionText: $("#extension-text"),
  connection: $("#connection-state"),
  startTeardown: $("#start-teardown"),
  resetDrill: $("#reset-drill"),
  listDelay: $("#list-delay"),
  listJobs: $("#list-jobs"),
  pendingLists: $("#pending-lists"),
  gatePhase: $("#gate-phase"),
  gateConfigmaps: $("#gate-configmaps"),
  gateJobs: $("#gate-jobs"),
  gateExtension: $("#gate-extension"),
  namespaceState: $("#namespace-state"),
  attemptDelete: $("#attempt-delete"),
  blockerList: $("#blocker-list"),
  resourceTotal: $("#resource-total"),
  cmCount: $("#cm-count"),
  jobCount: $("#job-count"),
  cmList: $("#cm-list"),
  jobList: $("#job-list"),
  lastObservation: $("#last-observation"),
  evidencePanel: $("#evidence-panel"),
  evidenceBody: $("#evidence-body"),
  admissionForm: $("#admission-form"),
  admissionResult: $("#admission-result"),
  eventLog: $("#event-log"),
  toasts: $("#toast-region"),
};

const PHASE_LABELS = {
  Active: "运行中",
  Terminating: "清退中",
  Deleted: "已删除",
};

const FRESHNESS_LABELS = {
  none: "尚无确认",
  valid: "确认有效",
  frozen: "已确认清空（清退依据已固化）",
  stale: "确认已失效（状态已变化）",
  api_offline: "确认已失效（接口离线）",
  drill_changed: "确认已失效（演练已重置）",
};

const state = {
  snapshot: null,
  pendingLists: new Map(),
  pollTimer: null,
  seq: 0,
  extensionBusy: false,
};

/* -------------------------------------------------------------------------
 * Transport
 * ---------------------------------------------------------------------- */

function setConnection(ok) {
  ui.connection.textContent = ok ? "已连接" : "服务不可达";
  ui.connection.className = "conn " + (ok ? "conn-ok" : "conn-bad");
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    method: options.method || "GET",
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
    body: options.body ? JSON.stringify(options.body) : undefined,
    cache: "no-store",
  });
  let payload = null;
  try {
    payload = await res.json();
  } catch (err) {
    payload = null;
  }
  if (!res.ok) {
    const error = new Error(
      (payload && (payload.message || payload.reason)) || `HTTP ${res.status}`
    );
    error.status = res.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function toast(message, kind = "") {
  const el = document.createElement("div");
  el.className = "toast" + (kind ? ` toast-${kind}` : "");
  el.textContent = message;
  ui.toasts.appendChild(el);
  setTimeout(() => el.remove(), 5200);
}

/* -------------------------------------------------------------------------
 * Rendering
 * ---------------------------------------------------------------------- */

function render(snapshot) {
  state.snapshot = snapshot;
  renderHeader(snapshot);
  renderGate(snapshot);
  renderBlockers(snapshot);
  renderResources(snapshot);
  renderObservation(snapshot);
  renderEvidence(snapshot);
  renderEvents(snapshot.events);
  renderControls(snapshot);
}

function renderHeader(snapshot) {
  const phase = snapshot.namespace.phase;
  ui.phasePill.dataset.phase = phase;
  ui.phaseText.textContent = PHASE_LABELS[phase] || phase;
  ui.drillId.textContent = `演练 ${snapshot.drill_id}`;
  const online = snapshot.extension.online;
  ui.extensionToggle.dataset.online = String(online);
  ui.extensionToggle.setAttribute("aria-pressed", String(online));
  ui.extensionText.textContent = online ? "扩展接口：在线" : "扩展接口：离线";
}

function setGateRow(el, status, value) {
  el.classList.remove("ok", "bad", "wait");
  el.classList.add(status);
  const icon = $(".gate-icon", el);
  icon.textContent = status === "ok" ? "✓" : status === "bad" ? "✕" : "…";
  $(".gate-value", el).textContent = value;
}

function renderGate(snapshot) {
  const phase = snapshot.namespace.phase;
  const confirmation = snapshot.jobs_confirmation;

  if (phase === "Deleted") {
    setGateRow(ui.gatePhase, "ok", "已完成");
  } else if (phase === "Terminating") {
    setGateRow(ui.gatePhase, "ok", "已开始");
  } else {
    setGateRow(ui.gatePhase, "wait", "未开始");
  }

  const cmTotal = snapshot.counts.configmaps;
  setGateRow(ui.gateConfigmaps, cmTotal === 0 ? "ok" : "bad", `${cmTotal} 个剩余`);

  if (phase === "Deleted" || confirmation.confirmed) {
    // Once the trusted empty list has confirmed the teardown the conclusion is
    // frozen: taking the extension API offline afterwards must not turn this
    // gate back into "无法核验".
    setGateRow(ui.gateJobs, "ok", "已确认清空");
  } else if (!snapshot.extension.online) {
    setGateRow(ui.gateJobs, "wait", "接口离线，无法核验");
  } else if (snapshot.counts.jobs > 0) {
    setGateRow(ui.gateJobs, "bad", `${snapshot.counts.jobs} 个剩余`);
  } else {
    setGateRow(ui.gateJobs, "wait", FRESHNESS_LABELS[confirmation.freshness] || "未确认");
  }

  setGateRow(
    ui.gateExtension,
    snapshot.extension.online ? "ok" : "bad",
    snapshot.extension.online ? "在线" : "离线"
  );

  const ns = snapshot.namespace;
  ui.namespaceState.className = "namespace-state";
  if (phase === "Deleted") {
    ui.namespaceState.classList.add("state-deleted");
    ui.namespaceState.textContent = `命名空间 ${ns.name} 已删除，清退完成。`;
  } else if (phase === "Terminating") {
    ui.namespaceState.classList.add("state-terminating");
    ui.namespaceState.textContent = snapshot.ready_to_delete
      ? `命名空间 ${ns.name} 已满足删除条件（两类资源均已确认清空），等待控制器删除。`
      : `命名空间 ${ns.name} 处于 Terminating，删除被阻塞（见阻塞原因）。`;
  } else {
    ui.namespaceState.textContent = `命名空间 ${ns.name} 仍在运行，尚未开始清退。`;
  }

  ui.attemptDelete.disabled = phase === "Deleted" || snapshot.ready_to_delete;
  ui.attemptDelete.textContent =
    phase === "Deleted"
      ? "命名空间已删除"
      : snapshot.ready_to_delete
      ? "正在等待控制器删除命名空间"
      : "尝试删除命名空间（应被阻塞）";
}

function renderBlockers(snapshot) {
  ui.blockerList.textContent = "";
  const reasons = snapshot.blocking_reasons;
  if (!reasons.length) {
    const li = document.createElement("li");
    li.className = "blocker blocker-empty";
    li.textContent =
      snapshot.namespace.phase === "Deleted"
        ? "清退完成，无阻塞。"
        : "无阻塞原因。";
    ui.blockerList.appendChild(li);
    return;
  }
  for (const reason of reasons) {
    const li = document.createElement("li");
    li.className = `blocker blocker-${reason.level}`;
    li.dataset.code = reason.code;
    li.textContent = reason.text;
    ui.blockerList.appendChild(li);
  }
}

function renderResources(snapshot) {
  const cmTotal = snapshot.counts.configmaps;
  const jobTotal = snapshot.counts.jobs;
  ui.resourceTotal.textContent = `${cmTotal + jobTotal} 个剩余`;
  ui.cmCount.textContent = String(cmTotal);
  ui.jobCount.textContent = String(jobTotal);

  ui.cmList.textContent = "";
  if (!snapshot.configmaps.length) {
    ui.cmList.appendChild(emptyHint("ConfigMap 已清空"));
  } else {
    for (const cm of snapshot.configmaps) {
      const li = document.createElement("li");
      li.className = "item";
      const top = document.createElement("div");
      top.className = "item-top";
      const name = document.createElement("span");
      name.className = "item-name";
      name.textContent = cm.name;
      top.appendChild(name);
      li.appendChild(top);
      const meta = document.createElement("div");
      meta.className = "item-meta";
      meta.textContent = `键：${cm.keys.join(", ") || "（无）"}`;
      li.appendChild(meta);
      ui.cmList.appendChild(li);
    }
  }

  ui.jobList.textContent = "";
  if (!snapshot.jobs.length) {
    ui.jobList.appendChild(
      emptyHint(
        snapshot.jobs_confirmation.confirmed
          ? "作业已清空（可信空列表已确认，清退依据保留至重置）"
          : "作业已清空（尚未重新列举确认）"
      )
    );
  } else {
    for (const job of snapshot.jobs) {
      ui.jobList.appendChild(renderJob(job, snapshot));
    }
  }
}

function renderJob(job, snapshot) {
  const li = document.createElement("li");
  li.className = "item";
  li.dataset.job = job.name;

  const top = document.createElement("div");
  top.className = "item-top";
  const name = document.createElement("span");
  name.className = "item-name";
  name.textContent = job.name;
  const status = document.createElement("span");
  status.className = `item-status status-${job.status}`;
  status.textContent = job.status_label;
  top.append(name, status);
  li.appendChild(top);

  const meta = document.createElement("div");
  meta.className = "item-meta";
  meta.textContent = job.image;
  li.appendChild(meta);

  if (job.finalizers.length) {
    const fin = document.createElement("div");
    fin.className = "finalizer-list";
    for (const f of job.finalizers) {
      const chip = document.createElement("span");
      chip.className = "finalizer";
      chip.textContent = f;
      fin.appendChild(chip);
    }
    li.appendChild(fin);
  }

  if (job.volume_cleanup_required) {
    const actions = document.createElement("div");
    actions.className = "item-actions";
    if (job.volume_cleanup_reported) {
      const done = document.createElement("span");
      done.className = "cleanup-done";
      done.textContent = "✓ 已报告卷清理完成";
      actions.appendChild(done);
    } else {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-mini";
      btn.textContent = "报告卷清理完成";
      btn.addEventListener("click", () => reportVolumeCleanup(job.name, btn));
      actions.appendChild(btn);
    }
    li.appendChild(actions);
  }
  return li;
}

function emptyHint(text) {
  const li = document.createElement("li");
  li.className = "empty-hint";
  li.textContent = text;
  return li;
}

function renderObservation(snapshot) {
  const obs = snapshot.last_observation;
  ui.lastObservation.textContent = "";
  if (!obs) {
    const p = document.createElement("p");
    p.className = "empty-hint";
    p.textContent = "尚未列举。离线前发起的列举回包不能作为清空依据。";
    ui.lastObservation.appendChild(p);
    return;
  }
  const rows = [
    ["请求编号", obs.id],
    ["请求", `延迟 ${obs.delay_ms} ms · ${fmtTime(obs.started_at)}`],
    ["回包", `${obs.item_count} 项 · ${fmtTime(obs.completed_at)}`],
    ["generation", `${obs.start_generation} → ${obs.end_generation}`],
  ];
  for (const [label, value] of rows) {
    const row = document.createElement("div");
    row.className = "row";
    const b = document.createElement("b");
    b.textContent = label;
    const span = document.createElement("span");
    span.textContent = value;
    row.append(b, span);
    ui.lastObservation.appendChild(row);
  }
  const verdict = document.createElement("div");
  verdict.className = "row";
  const b = document.createElement("b");
  b.textContent = "判定";
  const badge = document.createElement("span");
  badge.className = "badge " + (obs.trusted ? "badge-trusted" : "badge-untrusted");
  badge.textContent = obs.trusted ? "可信" : "不可信";
  verdict.append(b, badge);
  ui.lastObservation.appendChild(verdict);

  if (!obs.trusted && obs.stale_reasons.length) {
    const ul = document.createElement("ul");
    ul.className = "stale-reasons";
    for (const reason of obs.stale_reasons) {
      const item = document.createElement("li");
      item.textContent = reason;
      ul.appendChild(item);
    }
    ui.lastObservation.appendChild(ul);
  }
}

function renderEvidence(snapshot) {
  if (!ui.evidenceBody) return;
  const evidence = snapshot.jobs_confirmation && snapshot.jobs_confirmation.evidence;
  const phase = snapshot.namespace.phase;
  ui.evidenceBody.textContent = "";

  if (!evidence) {
    const p = document.createElement("p");
    p.className = "empty-hint";
    p.textContent =
      phase === "Deleted"
        ? "清退已完成，但未找到删除时固化的可信空列表记录。"
        : "尚无清退依据：命名空间删除时会固化当时采用的可信空列表（请求编号、起止时间、generation），并保留到重置。";
    ui.evidenceBody.appendChild(p);
    return;
  }

  const rows = [
    ["请求编号", evidence.id],
    ["请求开始", fmtFullTime(evidence.started_at)],
    ["回包时间", fmtFullTime(evidence.completed_at)],
    ["generation", `${evidence.start_generation} → ${evidence.end_generation}`],
    ["回包条目", `${evidence.item_count} 项（空列表）`],
    ["判定", evidence.trusted ? "可信" : "不可信"],
  ];
  for (const [label, value] of rows) {
    const row = document.createElement("div");
    row.className = "row";
    const b = document.createElement("b");
    b.textContent = label;
    let valueEl;
    if (label === "判定") {
      valueEl = document.createElement("span");
      valueEl.className = "badge " + (evidence.trusted ? "badge-trusted" : "badge-untrusted");
      valueEl.textContent = value;
    } else {
      valueEl = document.createElement("span");
      valueEl.className = "mono";
      valueEl.textContent = value;
    }
    row.append(b, valueEl);
    ui.evidenceBody.appendChild(row);
  }

  const note = document.createElement("p");
  note.className = "evidence-note";
  note.textContent =
    phase === "Deleted"
      ? "清退已完成：该可信空列表是删除命名空间时采用的清退依据，后续任何回包（可信与否）都不会替换它，刷新页面或接口离线后仍可核对；重置演练后清空。"
      : "该可信空列表已登记为当前轮清退依据；命名空间删除后将继续保留到重置。";
  ui.evidenceBody.appendChild(note);
}

function renderEvents(events) {
  ui.eventLog.textContent = "";
  for (const ev of [...events].reverse()) {
    const li = document.createElement("li");
    li.className = `event level-${ev.level}`;
    const time = document.createElement("time");
    time.textContent = fmtTime(ev.ts);
    const actor = document.createElement("span");
    actor.className = "actor";
    actor.textContent = ev.actor;
    const msg = document.createElement("span");
    msg.textContent = ev.message;
    li.append(time, actor, msg);
    ui.eventLog.appendChild(li);
  }
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}

function fmtFullTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", { hour12: false });
}

function renderControls(snapshot) {
  const phase = snapshot.namespace.phase;
  ui.startTeardown.disabled = phase !== "Active";
  ui.extensionToggle.disabled = state.extensionBusy;
  ui.listJobs.disabled = false;
}

/* -------------------------------------------------------------------------
 * Pending list tracking
 * ---------------------------------------------------------------------- */

function addPendingList(delayMs) {
  const id = `list-${++state.seq}`;
  const el = document.createElement("div");
  el.className = "pending-chip";
  el.dataset.listId = id;
  const spinner = document.createElement("span");
  spinner.className = "spinner";
  const label = document.createElement("span");
  label.textContent = `作业列举进行中（延迟 ${delayMs} ms）…`;
  el.append(spinner, label);
  ui.pendingLists.appendChild(el);
  state.pendingLists.set(id, el);
  return id;
}

function resolvePendingList(id, text, kind) {
  const el = state.pendingLists.get(id);
  if (!el) return;
  state.pendingLists.delete(id);
  el.classList.add("done");
  const spinner = $(".spinner", el);
  if (spinner) spinner.remove();
  el.lastElementChild.textContent = text;
  if (kind === "err") {
    const mark = document.createElement("span");
    mark.textContent = "✕";
    mark.style.color = "var(--danger)";
    el.prepend(mark);
  }
  setTimeout(() => el.remove(), 6000);
}

/* -------------------------------------------------------------------------
 * Actions
 * ---------------------------------------------------------------------- */

async function refresh() {
  try {
    const snapshot = await api("/api/state");
    setConnection(true);
    render(snapshot);
    return snapshot;
  } catch (err) {
    setConnection(false);
    return null;
  }
}

async function startTeardown() {
  ui.startTeardown.disabled = true;
  try {
    const snapshot = await api("/api/teardown", { method: "POST" });
    render(snapshot);
    toast("已开始清退：ConfigMap 清理，作业等待扩展接口处理", "ok");
  } catch (err) {
    toast(err.message, "err");
    await refresh();
  }
}

async function resetDrill() {
  try {
    const snapshot = await api("/api/reset", { method: "POST" });
    render(snapshot);
    toast("演练已重置", "ok");
  } catch (err) {
    toast(err.message, "err");
  }
}

async function toggleExtension() {
  const current = state.snapshot ? state.snapshot.extension.online : true;
  const next = !current;
  state.extensionBusy = true;
  ui.extensionToggle.disabled = true;
  try {
    const snapshot = await api("/api/extension", {
      method: "POST",
      body: { online: next },
    });
    render(snapshot);
    toast(next ? "扩展接口已恢复在线" : "扩展接口已离线：作业转待核", next ? "ok" : "err");
  } catch (err) {
    toast(err.message, "err");
  } finally {
    state.extensionBusy = false;
    ui.extensionToggle.disabled = false;
  }
}

async function listJobs() {
  const delayMs = Number(ui.listDelay.value) || 0;
  const pendingId = addPendingList(delayMs);
  try {
    const result = await api("/api/jobs/list", {
      method: "POST",
      body: { delay_ms: delayMs },
    });
    const obs = result.observation;
    if (obs.trusted) {
      resolvePendingList(pendingId, `回包可信：${obs.item_count} 项`, "ok");
    } else {
      resolvePendingList(
        pendingId,
        `回包不可信：${obs.stale_reasons.join("；")}`,
        "err"
      );
      toast("该列举回包不可信，不能作为作业清空依据", "err");
    }
  } catch (err) {
    resolvePendingList(pendingId, `列举失败：${err.message}`, "err");
    toast(`列举失败：${err.message}`, "err");
  }
  await refresh();
}

async function reportVolumeCleanup(jobName, button) {
  button.disabled = true;
  try {
    const snapshot = await api(
      `/api/jobs/${encodeURIComponent(jobName)}/volume-cleanup`,
      { method: "POST" }
    );
    render(snapshot);
    toast(
      snapshot.extension.online
        ? `已报告 ${jobName} 卷清理完成，终结器已移除`
        : `已报告 ${jobName} 卷清理完成；等接口恢复后移除终结器`,
      "ok"
    );
  } catch (err) {
    button.disabled = false;
    toast(err.message, "err");
  }
}

async function attemptDelete() {
  const snapshot = state.snapshot;
  if (!snapshot) return;
  ui.attemptDelete.disabled = true;
  try {
    const next = await api("/api/namespace/delete", { method: "POST" });
    render(next);
    toast("两类资源均已确认清空，命名空间已删除", "ok");
  } catch (err) {
    const reasons =
      (err.payload && err.payload.blocking_reasons) ||
      (snapshot.blocking_reasons || []);
    toast(
      reasons.length
        ? `命名空间删除被阻塞：${reasons.map((r) => r.text).join("；")}`
        : `删除被拒绝：${err.message}`,
      "err"
    );
    await refresh();
  }
}

async function submitAdmission(event) {
  event.preventDefault();
  const form = new FormData(ui.admissionForm);
  const body = {
    kind: form.get("kind"),
    name: form.get("name"),
    finalizer: form.get("finalizer") === "on",
  };
  ui.admissionResult.className = "admission-result";
  ui.admissionResult.textContent = "提交中…";
  try {
    const snapshot = await api("/api/resources", { method: "POST", body });
    render(snapshot);
    ui.admissionResult.classList.add("ok");
    ui.admissionResult.textContent = `已创建 ${body.kind}/${body.name}`;
  } catch (err) {
    ui.admissionResult.classList.add("err");
    ui.admissionResult.textContent = `拒绝：${err.message}`;
    await refresh();
  }
}

/* -------------------------------------------------------------------------
 * Wiring
 * ---------------------------------------------------------------------- */

ui.startTeardown.addEventListener("click", startTeardown);
ui.resetDrill.addEventListener("click", resetDrill);
ui.extensionToggle.addEventListener("click", toggleExtension);
ui.listJobs.addEventListener("click", listJobs);
ui.attemptDelete.addEventListener("click", attemptDelete);
ui.admissionForm.addEventListener("submit", submitAdmission);

refresh();
state.pollTimer = setInterval(refresh, 2000);
