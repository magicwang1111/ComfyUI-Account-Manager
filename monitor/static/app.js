"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const workbenchViews = {security: ['安全中心', '管理身份验证、登录设备、在线会话和访问策略。'], resources: ['资源与连接监控', '连接、页面与服务器资源状态。'], accounts: ['账户管理', '创建账户、重置密码与调整个人任务并发。'], administration: ['端口访问管理', '查看用户与端口的对应关系，管理访问状态。'], uploads: ['素材上传监控', '查看上传速度、历史记录与异常诊断。'], 'api-management': ['API 管理', '管理普通用户直连请求、资源保护和素材上传限制。']};
  const views = {overview: ["监控总览", "实例运行、服务器负载与每一次任务结果，一览无余。"], jobs: ["运行记录", "点击每行左侧的「任务详情 · API 审计」，查看供应商响应与失败原因。"], users: ["用户统计", "以稳定用户 ID 归属，了解每位用户的任务使用情况。"], trends: ["使用趋势", "区分提交批次与结束吞吐，按时间观察变化。"], instances: ["实例详情", "进程、心跳与任务共同确认的实时状态。"]};
  const labels = {alive: "线程存活", dead: "线程退出", blocked: "领取已阻断", starting: "尚未观测", startup_timeout: "启动待核对", completed: "成功", failed: "失败", cancelled: "已取消", worker_lost: "实例失联", queued: "排队中", running: "执行中", waiting: "等待恢复", online: "在线", idle: "空闲", busy: "执行中", offline: "离线", heartbeat_timeout: "心跳超时", stale: "心跳超时", process_exited: "进程退出", exited: "进程退出", unknown: "未知", unregistered: "未注册", identity_conflict: "身份待核对", conflict: "待核对", draining: "排空中", maintenance: "维护中", polling: "云端处理中", receiving: "接收结果", succeeded: "调用成功", submitting: "正在提交", submission_unknown: "提交结果待核实", staged: "已记录意图", ready: "待提交", cancel_requested: "请求取消", terminal: "已结束"};
  const reasons = {
    input_moderation: "输入内容审核未通过", output_moderation: "生成结果审核未通过", content_moderation: "内容安全审核未通过",
    identity_moderation: "人像或隐私审核未通过", account_restricted: "服务商账号受限", request_too_large: "API 请求体过大",
    ip_infringement: "知识产权审核失败（疑似侵权）", response_truncated: "API 响应截断", workflow_parameters: "工作流参数错误", missing_input: "节点输入缺失", api_auth: "API 鉴权失败", api_rate_limit: "API 限流", api_quota: "API 额度不足", cloud_failed: "云端生成失败", service_error: "服务返回错误（结果待核实）", network_timeout: "网络请求超时", memory: "内存不足", vram: "显存不足", disk: "磁盘空间不足", worker_lost: "实例失联", cancelled: "任务取消", unknown: "未知异常", conflicting: "多条线索需核对"};
  const colors = ["#4caa85", "#71a0d0", "#d58a7b", "#ceb278", "#a090bf", "#78b0b4"];
  Object.assign(reasons, {gemini_no_image: "Gemini 未返回图片", connection_failed: "服务连接失败", invalid_image: "图片输入无效"});
  const state = {view: "overview", session: null, timezone: "Asia/Shanghai", interval: 5000, busy: false, generation: 0, requestIds: {jobs: 0, users: 0, trends: 0}, names: new Map(), jobParams: {}, userParams: {}, trendParams: {}, cursors: [null], jobPage: 0, nextCursor: null, userPage: 1, recentStatus: "terminal", recentOwner: "", recent: [], pendingRecent: null, detailId: null, detailReturn: null, snapshot: null, overviewChartAt: 0, toastTimer: null};
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }
  function button(text, callback, cls = "link") {
    const node = el("button", cls, text); node.type = "button"; node.addEventListener("click", callback); return node;
  }
  function safeValue(value) { return value === null || value === undefined || value === "" ? "—" : String(value); }
  function num(value, digits = 0) { return value === null || value === undefined || !Number.isFinite(Number(value)) ? "—" : Number(value).toLocaleString("zh-CN", {maximumFractionDigits: digits}); }
  function pct(value, ratio = false) { return value === null || value === undefined ? "—" : `${num(Number(value) * (ratio ? 100 : 1), 1)}%`; }
  function duration(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value)) || value < 0) return "—";
    if (value < 60) return `${num(value, 1)} 秒`;
    if (value < 3600) return `${Math.floor(value / 60)} 分 ${Math.floor(value % 60)} 秒`;
    return `${num(value / 3600, 1)} 小时`;
  }
  function bytes(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
    if (value >= 1024 ** 4) return `${num(value / 1024 ** 4, 1)} TiB`;
    if (value >= 1024 ** 3) return `${num(value / 1024 ** 3, 1)} GiB`;
    return `${num(value / 1024 ** 2, 1)} MiB`;
  }
  function date(value, full = false) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
    return new Intl.DateTimeFormat("zh-CN", {timeZone: state.timezone, ...(full ? {year: "numeric"} : {}), month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"}).format(new Date(Number(value) * 1000));
  }
  function badge(value, fallback) { return el("span", `badge ${Object.hasOwn(labels, value) ? value : "unknown"}`, labels[value] || fallback || "未知"); }
  function notice(message) { $("global-notice").textContent = message; $("global-notice").hidden = !message; }
  function toast(message, error = false) {
    clearTimeout(state.toastTimer); $("toast").textContent = message; $("toast").className = `toast${error ? " error" : ""}`; $("toast").hidden = false;
    state.toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4000);
  }
  function clearSensitive() {
    state.generation += 1; state.names.clear(); state.recent = []; state.snapshot = null; state.pendingRecent = null;
    document.querySelectorAll(".view").forEach(node => node.replaceChildren()); $("detail-content").replaceChildren();
  }
  async function api(path, params = {}, options = {}) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) if (value !== "" && value !== null && value !== undefined) query.set(key, String(value));
    const response = await fetch(`/api/${path}${query.size ? `?${query}` : ""}`, {credentials: "same-origin", cache: "no-store", ...(path === "overview" || path === "session" ? {signal: AbortSignal.timeout(15000)} : {}), ...options});
    if (response.status === 401 || response.status === 403) {
      clearSensitive(); location.replace("/login?expired=1"); throw new Error("管理员会话已失效");
    }
    if (!response.ok) {
      let payload = {}; try { payload = await response.json(); } catch (_) { /* Only controlled local text is displayed below. */ }
      const message = response.status === 400 ? "查询条件无效，请检查时间范围或缩小导出范围。" : response.status === 429 ? "请求过于频繁，请稍后再试。" : response.status === 404 ? "未找到该任务，可能尚未同步。" : response.status === 503 ? "采集数据暂时不可用，服务会自动重试。" : "请求失败，请稍后重试。";
      const cause = new Error(message); cause.code = payload.error; cause.status = response.status; throw cause;
    }
    return options.raw ? response : response.json();
  }
  async function copy(text) {
    if (navigator.clipboard) {
      try { await navigator.clipboard.writeText(String(text)); toast("已复制"); return; }
      catch (_) { /* Internal HTTP and browser permissions may require the fallback. */ }
    }
    const previous = document.activeElement;
    const field = document.createElement("textarea");
    field.value = String(text); field.setAttribute("readonly", "");
    field.style.position = "fixed"; field.style.opacity = "0";
    document.body.append(field); field.select();
    try {
      if (!document.execCommand("copy")) throw new Error("copy_denied");
      toast("已复制");
    } catch (_) { toast("浏览器未允许复制，请选中文本后手动复制。", true); }
    finally { field.remove(); if (previous && previous.focus) previous.focus(); }
  }
  function empty(target, message = "暂无符合条件的记录", hint = "可调整筛选条件后重新查询。") {
    const node = el("div", "empty", message); if (hint) node.append(el("small", null, hint)); target.replaceChildren(node);
  }
  function loading(target) { target.replaceChildren(el("div", "loading", "正在读取数据…")); }
  function ownerName(row) { return row.username || state.names.get(String(row.owner_id)) || safeValue(row.owner_id); }
  function ownerLink(row) {
    if (row.username) state.names.set(String(row.owner_id), row.username);
    const wrap = el("div");
    wrap.append(button(ownerName(row), () => goOwner(row.owner_id, ownerName(row)), "link owner-link"));
    wrap.append(el("span", "table-sub mono", `${row.deleted_user ? "已删除 · " : ""}${safeValue(row.owner_id)}`)); return wrap;
  }
  function jobLink(job) {
    const wrap = el("div", "nowrap"); const link = button(job.prompt_id, () => openDetail(job.prompt_id), "link task-id mono"); link.title = job.prompt_id;
    const cp = button("⧉", () => copy(job.prompt_id), "copy-button"); cp.title = "复制任务 ID"; cp.setAttribute("aria-label", "复制任务 ID"); wrap.append(link, cp); return wrap;
  }
  function table(headers, rows, cls = "") {
    const root = el("table", cls); const head = el("thead"); const tr = el("tr");
    headers.forEach(label => tr.append(el("th", null, label))); head.append(tr); root.append(head);
    const body = el("tbody"); rows.forEach(cells => { const row = el("tr"); cells.forEach(value => { const td = el("td"); if (value instanceof Node) td.append(value); else td.textContent = safeValue(value); row.append(td); }); body.append(row); }); root.append(body); return root;
  }
  const channels = {web: "网页授权", api: "直连 API", internal: "内部服务", unknown: "待确认"};
  const operations = {upload:"上传", download:"下载", preview:"预览", task:"重试 / 恢复", prompt:"提交成功", history:"列表", poll:"查询"};
  function sourceBadge(value, suffix = "") {
    const key = Object.hasOwn(channels, value) ? value : "unknown";
    return el("span", `source-tag source-${key}`, channels[key] + suffix);
  }
  function jobSource(job) {
    const node = el("div", "source-list"); node.append(sourceBadge(job.request_source));
    if (job.retry_source) node.append(el("span", "table-sub", "最近重试"), sourceBadge(job.retry_source));
    return node;
  }
  function activeSource(row) {
    const task = state.snapshot?.active_jobs?.find(j => j.prompt_id === row.prompt_id);
    return sourceBadge(task?.retry_source || task?.request_source, task?.retry_source ? " · 重试" : "");
  }
  function ingress(row) {
    const sample = row.ingress;
    const wrap = el("div", "source-list");
    if (!sample || state.snapshot?.alerts?.some(a => a.code === "stale")) {
      wrap.append(el("span", "muted", "入口采样 —")); return wrap;
    }
    for (const key of ["web", "api", "unknown"]) wrap.append(sourceBadge(key, ` ${num(sample.counts[key])}`));
    return wrap;
  }
  const expandedPorts = new Set();
  function recentRequests(row) {
    const details = el("details", "source-recent"); details.open = expandedPorts.has(row.port);
    details.append(el("summary", null, `入口明细 · ${date(row.ingress.at).slice(-8)}`));
    details.addEventListener("toggle", () => {
      if (details.isConnected) { if (details.open) expandedPorts.add(row.port); else expandedPorts.delete(row.port); }
    });
    for (const [at, id, channel, kind] of row.ingress.recent) {
      const line = el("div", "source-list");
      line.append(el("time", null, date(at).slice(-8)), sourceBadge(channel), el("span", null, operations[kind] || "其他"), el("strong", null, state.names.get(String(id)) || id));
      details.append(line);
    }
    return details;
  }
  function releasedPort(job) {
    return job.worker_port != null && job.wait_round > 0 && ['waiting', 'queued'].includes(job.status);
  }
  function jobsTable(target, jobs, active = false) {
    if (!jobs || !jobs.length) return empty(target, active ? "当前没有活动任务" : "暂无符合条件的运行记录", active ? "新提交的任务会在下一次采集后显示。" : "仅显示已同步记录，或调整筛选条件查看更多。");
    const rows = jobs.map(job => {
      const time = el("div", "nowrap mono", date(active ? job.submitted_at : job.finished_at));
      if (!active && !job.finished_at) time.append(el("span", "table-sub", "未记录结束时间"));
      const inspect = button("任务详情 · API 审计", () => openDetail(job.prompt_id));
      inspect.style.display = "block";
      time.append(inspect);
      const ports = el("div", "nowrap mono", `${safeValue(job.ingress_port)} → ${safeValue(job.worker_port)}`);
      if (releasedPort(job)) ports.append(el("span", "table-sub", `上次执行端口已释放 · 第 ${job.wait_round} 轮`));
      const summary = el("div", "summary-cell"); summary.append(el("span", null, job.summary || (job.status === "completed" ? "执行完成" : active ? "当前调度状态" : "未记录明确原因")));
      if (job.error_preview || job.message_note) summary.append(el("span", "error-preview table-sub", job.error_preview || job.message_note));
      const more = button("查看详情 →", () => openDetail(job.prompt_id)); more.style.marginTop = "3px"; summary.append(more);
      return [time, ownerLink(job), jobSource(job), badge(job.status), ports, el("span", "nowrap", duration(active ? job.observed_seconds : job.total_seconds)), summary, jobLink(job)];
    });
    target.replaceChildren(table([active ? "提交时间" : "结束时间", "归属账号 / 用户 ID", "提交来源", "任务结果", "提交 → 执行端口", active ? "连续观测" : "总耗时", "结果说明", "任务 ID"], rows, "recent-table"));
  }
  function metric(label, value, unit = "", caption = "", meter = null, action = null) {
    const card = el("div", `metric-card${action ? " clickable" : ""}`);
    const title = el("div", "metric-label", label); title.append(el("span", "metric-icon", "◈"));
    const body = el("div", "metric-value", value); if (unit) body.append(el("small", null, unit));
    card.append(title, body, el("div", "metric-caption", caption));
    if (meter !== null && meter !== undefined) { const line = el("div", "meter"); const fill = el("span", Number(meter) > 85 ? "warning" : ""); fill.style.width = `${Math.max(0, Math.min(100, Number(meter) || 0))}%`; line.append(fill); card.append(line); }
    if (action) { card.tabIndex = 0; card.setAttribute("role", "button"); card.addEventListener("click", action); card.addEventListener("keydown", event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); action(); } }); }
    return card;
  }
  function instanceState(instance) { return instance.connection === "online" ? instance.work_state || "unknown" : instance.connection || "unknown"; }
  function instanceCards(target, instances) {
    const grid = el("div", "instance-grid");
    instances.forEach(instance => {
      const status = instanceState(instance); const card = el("article", `instance-card ${Object.hasOwn(labels, status) ? status : "unknown"}`);
      const head = el("div", "instance-card-head"); head.append(el("span", "port-title", instance.port), badge(status));
      const metrics = el("div", "instance-stats"); const cpu = el("span", null, "CPU"); cpu.append(el("b", null, pct(instance.cpu_percent))); const ram = el("span", null, "内存"); ram.append(el("b", null, bytes(instance.rss_bytes))); metrics.append(cpu, ram);
      const job = el("div", "instance-job");
      if (instance.prompt_id) { const name = state.names.get(String(instance.owner_id)) || instance.username || instance.owner_id; job.append(button(safeValue(name), () => goOwner(instance.owner_id, name)), document.createTextNode(" · "), button(String(instance.prompt_id).slice(0, 10), () => openDetail(instance.prompt_id), "link mono")); }
      else job.textContent = instance.work_state === "idle" ? "等待接收新任务" : "当前任务 —";
      const foot = el("div", "instance-foot"); foot.append(el("span", null, `PID ${safeValue(instance.pid)}`), el("span", null, `心跳 ${instance.heartbeat_age == null ? "—" : `${num(instance.heartbeat_age, 1)} 秒`}`));
      if (instance.worker_thread && instance.worker_thread !== "unknown") foot.append(badge(instance.worker_thread));
      if (instance.recovery) {
        const phases = {confirming: "复核线程", blocked: "恢复受阻", would_restart: "模拟可重启", stopping: "正在停机", starting_replacement: "启动新进程", probing: "验证执行能力", verified: "恢复验证通过"};
        const {phase, reason} = instance.recovery;
        if (phases[phase]) foot.append(el("span", null, [phases[phase], reason].filter(Boolean).join(" · ")));
      }
      if (instance.draining) foot.append(badge("draining"));
      else if (instance.draining === null) foot.append(el("span", null, "维护标记未知"));
      card.append(head, metrics, ingress(instance));
      if (instance.ingress?.recent?.length && !state.snapshot.alerts?.some(a => a.code === "stale")) card.append(recentRequests(instance));
      if (instance.prompt_id) {
        const origin = el("div", "source-list", "执行中"); origin.append(activeSource(instance)); card.append(origin);
      }
      card.append(job, foot);
      if (instance.anomaly) card.append(el("div", "instance-warning", typeof instance.anomaly === "string" ? instance.anomaly : "状态待核对"));
      grid.append(card);
    }); target.replaceChildren(grid);
  }
  function detailedInstances(instances) {
    const rows = instances.map(row => [el("b", "mono", row.port), badge(row.connection), badge(row.work_state), ingress(row), row.prompt_id ? activeSource(row) : "—", badge(row.worker_thread), row.draining === null ? "未知" : row.draining ? badge("draining") : "—", row.pid, pct(row.cpu_percent), bytes(row.rss_bytes), duration(row.heartbeat_age), row.prompt_id ? jobLink(row) : "—", row.owner_id ? ownerLink(row) : "—", duration(row.observed_seconds), row.anomaly || "—"]);
    const wrap = el("div", "table-container"); wrap.append(table(["端口", "连接状态", "工作状态", "近 60 秒入口", "执行来源", "执行线程", "维护标记", "PID", "CPU / 单核", "RSS 内存", "心跳延迟", "当前任务", "归属账号", "观测执行下限", "异常提示"], rows, "instance-detail-table")); $("instances-detail").replaceChildren(wrap);
  }
  let ioExpanded = false;
  function ioMetric(pressure) {
    const value = pressure?.some?.[0];
    const panel = $("io-panel");
    if (!Number.isFinite(value) || !panel) {
      if (panel) panel.hidden = true;
      return metric("磁盘 I/O 压力", "—", "", "采集暂不可用");
    }
    const card = metric("磁盘 I/O 压力", num(value, 1), "%", "", value, () => {
      ioExpanded = !ioExpanded;
      update();
    });
    card.id = "io-metric";
    card.title = "近 10 秒至少有一个任务等待磁盘读写的时间占比，越低越好";
    card.setAttribute("aria-controls", panel.id);
    card.querySelector(".meter span").classList.toggle("warning", value > 30);
    function update() {
      panel.hidden = !ioExpanded;
      card.setAttribute("aria-expanded", String(ioExpanded));
      card.querySelector(".metric-caption").textContent = `近 10 秒等待占比 · ${ioExpanded ? "收起详情" : "查看详情"}`;
    }
    update();
    return card;
  }
  function renderOverview(snapshot) {
    state.snapshot = snapshot; const host = snapshot.host || {}; const counts = snapshot.counts || {}; const instances = snapshot.instances || [];
    const at = snapshot.resource_last_success_at ?? snapshot.last_success_at?.resources ?? (typeof snapshot.last_success_at === "number" ? snapshot.last_success_at : snapshot.last_success_at?.source ?? null);
    const stale = snapshot.partial || !at || Date.now() / 1000 - at > state.interval / 1000 * 3;
    $("connection-dot").className = `connection-dot ${stale ? "error" : "ok"}`; $("connection-text").textContent = stale ? "数据待更新" : "采集连接正常";
    $("system-dot").className = `status-dot${stale ? " warning" : ""}`; $("system-state").textContent = stale ? "部分数据不可用，请关注采集提示" : "监控采集运行中";
    $("last-updated").textContent = `最近成功采集：${date(at)}`;
    const sync = snapshot.sync || {}; const importing = sync.backfill_complete === false || sync.complete === false || sync.backfill_done === false;
    $("sync-progress").textContent = `${importing ? "历史导入中" : "历史索引已就绪"} · 已索引 ${num(sync.imported)} / 启动时历史 ${num(sync.historical_total)} 条`;
    $("sync-progress").title = `任务提交时间覆盖：${date(sync.coverage_from, true)} — ${date(sync.coverage_to, true)}。新增任务也计入已索引数量；每 ${state.interval / 1000} 秒采集。`;
    const alerts = $("alerts"); alerts.replaceChildren();
    (snapshot.alerts || []).forEach(alert => {
      const message = typeof alert === "string" ? alert : alert.message || alert.summary || alert.code || "监控异常";
      const chip = button(`△ ${message}`, () => { if (alert.prompt_id) openDetail(alert.prompt_id); else if (alert.status) goJobs({status: alert.status, range: "all"}); else if (alert.port) go("instances"); }, `alert-chip${alert.severity === "critical" || alert.level === "error" ? " critical" : ""}`);
      alerts.append(chip);
    });
    if (importing) alerts.append(el("div", "alert-chip", "历史数据尚未导入完成，统计会随同步更新。"));
    if (stale) alerts.append(el("div", "alert-chip", "当前数据可能过期；未知状态不代表空闲或离线。"));
    const disks = host.disks || []; const disk = disks[0] || {}; const otherDisks = disks.length > 1 ? `（另 ${disks.length - 1} 个卷）` : "";
    const diskCaption = disk.total != null ? `共 ${bytes(disk.total)} · 已用 ${pct(disk.percent)} ${otherDisks}` : "磁盘采集不可用";
    const ioFocused = document.activeElement?.id === "io-metric";
    $("overview-metrics").replaceChildren(
      metric("服务器 CPU", num(host.cpu_percent, 1), "%", "全机使用率 · 0–100%", host.cpu_percent),
      metric("内存使用", num(host.memory_percent, 1), "%", `已用 ${bytes(host.memory_used)} / 总量 ${bytes(host.memory_total)} · 可用 ${bytes(host.memory_available)}`, host.memory_percent),
      ioMetric(host.io_pressure),
      metric("磁盘剩余", disk.free == null ? "—" : num(disk.free / 1024 ** 3, 1), disk.free == null ? "" : "GiB", diskCaption, disk.percent),
      metric("排队任务", num(counts.queued), "项", "共享调度队列 · 全局去重", null, () => goJobs({status: "queued", range: "all"})),
      metric("执行任务", num(counts.running), "项", "实例正在执行的任务", null, () => goJobs({status: "running", range: "all"})),
      metric("等待恢复", num(counts.waiting), "项", `云端等待 / 恢复 · Swap ${bytes(host.swap_used)} / ${bytes(host.swap_total)} (${pct(host.swap_percent)})`, null, () => goJobs({status: "waiting", range: "all"}))
    );
    if (ioFocused) $("io-metric")?.focus({preventScroll: true});
    const pressure = host.io_pressure;
    if ($('io-panel')) {
      if (pressure?.some) {
        const averages = values => (values || []).map(n => pct(n)).join(' / ');
        $('io-psi').textContent = `过去 10 秒 / 1 分钟 / 5 分钟 · 部分任务等待 ${averages(pressure.some)} · 全部任务等待 ${averages(pressure.full)}`;
        const rows = (host.io_processes || []).map(p => {
          const worker = instances.find(i => i.port === p.port && i.prompt_id && i.prompt_id === p.prompt_id);
          return [p.name, p.pid, p.port || '其他进程', `${bytes(p.read_bps)}/s`, `${bytes(p.write_bps)}/s`,
            worker?.owner_id ? ownerLink(worker) : '未归属', worker ? jobLink(worker) : '—'];
        });
        $('io-table').replaceChildren(rows.length ? table(['进程','PID','实例','读取','写入','关联用户','关联任务'], rows) :
          el('p','muted',host.io_processes ? '正在采样或本轮无读写增量' : '进程读写指标暂不可用'));
      }
    }
    const online = instances.filter(i => i.connection === "online").length;
    $("instance-online").textContent = `${online} / ${instances.length} 在线`;
    const summary = $("instance-summary"); summary.replaceChildren();
    [["在线", online], ["空闲", instances.filter(i => i.connection === "online" && i.work_state === "idle").length], ["忙碌", instances.filter(i => i.connection === "online" && i.work_state === "busy").length], ["离线 / 失联", instances.filter(i => ["offline", "heartbeat_timeout", "process_exited", "exited", "stale", "unregistered"].includes(i.connection)).length], ["状态待核对", instances.filter(i => !["online", "offline", "heartbeat_timeout", "process_exited", "exited", "stale", "unregistered"].includes(i.connection) || i.connection === "online" && ["unknown", "conflict"].includes(i.work_state)).length], ["排空 / 维护", instances.filter(i => i.draining).length]].forEach(([key, value]) => { const text = el("span", null, key); text.append(el("b", null, num(value))); summary.append(text); });
    instanceCards($("overview-instances"), instances); detailedInstances(instances);
    let hostPanel = $("host-detail-panel");
    if (!hostPanel) {
      hostPanel = el("section", "panel"); hostPanel.id = "host-detail-panel";
      const heading = el("div", "panel-heading"); const title = el("div"); title.append(el("h2", null, "服务器资源明细"), el("p", null, "监测磁盘路径按卷去重；主机总量与实例进程内存分开计算")); heading.append(title);
      const tableWrap = el("div", "table-container"); tableWrap.id = "host-detail-table"; hostPanel.append(heading, tableWrap); $("view-instances").append(hostPanel);
    }
    $("host-detail-table").replaceChildren(table(["资源 / 监测路径", "总容量", "已使用", "可用", "使用率"], [["内存", bytes(host.memory_total), bytes(host.memory_used), bytes(host.memory_available), pct(host.memory_percent)], ["Swap", bytes(host.swap_total), bytes(host.swap_used), host.swap_total != null && host.swap_used != null ? bytes(host.swap_total - host.swap_used) : "—", pct(host.swap_percent)], ...disks.map(volume => [volume.path, bytes(volume.total), bytes(volume.used), bytes(volume.free), pct(volume.percent)])]));
    jobsTable($("active-jobs"), snapshot.active_jobs || [], true);
  }
  function recentFingerprint(rows) { return JSON.stringify(rows.map(row => [row.prompt_id, row.request_source, row.retry_source, row.status, row.finished_at, row.summary, row.error_preview, row.message_state])); }
  function applyRecent(rows, force = false) {
    if (!force && (state.detailId || $("recent-jobs").scrollTop > 5) && state.recent.length && recentFingerprint(rows) !== recentFingerprint(state.recent)) {
      state.pendingRecent = rows; const previous = new Map(state.recent.map(row => [row.prompt_id, recentFingerprint([row])]));
      const count = rows.filter(row => previous.get(row.prompt_id) !== recentFingerprint([row])).length;
      $("recent-new").textContent = `${count || 1} 条记录新增或更新 · 点击更新列表（保留当前浏览位置）`; $("recent-new").hidden = false; return;
    }
    if (recentFingerprint(rows) !== recentFingerprint(state.recent) || !$("recent-jobs").children.length) jobsTable($("recent-jobs"), rows);
    state.recent = rows; state.pendingRecent = null; $("recent-new").hidden = true; $("recent-refreshed").textContent = `记录更新 ${date(Date.now() / 1000)}`;
  }
  async function refreshOverview(force = false) {
    if (state.busy) { if (force) state.refreshQueued = true; return; }
    state.busy = true; $("refresh-button").disabled = true;
    try {
      const generation = state.generation; const recentFilter = `${state.recentStatus}:${state.recentOwner}`; const snapshot = await api("overview");
      if (generation !== state.generation) return;
      renderOverview(snapshot); notice("");
      let rows = snapshot.recent || [];
      if (state.recentStatus !== "terminal" || state.recentOwner) {
        const result = await api("jobs", {status: state.recentStatus, owner_id: state.recentOwner, time_basis: "finished", limit: 20}); rows = result.items || [];
      }
      if (generation === state.generation && recentFilter === `${state.recentStatus}:${state.recentOwner}`) applyRecent(rows, force);
      if (force || Date.now() - state.overviewChartAt > 60000) {
        const range = timeRange({range: "today"});
        const result = await api("series", {...range, grain: "hour", timezone: state.timezone});
        if (generation !== state.generation) return;
        state.overviewChartAt = Date.now(); taskChart($("overview-chart"), result.buckets || []);
        resourceTable($("instances-history"), result.resources?.instances || []);
      }
    } catch (cause) { notice(cause.message || "无法连接监控服务，请检查服务状态。"); $("connection-dot").className = "connection-dot error"; $("connection-text").textContent = "请求失败"; }
    finally { state.busy = false; $("refresh-button").disabled = false; if (state.refreshQueued) { state.refreshQueued = false; if (["overview", "instances"].includes(state.view)) refreshOverview(true); } }
  }
  function zoneDateParts(at = Date.now()) {
    const parts = new Intl.DateTimeFormat("en-CA", {timeZone: state.timezone, year: "numeric", month: "2-digit", day: "2-digit"}).formatToParts(new Date(at));
    return Object.fromEntries(parts.filter(part => part.type !== "literal").map(part => [part.type, part.value]));
  }
  function zoneMidnight(day) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) throw new Error("请选择有效的开始和结束日期。");
    const target = Date.parse(`${day}T00:00:00Z`); if (!Number.isFinite(target)) throw new Error("日期格式无效。");
    let guess = target;
    for (let n = 0; n < 3; n += 1) {
      const parts = new Intl.DateTimeFormat("en-CA", {timeZone: state.timezone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"}).formatToParts(new Date(guess));
      const p = Object.fromEntries(parts.map(part => [part.type, part.value]));
      const local = Date.UTC(Number(p.year), Number(p.month) - 1, Number(p.day), Number(p.hour), Number(p.minute), Number(p.second));
      guess += target - local;
    }
    return guess / 1000;
  }
  function addDays(day, count) { const next = new Date(`${day}T12:00:00Z`); next.setUTCDate(next.getUTCDate() + count); return next.toISOString().slice(0, 10); }
  function today() { const p = zoneDateParts(); return `${p.year}-${p.month}-${p.day}`; }
  function timeRange(values) {
    if (values.from && values.to) return {from: Number(values.from), to: Number(values.to)};
    const to = Date.now() / 1000; const day = today();
    if (values.range === "all") return {};
    if (values.range === "1h") return {from: to - 3600, to};
    if (values.range === "24h") return {from: to - 86400, to};
    if (values.range === "7d" || values.range === "30d") return {from: zoneMidnight(addDays(day, values.range === "7d" ? -6 : -29)), to};
    if (values.range === "custom") {
      const from = zoneMidnight(values.start_date); const end = zoneMidnight(addDays(values.end_date, 1));
      if (from >= end) throw new Error("开始日期不得晚于结束日期。"); return {from, to: end};
    }
    return {from: zoneMidnight(day), to};
  }
  function values(form) { return Object.fromEntries(new FormData(form).entries()); }
  function filters(form, extras = {}) {
    const raw = values(form); const result = {...raw, ...timeRange(raw), ...extras}; delete result.range; delete result.start_date; delete result.end_date; return result;
  }
  function updateCustom(form) { form.querySelectorAll(".custom-date").forEach(node => { node.hidden = form.elements.range.value !== "custom"; }); }
  function setForm(form, params = {}) {
    form.reset(); for (const [key, value] of Object.entries(params)) {
      const field = form.elements.namedItem(key); if (!field || value == null) continue;
      if (field instanceof HTMLSelectElement && !Array.from(field.options).some(option => option.value === String(value))) field.append(new Option(state.names.get(String(value)) || String(value), String(value)));
      field.value = String(value);
    } updateCustom(form);
  }
  function writeRoute(view, params = {}, replace = false) {
    const query = new URLSearchParams(); for (const [key, value] of Object.entries(params)) if (value !== "" && value !== null && value !== undefined) query.set(key, String(value));
    const hash = `#${view}${query.size ? `?${query}` : ""}`;
    if (replace) history.replaceState(null, "", hash); else if (location.hash !== hash) history.pushState(null, "", hash);
  }
  Object.assign(views, workbenchViews);
  function go(view, params = {}) { closeDetail(); writeRoute(view, params); loadRoute(); }
  function goJobs(params) { go("jobs", {range: "24h", ...params}); }
  function goOwner(ownerId, name) {
    if (!ownerId) return;
    if (name) state.names.set(String(ownerId), name);
    const current = state.view === "jobs" ? values($("jobs-filters")) : state.view === "users" ? values($("users-filters")) : {range: "24h"};
    const rangeFields = Object.fromEntries(Object.entries(current).filter(([key]) => ["range", "start_date", "end_date", "status", "time_basis"].includes(key)));
    if (state.view === "jobs" && state.jobParams.from && state.jobParams.to) Object.assign(rangeFields, {from: state.jobParams.from, to: state.jobParams.to});
    goJobs({...rangeFields, owner_id: ownerId});
  }
  function sessionStatus(ok) {
    if (["overview", "instances"].includes(state.view)) return;
    $("connection-dot").className = `connection-dot ${ok ? "ok" : "error"}`;
    $("connection-text").textContent = ok ? "会话已连接" : "会话校验失败";
  }
  async function loadRoute() {
    state.generation += 1;
    const [viewKey, query = ""] = location.hash.slice(1).split("?"); const view = Object.hasOwn(views, viewKey) ? viewKey : "overview";
    const params = Object.fromEntries(new URLSearchParams(query)); state.view = view;
    document.querySelectorAll(".view").forEach(node => { node.hidden = node.id !== `view-${view}`; });
    document.querySelectorAll("nav [data-view]").forEach(node => { node.classList.toggle("active", node.dataset.view === view); if (node.dataset.view === view) node.setAttribute("aria-current", "page"); else node.removeAttribute("aria-current"); });
    $("page-title").textContent = views[view][0]; $("breadcrumb-current").textContent = views[view][0]; $("page-subtitle").textContent = views[view][1]; document.title = `${views[view][0]} · ComfyUI 管理员监控`;
    $("refresh-label").textContent = view === "overview" || view === "instances" ? `每 ${state.interval / 1000} 秒自动刷新` : "筛选条件与浏览位置保留"; notice("");
    sessionStatus(true);
    const workspace = $("view-workbench");
    workspace.hidden = !Object.hasOwn(workbenchViews, view);
    // Unmount on switching: inactive pages must not keep polling or open dialogs.
    if (workspace.dataset.view !== view) workspace.replaceChildren();
    workspace.dataset.view = view;
    if (!workspace.hidden) {
      $("refresh-label").textContent = view === "security" ? "点击刷新获取最新状态" : view === "resources" ? "自动刷新 · 以采样时间为准" : `每 ${view === "uploads" ? 2 : view === "api-management" ? 5 : 10} 秒自动刷新`;
      if (!workspace.firstChild) {
        const frame = el("iframe", "workbench-frame");
        frame.title = views[view][0]; frame.src = view === 'api-management' ? '/administration?embed=1&tab=direct' : `/${view}?embed=1`;
        workspace.append(frame);
      }
      return;
    }
    if (view === "jobs") { setForm($("jobs-filters"), {range: "24h", ...params}); state.jobParams = params; state.cursors = [params.cursor || null]; state.jobPage = 0; await loadJobs(); }
    else if (view === "users") { setForm($("users-filters"), params); state.userPage = Math.max(1, Number(params.page) || 1); await loadUsers(); }
    else if (view === "trends") { setForm($("trends-filters"), params); await loadTrends(); }
    else await refreshOverview(true);
  }
  async function loadJobs() {
    const generation = state.generation; const requestId = ++state.requestIds.jobs; const target = $("jobs-table"); loading(target);
    const report = $("truncation-report");
    report.hidden = true;
    $("jobs-prev").disabled = true; $("jobs-next").disabled = true;
    try {
      const raw = values($("jobs-filters")); const params = filters($("jobs-filters"), {limit: 50, cursor: state.cursors[state.jobPage]});
      if (state.jobParams.from && state.jobParams.to) { params.from = state.jobParams.from; params.to = state.jobParams.to; }
      state.jobParams = {...raw, ...(state.jobParams.from ? {from: state.jobParams.from, to: state.jobParams.to} : {})};
      const result = await api("jobs", params); if (generation !== state.generation || requestId !== state.requestIds.jobs) return;
      if (result.truncations?.length) {
        const groups = result.truncations.map(row => [row.response_model || "无法确认", row.worker_port, num(row.failures)]);
        const summary = el("details"); summary.open = true;
        summary.append(el("summary", "query-meta", `筛选范围内因响应截断失败的任务 · ${num(result.total)} 条`),
          table(["模型", "执行端口", "失败任务数"], groups));
        report.replaceChildren(summary); report.hidden = false;
      }
      if (result.failure_groups?.length && !result.truncations?.length) {
        const summary = el('details');
        const groups = result.failure_groups.map(row => [row.node_type || '未确认节点', reasons[row.reason_code] || row.reason_code || '待核实', row.error_code || '待核实', num(row.failures)]);
        summary.append(el('summary', 'query-meta', '按节点和失败原因统计 · 当前筛选范围内前 30 组'),
          table(['节点类型','原因分类','错误码','失败次数'], groups));
        report.replaceChildren(summary); report.hidden = false;
      }
      jobsTable(target, result.items || []); state.nextCursor = result.next_cursor || null;
      $("jobs-count").textContent = `共 ${num(result.total)} 条记录 · 每页 50 条`; $("jobs-page").textContent = `第 ${state.jobPage + 1} 页`;
      $("jobs-prev").disabled = state.jobPage === 0; $("jobs-next").disabled = !state.nextCursor;
      $("jobs-meta").textContent = `${params.time_basis === "finished" ? "按结束时间" : "按提交时间"}查询 · ${params.from ? `${date(params.from)} — ${date(params.to)}` : "全部时间"} · ${result.partial ? "部分历史尚在导入" : "以最近核对的调度状态为准"}`;
      const owner = raw.owner_id; $("owner-focus").hidden = !owner; $("user-trend-panel").hidden = !owner;
      if (owner) {
        const focus = $("owner-focus"); focus.replaceChildren(); const title = el("div"); title.append(el("strong", null, state.names.get(owner) || owner), el("small", "mono", owner));
        const currentFilters = {...raw, ...(state.jobParams.from ? {from: state.jobParams.from, to: state.jobParams.to} : {})};
        const actions = el("div"); actions.append(button("仅看该用户失败", () => goJobs({...currentFilters, status: "failed"}), "button"), document.createTextNode(" "), button("全部结果", () => goJobs({...currentFilters, status: ""}), "button"), document.createTextNode(" "), button("清除用户筛选", () => goJobs({...currentFilters, owner_id: ""}), "button")); focus.append(title, actions);
        const trendRange = params.from ? {from: params.from, to: params.to} : timeRange({range: "7d"});
        const trend = await api("series", {...trendRange, owner_id: owner, grain: "hour", timezone: state.timezone});
        if (generation === state.generation && requestId === state.requestIds.jobs) taskChart($("user-history-chart"), trend.buckets || []);
      }
    } catch (cause) { if (generation === state.generation && requestId === state.requestIds.jobs) { empty(target, "记录查询失败", cause.message); notice(cause.message); } }
  }
  function lastJobCell(job, abnormal = false) {
    if (!job) return el("span", null, "—");
    if (typeof job !== "object") return el("span", null, "—");
    const wrap = el("div"); const label = abnormal ? job.summary || labels[job.status] || "异常" : `${date(job.finished_at)} · ${labels[job.status] || "未知"}`;
    wrap.append(button(label, () => openDetail(job.prompt_id))); return wrap;
  }
  async function loadUsers() {
    const generation = state.generation; const requestId = ++state.requestIds.users; const target = $("users-table"); loading(target);
    $("users-prev").disabled = true; $("users-next").disabled = true;
    try {
      const params = filters($("users-filters"), {page: state.userPage, limit: 50}); state.userParams = params;
      const result = await api("users", params); if (generation !== state.generation || requestId !== state.requestIds.users) return;
      const rows = (result.items || []).map(user => [ownerLink(user), num(user.submitted), num(user.completed), num(user.failed), num(user.cancelled), num(user.worker_lost), `${num(user.queued)} / ${num(user.running)} / ${num(user.waiting)}`, pct(user.success_rate, true), duration(user.queue_avg), duration(user.queue_p95), duration(user.duration_avg), duration(user.duration_p95), duration(user.occupancy_seconds), lastJobCell(user.last_job), lastJobCell(user.last_abnormal, true)]);
      if (rows.length) target.replaceChildren(table(["用户名 / 稳定 ID", "提交总数", "成功", "失败", "取消", "失联", "当前排队 / 运行 / 等待", "成功率", "平均首次排队", "P95 首次排队", "平均总耗时", "P95 总耗时", "实例占用估算", "最近运行结果", "最近异常"], rows));
      else empty(target, "未找到匹配的用户", "账号全集包含无任务用户；可调整搜索条件。");
      $("users-count").textContent = `共 ${num(result.total)} 位用户 · 向右滚动查看完整指标`; $("users-page").textContent = `第 ${state.userPage} 页`;
      $("users-prev").disabled = state.userPage <= 1; $("users-next").disabled = state.userPage * 50 >= Number(result.total);
    } catch (cause) { if (generation === state.generation && requestId === state.requestIds.users) { empty(target, "用户统计暂不可用", cause.message); notice(cause.message); } }
  }
  function svg(tag, attrs = {}, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag); Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, String(value))); if (text !== undefined) node.textContent = text; return node;
  }
  function chart(target, rows, series, unit = "", options = {}) {
    target.replaceChildren(); if (!rows.length) return empty(target, "暂无趋势数据", "资源历史将在持续采样后显示。");
    const legend = el("div", "chart-legend"); series.forEach((line, index) => { const item = el("span"); const swatch = el("i"); swatch.style.background = line.color || colors[index % colors.length]; item.append(swatch, document.createTextNode(line.label)); legend.append(item); }); target.append(legend);
    const width = Math.max(340, target.clientWidth - 30), height = 228, left = 49, right = 25, top = 19, bottom = 41; const chartWidth = width - left - right, chartHeight = height - top - bottom;
    const canvas = svg("svg", {viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `${series.map(s => s.label).join("、")}趋势，单位${unit || "项"}`});
    const valid = rows.flatMap(row => series.map(line => line.value ? line.value(row) : row[line.key])).filter(value => value !== null && value !== undefined && Number.isFinite(Number(value))).map(Number);
    let maximum = Math.max(options.max || 0, ...valid, 1); if (!options.max) maximum *= 1.12;
    const x = index => left + (rows.length === 1 ? chartWidth / 2 : index / (rows.length - 1) * chartWidth); const y = value => top + chartHeight - Number(value) / maximum * chartHeight;
    for (let index = 0; index <= 4; index += 1) { const yy = top + index * chartHeight / 4; canvas.append(svg("line", {x1: left, y1: yy, x2: width - right, y2: yy, class: "gridline"}), svg("text", {x: left - 9, y: yy + 3, "text-anchor": "end"}, num(maximum * (1 - index / 4), maximum < 10 ? 1 : 0))); }
    canvas.append(svg("text", {x: left, y: 8}, unit));
    const stride = Math.max(1, Math.ceil(rows.length / 7));
    rows.forEach((row, index) => {
      if (index % stride !== 0 && index !== rows.length - 1) return;
      const longRange = rows[rows.length - 1].end - rows[0].start > 36 * 3600;
      const label = new Intl.DateTimeFormat("zh-CN", {timeZone: state.timezone, ...(options.daily ? {month: "2-digit", day: "2-digit"} : {...(longRange ? {month: "2-digit", day: "2-digit"} : {}), hour: "2-digit", minute: "2-digit", hourCycle: "h23"})}).format(new Date(row.start * 1000));
      canvas.append(svg("text", {x: x(index), y: height - 16, "text-anchor": "middle"}, label));
    });
    series.forEach((line, lineIndex) => {
      const color = line.color || colors[lineIndex % colors.length]; let path = "", connected = false;
      rows.forEach((row, index) => {
        const value = line.value ? line.value(row) : row[line.key];
        if (value === null || value === undefined || !Number.isFinite(Number(value))) { connected = false; return; }
        path += `${connected ? "L" : "M"}${x(index).toFixed(2)},${y(value).toFixed(2)} `; connected = true;
      });
      canvas.append(svg("path", {d: path, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round"}));
      if (rows.length <= 32) rows.forEach((row, index) => { const value = line.value ? line.value(row) : row[line.key]; if (value !== null && value !== undefined && Number.isFinite(Number(value))) canvas.append(svg("circle", {cx: x(index), cy: y(value), r: 2.4, fill: color, stroke: "white", "stroke-width": 1})); });
    });
    const hoverLine = svg("line", {x1: 0, y1: top, x2: 0, y2: height - bottom, stroke: "#a3b8a7", "stroke-dasharray": "3 3", visibility: "hidden"}); canvas.append(hoverLine);
    const interaction = svg("rect", {x: left, y: top, width: chartWidth, height: chartHeight, fill: "transparent"});
    const indexAt = event => { const bounds = canvas.getBoundingClientRect(); return Math.max(0, Math.min(rows.length - 1, Math.round(((event.clientX - bounds.left) / bounds.width * width - left) / chartWidth * (rows.length - 1)))); };
    interaction.addEventListener("mousemove", event => { const index = indexAt(event); const row = rows[index]; hoverLine.setAttribute("x1", x(index)); hoverLine.setAttribute("x2", x(index)); hoverLine.setAttribute("visibility", "visible"); const texts = [date(row.start), ...series.map(line => `${line.label}：${line.format ? line.format(line.value ? line.value(row) : row[line.key]) : num(line.value ? line.value(row) : row[line.key], 2)}${unit ? ` ${unit}` : ""}`)]; $("chart-tooltip").textContent = texts.join("\n"); $("chart-tooltip").hidden = false; $("chart-tooltip").style.left = `${Math.min(event.clientX + 14, innerWidth - 265)}px`; $("chart-tooltip").style.top = `${Math.min(event.clientY + 14, innerHeight - 200)}px`; });
    interaction.addEventListener("mouseleave", () => { hoverLine.setAttribute("visibility", "hidden"); $("chart-tooltip").hidden = true; });
    if (options.click) { interaction.style.cursor = "pointer"; interaction.addEventListener("click", event => options.click(rows[indexAt(event)])); }
    canvas.append(interaction); target.append(canvas);
    if (!valid.length) target.append(el("p", "chart-note", "所选范围没有有效资源样本，空缺不代表数值为零。"));
  }
  function taskChart(target, rows, daily = false) {
    chart(target, rows, [{key: "submitted", label: "提交量"}, {key: "completed", label: "成功完成"}, {key: "failed", label: "失败"}, {key: "cancelled", label: "取消"}, {key: "worker_lost", label: "失联"}], "项", {daily, click: row => goJobs({range: "all", from: row.start, to: row.end, time_basis: "finished", status: "terminal"})});
  }
  function chartPanel(title, caption) { const panel = el("section", "panel"); const heading = el("div", "panel-heading"); const text = el("div"); text.append(el("h2", null, title), el("p", null, caption)); heading.append(text); const body = el("div", "chart"); panel.append(heading, body); $("trends-charts").append(panel); return body; }
  function rate(value) { const root = el("div", "rate-bar"); const track = el("span", "rate-track"); const fill = el("span"); fill.style.width = `${Math.min(100, Math.max(0, (Number(value) || 0) * 100))}%`; track.append(fill); root.append(track, el("b", null, pct(value, true))); return root; }
  function resourceTable(target, instances) {
    if (!instances.length) return empty(target, "尚无实例历史样本", "仅展示监控实际观测的时间，启动前的实例占用无法回填。");
    target.replaceChildren(table(["实例端口", "忙碌率", "在线率", "采样覆盖率", "观测忙碌时间", "有效在线时间", "未知时间", "平均 CPU / 单核", "平均 RSS"], instances.map(instance => [el("b", "mono", instance.port), rate(instance.busy_rate), rate(instance.online_rate), rate(instance.coverage), duration(instance.busy_seconds), duration(instance.online_seconds), duration(instance.unknown_seconds), pct(instance.cpu_percent), bytes(instance.rss_bytes)])));
  }
  async function loadTrends() {
    const generation = state.generation; const requestId = ++state.requestIds.trends; $("trends-charts").replaceChildren(el("div", "loading", "正在计算趋势…"));
    try {
      const params = filters($("trends-filters"), {timezone: state.timezone}); state.trendParams = params;
      const result = await api("series", params); if (generation !== state.generation || requestId !== state.requestIds.trends) return;
      const rows = result.buckets || []; const summary = result.summary || {}; const resources = result.resources || {}; const samples = resources.buckets || []; const daily = params.grain === "day";
      $("trend-summary").replaceChildren(metric("任务提交", num(summary.submitted), "项", "所选范围按提交时间"), metric("活跃用户", num(summary.active_users), "人", "有任务提交的不同用户"), metric("成功率", summary.success_rate == null ? "—" : num(summary.success_rate * 100, 1), "%", "按提交批次，排除取消与未结束"), metric("平均首次排队", duration(summary.queue_avg), "", `P95 ${duration(summary.queue_p95)}`), metric("平均端到端耗时", duration(summary.duration_avg), "", `P95 ${duration(summary.duration_p95)}`), metric("实例占用估算", duration(resources.owner_seconds), "", params.owner_id ? "所选用户实际采样占用" : "全体用户实际采样占用"));
      $("trends-charts").replaceChildren();
      taskChart(chartPanel("任务提交与结束吞吐", "提交按 submitted_at，终态按 finished_at；点击图表查询结束任务"), rows, daily);
      chart(chartPanel("活跃用户", "每桶有提交的不同用户；跨桶汇总重新去重"), rows, [{key: "active_users", label: "活跃用户"}], "人", {daily});
      chart(chartPanel("首次排队耗时", "按提交批次；不代表多轮恢复的累计排队时间"), rows, [{key: "queue_avg", label: "平均"}, {key: "queue_p95", label: "P95"}], "秒", {daily});
      chart(chartPanel("端到端耗时", "从提交至结束，包含排队、云端等待与交付时间"), rows, [{key: "duration_avg", label: "平均"}, {key: "duration_p95", label: "P95"}], "秒", {daily});
      chart(chartPanel("全局并发与队列", "全机 · 时间加权均值；云端等待与执行分开统计"), samples, [{key: "queued", label: "排队"}, {key: "running", label: "执行"}, {key: "waiting", label: "等待恢复"}], "项", {daily});
      chart(chartPanel("全局队列采样峰值", "全机 · 每桶已采样的最大队列深度"), samples, [{key: "queued_peak", label: "排队峰值"}, {key: "running_peak", label: "执行峰值"}, {key: "waiting_peak", label: "等待峰值"}], "项", {daily});
      chart(chartPanel("服务器 CPU", "全机 · 加权平均与采样峰值；空档断线"), samples, [{key: "cpu_percent", label: "平均 CPU"}, {key: "cpu_peak", label: "CPU 峰值"}], "%", {max: 100, daily});
      chart(chartPanel("内存使用率", "全机 · 有效采样期间的平均与峰值"), samples, [{key: "memory_percent", label: "平均使用率"}, {key: "memory_peak", label: "使用率峰值"}], "%", {max: 100, daily});
      chart(chartPanel("磁盘剩余空间", "全机 · 被监测磁盘卷剩余容量合计"), samples, [{key: "disk_free", label: "磁盘可用", value: row => row.disk_free == null ? null : row.disk_free / 1024 ** 3}], "GiB", {daily});
      chart(chartPanel("可用内存", "全机 · 时间加权平均可用内存"), samples, [{key: "memory_available", label: "可用内存", value: row => row.memory_available == null ? null : row.memory_available / 1024 ** 3}], "GiB", {daily});
      const ports = (resources.instances || []).map(instance => instance.port);
      chart(chartPanel("各实例忙碌率", "忙碌秒数 / 在线且忙闲可判定秒数"), samples, ports.map(port => ({label: String(port), value: row => { const found = row.instances?.find(instance => instance.port === port); return found?.busy_rate == null ? null : found.busy_rate * 100; }})), "%", {max: 100, daily});
      chart(chartPanel("各实例在线率", "在线秒数 / 可判定连接状态秒数"), samples, ports.map(port => ({label: String(port), value: row => { const found = row.instances?.find(instance => instance.port === port); return found?.online_rate == null ? null : found.online_rate * 100; }})), "%", {max: 100, daily});
      chart(chartPanel("采样覆盖率", "可判定时间 / 实际经过时间；不把未来时间计入分母"), samples, [{label: "主机覆盖率", value: row => row.coverage == null ? null : row.coverage * 100}, ...ports.map(port => ({label: String(port), value: row => { const found = row.instances?.find(instance => instance.port === port); return found?.coverage == null ? null : found.coverage * 100; }}))], "%", {max: 100, daily});
      resourceTable($("trend-instances"), resources.instances || []);
      const notices = [];
      if (result.partial || resources.partial) notices.push("部分数据尚未覆盖所选范围；请结合采样覆盖率与历史导入状态阅读。");
      if (resources.precision_limited) notices.push(`边界精度受限：历史数据仅剩整小时聚合，已排除无法准确拆分的边界小时。实际资源覆盖 ${date(resources.coverage_start)} — ${date(resources.coverage_end)}。`);
      notice(notices.join(" "));
    } catch (cause) { if (generation === state.generation && requestId === state.requestIds.trends) { empty($("trends-charts"), "趋势查询失败", cause.message); notice(cause.message); } }
  }
  function detailSection(title, fields) {
    const section = el("section", "detail-section"); section.append(el("h3", null, title)); const grid = el("dl", "detail-grid");
    fields.forEach(([key, value]) => { const item = el("div", "detail-item"); item.append(el("dt", null, key)); const dd = el("dd"); if (value instanceof Node) dd.append(value); else dd.textContent = safeValue(value); item.append(dd); grid.append(item); }); section.append(grid); return section;
  }
  async function openDetail(promptId) {
    state.detailReturn = document.activeElement; state.detailId = promptId; $("task-detail").hidden = false; $("task-detail").scrollTop = 0; $("detail-content").scrollTop = 0; $("detail-backdrop").hidden = false; document.body.style.overflow = "hidden"; loading($("detail-content")); $("detail-close").focus();
    try {
      const result = await api(`jobs/${encodeURIComponent(promptId)}`); if (state.detailId !== promptId) return; const job = result.item || result.job || result;
      const content = $("detail-content"); content.replaceChildren(); const top = el("div", "detail-status"); top.append(badge(job.status), jobSource(job), el("span", "muted", `核对 ${date(job.last_checked_at)}`)); content.append(top, el("p", "detail-id mono", job.prompt_id));
      const actions = el("div", "detail-actions");
      const diagnostic = {request_source: job.request_source, retry_source: job.retry_source, prompt_id: job.prompt_id, owner_id: job.owner_id, username: job.username, status: job.status, submitted_at: job.submitted_at, started_at: job.started_at, finished_at: job.finished_at, ingress_port: job.ingress_port, worker_port: job.worker_port, wait_round: job.wait_round, reason_code: job.reason_code, node_id: job.node_id, node_type: job.node_type, provider: job.provider, error_code: job.error_code, summary: job.summary, suggestion: job.suggestion, diagnostic_source: job.diagnostic_source, last_checked_at: job.last_checked_at};
      Object.assign(diagnostic, {error_message: job.error_message, message_state: job.message_state, exception_type: job.exception_type});
      if (job.failure_stage) Object.assign(diagnostic, {failure_stage: job.failure_stage, submission_status: job.submission_status, retry_advice: job.retry_advice});
      actions.append(button("⧉ 复制任务 ID", () => copy(job.prompt_id), "button"), button("⧉ 复制脱敏诊断", () => copy(JSON.stringify(diagnostic, null, 2)), "button"), button("查看该用户历史 →", () => goOwner(job.owner_id, job.username), "button")); content.append(actions);
      const diagnosis = el("div", `diagnosis${job.status === "completed" ? " success" : ""}`); diagnosis.append(el("p", null, job.summary || (job.status === "completed" ? "执行完成" : "未记录明确原因"))); if (job.suggestion) diagnosis.append(el("p", "suggestion", job.suggestion)); content.append(diagnosis);
      if (job.status === "failed") {
        if (job.failure_stage) content.append(detailSection('故障定位', [['失败阶段',job.failure_stage],['本次节点受理状态',job.submission_status],['处理方式',job.retry_advice]]));
        const error = el("section", "error-detail"); error.append(el("h3", null, "错误消息"));
        if (job.error_message) {
          error.append(button("⧉ 复制错误消息", () => copy(job.error_message), "button"), el("pre", "error-message", job.error_message));
          if (job.message_state === "redacted") error.append(el("p", "table-sub", "消息中的敏感内容已脱敏。"));
        } else if (job.failure_stage && job.summary) error.append(el('p', null, job.summary));
        else error.append(el("p", null, job.message_note || "未找到可展示的错误消息。"));
        content.append(error);
      }
      {
        const audit = el("section", "detail-section");
        audit.append(el("h3", null, "供应商 API 审计 · 最近 100 条"));
        if (!job.provider_audit?.length) {
          const note = job.diagnostic_source === "legacy" ? "历史归档未导入供应商审计记录。"
            : job.provider_audit == null ? "暂时无法读取审计记录，请稍后重试。"
            : "此任务暂无供应商审计记录。审计启用前未保存的响应无法补录，空记录也不能证明供应商未受理。";
          audit.append(el("p", "evidence-note", note));
        }
        const older = el("details");
        if (job.provider_audit?.length > 3) older.append(el("summary", "link", `查看其余 ${job.provider_audit.length - 3} 条调用记录`));
        for (const [index, row] of (job.provider_audit || []).entries()) {
          const card = el("div", "cloud-call");
          const stage = {request:"请求", poll:"查询", download:"下载", upload:"上传", stream:"流式请求"}[row.stage];
          card.append(el("b", null, `节点 ${row.node} · ${row.node_type || row.provider} · ${stage || row.method}`));
          const info = [date(row.recorded_at, true), row.method, row.http ? `HTTP ${row.http}` : row.transport,
            row.status, row.code && `业务码 ${row.code}`, row.reason, row.fields?.join(", "), row.model,
            row.repeats && `另有 ${row.repeats} 次相同响应`];
          card.append(el("p", null, info.filter(Boolean).join(" · ")));
          if (row.request_id) card.append(el("div", null, `Request ID ${row.request_id}`));
          if (row.task_id) card.append(el("div", null, `返回 ID ${row.task_id}`));
          const usage = Object.entries(row).filter(([k]) => k.endsWith("_tokens") || k.endsWith("TokenCount"));
          if (usage.length) card.append(el("div", null, usage.map(([k,v]) => `${k} ${v}`).join(" · ")));
          (index < 3 ? audit : older).append(card);
        }
        if (older.childElementCount) audit.append(older);
        content.append(audit);
      }
      content.append(detailSection("任务归属与执行", [["归属账号", ownerLink(job)], ["用户 ID", job.owner_id], ["提交端口", job.ingress_port], [releasedPort(job) ? "上次执行端口（已释放）" : "可确认执行端口", job.worker_port], ["挂起 / 恢复轮次", job.wait_round], ["最终执行结果", labels[job.status] || "未知"]]));
      content.append(el("p", "evidence-note", job.attribution_note || "归属账号可核实，实际操作者未记录。执行端口仅为最新已知记录，不代表多轮执行的完整分布。"));
      if (job.cancel_requests?.length) {
        const rows = job.cancel_requests.map(r => [date(r.requested_at, true),
          `${r.is_admin ? "管理员" : "账号"} ${r.username ? r.username + " · " : ""}${r.actor_id} · ${r.route} · 来源 ${safeValue(r.peer)} · 入口 ${safeValue(r.ingress_port)} · 执行 ${safeValue(r.worker_port)} · 请求时 ${labels[r.previous_status] || r.previous_status}`]);
        content.append(detailSection("取消请求（最近 100 条）", rows));
      } else if (job.status === "cancelled") {
        content.append(el("p", "evidence-note", job.cancel_audit_unavailable ? "取消记录暂不可用" : "未记录到取消请求来源"));
      }
      if (job.api_recovery?.length) {
        const states = {pending: "待处理", recovered: "已恢复到历史记录", failed: "恢复失败", ignored: "未启动恢复"};
        content.append(detailSection("云端视频恢复", job.api_recovery.map(r =>
          [`节点 ${r.node_id} · ${r.provider}`, `${r.task_id} · ${states[r.state] || r.state}`])));
      }
      content.append(detailSection("时间信息", [["提交时间", date(job.submitted_at, true)], ["首次执行时间", date(job.started_at, true)], ["结束时间", date(job.finished_at, true)], ["首次排队耗时", duration(job.queue_seconds)], ["端到端耗时", duration(job.total_seconds)], ["最近核对时间", date(job.last_checked_at, true)]]));
      content.append(detailSection("诊断依据", [["失败节点编号", job.node_id], ["可确认节点类型", job.node_type], ["响应模型", job.response_model], ["可确认供应商", job.provider], ["异常类别", reasons[job.reason_code] || job.reason_code], ["异常类型", job.exception_type], ["错误代码", job.error_code], ["诊断来源", {"scheduler_jobs.error:execution_error": "调度任务错误记录", "history.status.messages:execution_error": "ComfyUI 共享执行历史"}[job.diagnostic_source] || job.diagnostic_source]]));
      const cloud = el("section", "detail-section"); cloud.append(el("h3", null, "云端调用线索"));
      if (job.cloud_calls?.length) job.cloud_calls.forEach(call => { const card = el("div", "cloud-call"); const head = el("div"); head.append(el("b", null, `节点 ${safeValue(call.node_id)} · ${safeValue(call.provider)}`), badge(call.state)); card.append(head, el("div", null, `供应商状态：${labels[call.provider_state] || safeValue(call.provider_state)}`)); if (call.summary || call.suggestion || call.hint) card.append(el("p", null, [call.summary, call.suggestion, call.hint].filter(Boolean).join(" "))); if (["submitting", "submission_unknown"].includes(call.state)) card.append(el("p", null, "先核实云端记录及结果，避免重复提交产生费用。")); cloud.append(card); });
      else cloud.append(el("p", "evidence-note", job.cloud_calls_unavailable || job.cloud_calls_available === false ? "云端调用来源暂不可用，任务调度结果仍可查看。" : "未发现可核实的云端调用记录，不据此推断供应商或失败原因。"));
      cloud.append(el("p", "evidence-note", "节点调用线索与任务最终结果分别展示。早期调用失败不覆盖最终成功；成功不代表用户已经下载结果。")); content.append(cloud);
      if (job.source_missing) content.append(el("div", "notice warning", "该任务在源库中已不可见，当前展示最后一次观测到的记录。"));
    } catch (cause) { if (state.detailId === promptId) empty($("detail-content"), "任务详情暂不可用", cause.message); }
  }
  function closeDetail() { state.detailId = null; $("task-detail").hidden = true; $("detail-backdrop").hidden = true; document.body.style.overflow = ""; if (state.detailReturn?.isConnected) state.detailReturn.focus(); state.detailReturn = null; }
  async function exportCSV(kind) {
    try {
      toast("正在准备当前筛选的 CSV…");
      const params = kind === "users" ? {...state.userParams} : {...filters($("jobs-filters")), ...(state.jobParams.from ? {from: state.jobParams.from, to: state.jobParams.to} : {})}; delete params.cursor; delete params.page; delete params.limit;
      const response = await api("export.csv", {...params, kind}, {raw: true}); const blob = await response.blob(); const url = URL.createObjectURL(blob); const anchor = el("a"); anchor.href = url; anchor.download = `${kind === "users" ? "用户统计" : "任务记录"}_${today()}.csv`; document.body.append(anchor); anchor.click(); anchor.remove(); setTimeout(() => URL.revokeObjectURL(url), 10000); toast("CSV 已生成并下载");
    } catch (cause) { toast(cause.message || "导出失败，请缩小筛选范围后重试。", true); }
  }
  async function loadAccountOptions() {
    try {
      let page = 1, total = 1; const found = [];
      while ((page - 1) * 200 < total && page <= 50) { const result = await api("users", {page, limit: 200, sort: "username", direction: "asc"}); total = Number(result.total) || 0; found.push(...(result.items || [])); page += 1; }
      found.forEach(user => state.names.set(String(user.owner_id), user.username || user.owner_id));
      document.querySelectorAll(".user-select, #recent-owner").forEach(select => { const previous = select.value; select.replaceChildren(new Option("全部用户", "")); found.forEach(user => select.append(new Option(`${user.username || user.owner_id}${user.deleted_user ? "（已删除）" : ""}`, user.owner_id))); if (previous && !Array.from(select.options).some(option => option.value === previous)) select.append(new Option(previous, previous)); select.value = previous; });
    } catch (_) { /* Main views show source errors; a failed name refresh must not erase known names. */ }
  }
  async function refreshCurrent() {
    if (Object.hasOwn(workbenchViews, state.view)) { $("view-workbench").firstChild?.contentWindow.location.reload(); return; }
    if (state.view === "overview" || state.view === "instances") await refreshOverview(true);
    else if (state.view === "jobs") await loadJobs(); else if (state.view === "users") await loadUsers(); else await loadTrends();
  }
  function bindEvents() {
    const directView = location.pathname.slice(1);
    if (Object.hasOwn(workbenchViews, directView)) history.replaceState(null, "", `/#${directView}`);
    document.querySelectorAll("nav [data-view]").forEach(link => link.addEventListener("click", event => { event.preventDefault(); go(link.dataset.view); }));
    document.querySelectorAll("[data-go]").forEach(node => node.addEventListener("click", () => go(node.dataset.go)));
    window.addEventListener("popstate", () => { closeDetail(); loadRoute(); }); window.addEventListener("hashchange", () => { if (location.hash.slice(1).split("?")[0] !== state.view) loadRoute(); });
    $("refresh-button").addEventListener("click", refreshCurrent);
    $("logout").addEventListener("click", async () => { try { await api("logout", {}, {method: "POST"}); clearSensitive(); location.replace("/login"); } catch (cause) { toast(cause.message, true); } });
    $("detail-close").addEventListener("click", closeDetail); $("detail-backdrop").addEventListener("click", closeDetail);
    document.addEventListener("keydown", event => {
      if (event.key === "Escape") { closeDetail(); $("chart-tooltip").hidden = true; }
      if (event.key === "Tab" && state.detailId) { const focusable = Array.from($("task-detail").querySelectorAll("button, a, input, select, [tabindex='0']")).filter(node => !node.disabled); const first = focusable[0], last = focusable[focusable.length - 1]; if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); } }
    });
    $("recent-tabs").querySelectorAll("button").forEach(node => node.addEventListener("click", () => { state.recentStatus = node.dataset.status; $("recent-tabs").querySelectorAll("button").forEach(tab => tab.classList.toggle("active", tab === node)); refreshOverview(true); }));
    $("recent-owner").addEventListener("change", event => { state.recentOwner = event.target.value; refreshOverview(true); });
    $("recent-new").addEventListener("click", () => { if (state.pendingRecent) applyRecent(state.pendingRecent, true); });
    ["jobs", "users", "trends"].forEach(view => {
      const form = $(`${view}-filters`); form.elements.range.addEventListener("change", () => updateCustom(form));
      form.addEventListener("submit", event => { event.preventDefault(); try { timeRange(values(form)); go(view, values(form)); } catch (cause) { toast(cause.message, true); } });
    });
    $("jobs-reset").addEventListener("click", () => goJobs({range: "24h"}));
    $("jobs-next").addEventListener("click", () => { if (!state.nextCursor) return; state.cursors.push(state.nextCursor); state.jobPage += 1; writeRoute("jobs", {...state.jobParams, cursor: state.nextCursor}, true); loadJobs(); });
    $("jobs-prev").addEventListener("click", () => { if (state.jobPage <= 0) return; state.cursors.pop(); state.jobPage -= 1; writeRoute("jobs", {...state.jobParams, cursor: state.cursors[state.jobPage]}, true); loadJobs(); });
    $("users-next").addEventListener("click", () => { state.userPage += 1; writeRoute("users", {...values($("users-filters")), page: state.userPage}, true); loadUsers(); });
    $("users-prev").addEventListener("click", () => { state.userPage = Math.max(1, state.userPage - 1); writeRoute("users", {...values($("users-filters")), page: state.userPage}, true); loadUsers(); });
    $("jobs-export").addEventListener("click", () => exportCSV("jobs")); $("users-export").addEventListener("click", () => exportCSV("users"));
    document.querySelectorAll(".port-select").forEach(select => { for (let port = 8180; port <= 8187; port += 1) select.append(new Option(String(port), String(port))); });
    Object.entries(reasons).forEach(([key, label]) => $("reason-filter").append(new Option(label, key)));
    document.querySelectorAll("input[type=date]").forEach(input => { input.value = today(); });
  }
  async function boot() {
    try {
      state.session = await api("session"); state.timezone = state.session.timezone || "Asia/Shanghai"; state.interval = Math.max(1000, Number(state.session.refresh_seconds || 5) * 1000);
      $("admin-name").textContent = state.session.user?.username || "管理员"; $("demo-badge").hidden = !state.session.demo; $("timezone-label").textContent = state.timezone;
      if (state.session.demo) document.title = `演示数据 · ${document.title}`;
      bindEvents(); loadAccountOptions(); await loadRoute();
      const tick = async () => {
        if (!document.hidden) {
          if (state.view === "overview" || state.view === "instances") await refreshOverview();
          else {
            try { await api("session"); sessionStatus(true); }
            catch { sessionStatus(false); }
          }
        }
        setTimeout(tick, state.interval);
      }; setTimeout(tick, state.interval);
      document.addEventListener("visibilitychange", () => { if (!document.hidden && (state.view === "overview" || state.view === "instances")) refreshOverview(); });
    } catch (cause) { notice(cause.message || "无法连接监控服务，请刷新页面重试。"); }
  }
  boot();
})();
