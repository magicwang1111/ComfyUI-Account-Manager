"use strict";
const $ = (s) => document.querySelector(s),
  page = $("article");
let data,
  tab = "设备审批",
  ip = "",
  uid = "";
function el(parent, tag, text = "") {
  const n = document.createElement(tag);
  n.textContent = text;
  parent.append(n);
  return n;
}
function error(e) {
  $("#notice").textContent = e.message;
}
function btn(parent, text, fn, danger = false) {
  const n = el(parent, "button", text);
  if (danger) n.className = "danger";
  n.onclick = async () => {
    n.disabled = true;
    try {
      await fn();
    } catch (e) {
      error(e);
    } finally {
      n.disabled = false;
    }
  };
  return n;
}
async function api(body) {
  const r = await fetch(
    "/api/security?ip=" + encodeURIComponent(ip),
    body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {},
  );
  if (r.status === 401) {
    location.href = "/login";
    throw Error("请重新登录");
  }
  const j = await r.json();
  if (!r.ok) throw Error(j.error || "请求失败");
  return j;
}
async function act(action, params = {}, message = "确认执行此操作？") {
  if (!confirm(message)) return;
  await api({ action, ...params });
  await load();
  $("#notice").textContent = "操作已记录";
}
const policy = (id) => data.policies[id] || { body: {}, version: 0 };
const save = (id, changes, msg) =>
  act("policy", { uid: id, version: policy(id).version, changes }, msg);
const names = {
  mode: "运行模式",
  allow: "允许 IP / CIDR",
  deny: "拒绝 IP / CIDR",
  proxies: "可信代理",
  disabled: "禁止登录",
  devices: "要求可信设备",
  max_devices: "可信设备上限",
  max_sessions: "会话上限",
  requests: "每日设备申请上限",
  pending_minutes: "申请有效分钟",
  temp_hours: "临时授权小时",
  days: "长期授权天数",
  idle_days: "闲置失效天数",
  bind_ip: "设备固定 IP",
  programmatic_api_enabled: "全局开放外部程序化访问（仍需账号授权）",
  program: "允许本账号程序化访问",
  web_submit: "网页提交",
  web_upload: "上传素材",
  web_history: "本人任务和历史",
  web_view: "预览和下载",
  cooldown: "每分钟失败冷却阈值",
  failures: "十分钟失败封禁阈值",
  account_failures: "账号失败阈值",
  accounts: "多账号阈值",
  ban_minutes: "封禁分钟",
  retention: "审计保留天数",
  ws: "WebSocket 上限",
  uploads: "上传并发",
  streams: "视频并发",
  idle_seconds: "普通空闲连接秒数",
  idle_hard: "空闲连接上限",
  routes: "允许的扩展路由",
  rpm: "每实例普通接口每分钟",
  static_rpm: "每实例静态资源每分钟",
  admin_rpm: "每实例管理请求每分钟",
};
function settings() {
  const pick = el(page, "select");
  pick.add(new Option("全局策略", ""));
  for (const [id, u] of Object.entries(data.accounts))
    pick.add(new Option(u.username, id));
  pick.value = uid;
  pick.onchange = () => {
    uid = pick.value;
    render();
  };
  el(
    page,
    "p",
    "列表每行一项。空白允许列表不增加限制。观察模式仍执行手动暂停、账号禁用、来源限制和登录冷却。",
  );
  const changes = {};
  const p = { ...data.defaults, ...policy("").body, ...policy(uid).body };
  for (const [k, title] of Object.entries(names)) {
    if (
      !(k in p) ||
      (uid &&
        [
          "mode",
          "proxies",
          "programmatic_api_enabled",
          "retention",
          "routes",
        ].includes(k)) ||
      (!uid && ["disabled", "program"].includes(k))
    )
      continue;
    const v = p[k],
      row = el(page, "label", title),
      input = el(
        row,
        k === "mode" ? "select" : typeof v === "object" ? "textarea" : "input",
      );
    if (k === "mode") {
      for (const [key, t] of Object.entries({
        observe: "观察",
        enforce: "正式拦截",
        emergency: "紧急管控",
      }))
        input.add(new Option(t, key));
      input.value = v;
    } else if (typeof v === "boolean") {
      input.type = "checkbox";
      input.checked = v;
    } else if (typeof v === "number") {
      input.type = "number";
      input.min = 0;
      input.value = v;
    } else input.value = Array.isArray(v) ? v.join("\n") : JSON.stringify(v);
    input.oninput = () => {
      changes[k] = () =>
        typeof v === "boolean"
          ? input.checked
          : typeof v === "number"
            ? input.valueAsNumber
            : Array.isArray(v)
              ? input.value
                  .split("\n")
                  .map((x) => x.trim())
                  .filter(Boolean)
              : typeof v === "object"
                ? JSON.parse(input.value)
                : input.value;
    };
  }
  btn(page, "保存更改", () =>
    save(
      uid,
      Object.fromEntries(
        Object.entries(changes).map(([k, read]) => [k, read()]),
      ),
      `保存 ${Object.keys(changes).length} 项策略？`,
    ),
  );
}
const time = (t) => new Date(t * 1000).toLocaleString();
function table(rows, fields, actions) {
  const grid = el(page, "table"),
    head = el(grid, "tr");
  for (const label of Object.values(fields)) el(head, "th", label);
  if (actions) el(head, "th", "操作");
  for (const r of rows) {
    const tr = el(grid, "tr");
    for (const key of Object.keys(fields)) {
      const td = el(tr, "td"),
        v = r[key];
      if (key === "ip" && v)
        btn(td, v, () => {
          ip = v;
          tab = "安全事件";
          return load();
        });
      else
        td.textContent = ["last", "at", "until", "created"].includes(key)
          ? time(v)
          : key === "uid"
            ? data.accounts[v]?.username || v
            : (v ?? "—");
    }
    if (actions) actions(el(tr, "td"), r);
  }
  if (!rows.length) el(page, "p", "暂无记录");
}
function render() {
  page.replaceChildren();
  $("nav").replaceChildren();
  for (const t of [
    "设备审批",
    "可信设备",
    "在线会话",
    "IP 限制",
    "安全事件",
    "安全策略",
    ...(data.routes ? ["路由清单"] : []),
  ]) {
    const b = btn($("nav"), t, () => {
      tab = t;
      render();
    });
    if (t === tab) b.className = "selected";
  }
  if (tab === "安全策略") return settings();
  if (tab === "安全事件") {
    if (ip) {
      btn(page, ip + " × 清除筛选", () => {
        ip = "";
        return load();
      });
      btn(page, "限制新登录 30 分钟", () => act("ban", { id: ip }));
      btn(page, "撤销该来源会话", () => act("logout_ip", { id: ip }));
    }
    return table(data.events, {
      at: "时间",
      kind: "事件",
      name: "账号 / 操作人",
      ip: "来源",
      peer: "TCP 对端",
      port: "端口",
      detail: "详情",
    });
  }
  if (tab === "在线会话")
    return table(
      data.sessions,
      {
        name: "账号",
        device: "设备",
        ip: "登录来源",
        ports: "端口",
        last: "最近活动",
        until: "到期",
      },
      (td, r) => {
        btn(td, "下线", () => act("logout", { id: r.id }));
        btn(td, "账号全部下线", () => act("logout_user", { uid: r.uid }), true);
      },
    );
  if (tab === "IP 限制") {
    el(
      page,
      "p",
      "临时限制只阻止新登录。固定地址、网段和可信代理在安全策略设置。",
    );
    return table(data.bans, { ip: "限制来源", until: "到期" }, (td, r) =>
      btn(td, "解除", () => act("unban", { id: r.ip })),
    );
  }
  if (tab === "路由清单")
    return table(data.routes, {
      port: "端口",
      route: "方法和路径",
      category: "分类",
    });
  const waiting = tab === "设备审批";
  table(
    data.devices.filter((r) =>
      waiting
        ? r.state === "pending" && r.until > Date.now() / 1000
        : r.state !== "pending",
    ),
    {
      name: "账号",
      label: "设备",
      ip: "申请来源",
      id: "申请编号",
      state: "状态",
      created: "申请时间",
      until: "到期",
      scope: "网段",
      note: "备注",
    },
    (td, r) => {
      if (waiting) {
        for (const [op, title] of [
          ["approve", "长期批准"],
          ["temporary", "临时批准"],
        ])
          btn(td, title, () => {
            const scope = prompt("限制 IP 或 CIDR，空格分隔，留空不限", "");
            if (scope === null) return;
            const note = prompt("设备归属备注", "");
            if (note !== null)
              return act(
                op,
                { id: r.id, scope, note },
                `已线下核对 ${r.name} 的申请编号和来源？`,
              );
          });
        btn(td, "拒绝", () => act("reject", { id: r.id }), true);
      } else if (["active", "approved"].includes(r.state)) {
        btn(td, "下线", () => act("logout_device", { id: r.id }));
        btn(td, "撤销", () => act("revoke", { id: r.id }), true);
      }
    },
  );
}
async function load() {
  data = await api();
  $("#notice").textContent = "";
  const p = { ...data.defaults, ...policy("").body };
  $("#mode").textContent = {
    observe: "观察模式",
    enforce: "正式拦截",
    emergency: "紧急管控",
  }[p.mode];
  const box = $("#metrics");
  box.replaceChildren();
  const count = (types) =>
    data.counts
      .filter((r) => types.includes(r.kind))
      .reduce((a, r) => a + r.n, 0);
  for (const [k, v] of Object.entries({
    "24 小时登录": count(["login", "unbound_login"]),
    "24 小时失败": count(["failure"]),
    待审批: data.devices.filter(
      (r) => r.state === "pending" && r.until > Date.now() / 1000,
    ).length,
    有效会话: data.sessions.length,
    限制来源: data.bans.length,
  }))
    el(el(box, "div", k), "strong", v);
  const c = $("#controls");
  c.replaceChildren();
  btn(c, "清退普通用户", () => act("logout_staff"));
  btn(c, "撤销全部会话", () => act("logout_all"), true);
  btn(c, "仅管理员访问", () => save("", { mode: "emergency" }), true);
  render();
}
$("#reload").onclick = () => load().catch(error);
load().catch(error);
