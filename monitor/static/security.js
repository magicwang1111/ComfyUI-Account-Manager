"use strict";
const $ = (s) => document.querySelector(s),
  page = $("article");
let data,
  tab,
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
    "/api/security?ip=" + encodeURIComponent(ip) + "&q=" + encodeURIComponent(eventQuery),
    body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {},
  );
  if (r.status === 401) {
    window.top.location.href = "/login";
    throw Error("请重新登录");
  }
  const j = await r.json();
  if (!r.ok) {
    const reasons = {original_mfa_required:'未找到员工重置前的 Google 绑定，请单独核身处理。',second_reviewer_required:'请由另一名管理员复核换机或重置申请。',device_unapproved:'设备授权已变化，请重新核实。',existing_keys_suspended:'该账号尚有暂停使用的旧密钥，请先核对旧授权。',
      certificate_already_registered:'该证书已登记给其他账号。', device_invalid:'申请设备已失效，请重新申请。',
      request_unavailable:'该申请已处理或过期，请刷新。',secure_account_required:'请使用加密管理入口审批。'};
    throw Error(reasons[j.error] || j.error || '请求失败');
  }
  return j;
}
function showSecret(value) {
  const dlg=el(document.body,'dialog');
  el(dlg,'h3','完整 API Key');
  el(dlg,'p','仅通过加密渠道交给本人。窗口将在 45 秒后关闭。');
  const code=el(dlg,'code',value);
  const actions=el(dlg,'div');actions.className='row';
  btn(actions,'复制密钥',async()=>{await navigator.clipboard.writeText(value);dlg.close();$('#notice').textContent='已复制，请及时清理剪贴板。'});
  btn(actions,'关闭',()=>dlg.close());
  const timer=setTimeout(()=>dlg.close(),45000);
  dlg.onclose=()=>{clearTimeout(timer);code.textContent='';value='';dlg.remove()};
  dlg.showModal();
}
async function act(action, params = {}, message = "确认执行此操作？") {
  if (!confirm(message)) return;
  const sensitive = action.startsWith("employee_") || action.startsWith("api_") || action.startsWith("passkey_") ||
    ["approve", "invite", "reset", "cancel_invite", "regenerate"].includes(action) ||
    Object.keys(params.changes || {}).some((k) =>
      [
        "mfa",
        "mtls_proxies", "pause_api_submit", "strict_access", "pause_logins", "allow", "deny", "max_devices",
        "require_mfa",
        "self_enroll",
        "employee_api", "employee_submit", "employee_pause", "employee_inflight", "maintenance_pause", "program",
        "programmatic_api_enabled",
        "proxies",
        "trust_days",
        "disabled", "mfa_attempts",
        "mfa_cooldown",
      ].includes(k),
    );
  if (sensitive) {
    params.otp = prompt("请输入管理员新的 6 位动态码，已使用的验证码不能重用");
    if (!params.otp) return;
  }
  const result = await api({ action, ...params });
  if (action==='api_reveal' && result.secret) showSecret(result.secret);
  else if (result.secret) prompt("请立即保存完整 API Key。关闭后无法再次查看。", result.secret);
  if (result.invite)
    prompt(
      "一次性绑定码，15 分钟有效。仅此一次显示，请经核实的渠道转交。",
      result.invite,
    );
  if (result.recovery) alert(result.recovery.join("\n"));
  await load();
  $("#notice").textContent = "操作已记录";
}
const policy = (id) => data.policies[id] || { body: {}, version: 0 };
const save = (id, changes, msg) =>
  act("policy", { uid: id, version: policy(id).version, changes }, msg);
const names = {
  mtls_proxies: "验证客户端证书的代理（还需加入可信代理）",
  pause_api_submit: "暂停新增 API 提交",
  strict_access: "强制 HTTPS、绑定码、全员 MFA 和设备审批（首次开启清退其他会话、撤销其他设备）",
  pause_logins: "暂停新登录（保留管理后台）",
  mode: "运行模式",
  allow: "允许 IP / CIDR",
  deny: "拒绝 IP / CIDR",
  proxies: "可信代理",
  disabled: "禁止登录并撤销联合注册的设备授权（恢复后需重新申请）",
  devices: "允许记住设备",
  max_devices: "普通用户设备上限",
  max_sessions: "普通用户会话上限",
  mfa: "强制验证范围（已绑定账号始终验证）",
  self_enroll: "允许所有账号首次登录自助扫码（包括管理员）",
  require_mfa: "指定账号强制验证",
  trust_days: "记住设备天数",
  mfa_attempts: "连续错误上限",
  mfa_cooldown: "冷却分钟",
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
          "mtls_proxies", "pause_api_submit", "strict_access", "pause_logins",
          "mode",
          "mfa",
          "self_enroll",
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
        ["mode", "mfa"].includes(k)
          ? "select"
          : typeof v === "object"
            ? "textarea"
            : "input",
      );
    if (k === "mfa") {
      for (const [key, t] of Object.entries({
        all: "所有用户",
        admins: "仅管理员",
        selected: "管理员及指定账号",
      }))
        input.add(new Option(t, key));
      input.value = v;
    } else if (k === "mode") {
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
const time = (t) => t ? new Date(t * 1000).toLocaleString("zh-CN", {
  timeZone: "Asia/Shanghai", hour12: false,
}) : "—";
function table(rows, fields, actions, target=page) {
  const grid = el(target, "table"),
    head = el(grid, "tr");
  for (const label of Object.values(fields)) el(head, "th", label);
  if (actions) el(head, "th", "操作");
  for (const r of rows) {
    const tr = el(grid, "tr");
    for (const key of Object.keys(fields)) {
      const td = el(tr, "td"),
        v = r[key];
      if (key === "name" || key === "username") td.className = "account-name";
      if (key === "ip" && v)
        btn(td, v, () => {
          ip = v;
          tab = "安全事件";
          return load();
        });
      else
        td.textContent = ["last", "at", "until", "created", "expires"].includes(key)
          ? time(v)
          : key === "uid"
            ? data.accounts[v]?.username || v
            : (v ?? "—");
    }
    if (actions) actions(el(tr, "td"), r);
  }
  if (!rows.length) el(target, "p", "暂无记录");
}
let apiOwner = "", eventQuery = "";
const scopeNames = { upload: "上传素材", submit: "提交任意工作流", jobs: "本人任务", history: "本人历史", download: "本人结果" };
function showEvents(query) {
  ip = "";
  eventQuery = query;
  tab = "安全事件";
  return load();
}
function field(box, title, value = "", tag = "input") {
  const input = el(el(box, "label", title), tag);
  input.value = value;
  return input;
}
function choices(box, title, options, selected) {
  const group = el(box, "fieldset");
  el(group, "legend", title);
  const row = el(group, "div");
  row.className = "choices";
  const fields = options.map(([id, text]) => {
    const input = el(el(row, "label", text), "input");
    input.type = "checkbox";
    input.checked = selected.includes(id);
    return [id, input];
  });
  return () => fields.filter(([, input]) => input.checked).map(([id]) => id);
}
function keyForm(devices, key) {
  if (!devices.length) throw Error("请先登记客户端证书");
  page.replaceChildren();
  const owner = apiOwner;
  el(page, "h3", `${key ? "修改" : "创建"} API Key · ${data.accounts[owner].username}`);
  const name = field(page, "密钥名称", key?.label);
  const device = field(page, "固定设备", "", "select");
  for (const d of devices) device.add(new Option(`${d.label} · ${d.fingerprint.slice(-12)}`, d.id));
  if (key) device.value = key.device;
  const networks = field(page, "允许 IP / CIDR（每行一项）", key?.networks.join("\n"), "textarea");
  const lifetime = field(page, "有效期", "", "select");
  if (key) lifetime.add(new Option("保留当前有效期", "keep"));
  lifetime.add(new Option("长期有效，直至撤销", "0"));
  for (const days of [1, 7, 30, 90, 180, 365]) lifetime.add(new Option(`${days} 天`, days));
  lifetime.add(new Option("自定义时间", "date"));
  const date = field(page, "到期时间（本机时区）");
  date.type = "datetime-local";
  lifetime.onchange = () => date.parentNode.hidden = lifetime.value !== "date";
  lifetime.onchange();
  const ports = choices(page, "端口", Array.from({length: 8}, (_, i) => [8180+i, 8180+i]), key?.ports || []);
  const scopes = choices(page, "接口权限", Object.entries(scopeNames), key?.scopes || []);
  el(page, "p", "同账号所有密钥共用原有直连调度额度，默认运行 1、等待 1。修改设备或来源会替换原授权。");
  btn(page, "取消", render);
  btn(page, "确认保存", () => {
    const ips = networks.value.split(/\s+/).filter(Boolean);
    if (!ips.length || !ports().length || !scopes().length || !name.value.trim() || !device.value)
      throw Error("请填写名称、设备、来源，至少选择一个端口和一项接口权限");
    const v = lifetime.value;
    const expires = v === "keep" ? key.expires : v === "date" ? Math.floor(new Date(date.value).getTime()/1000)
      : v === "0" ? null : Math.floor(Date.now()/1000) + Number(v)*86400;
    if (expires !== null && !(expires > Date.now()/1000)) throw Error("请选择未来的到期时间");
    return act(key ? "api_edit" : "api_create", {uid: owner, id: key?.id, label: name.value.trim(),
      device: device.value, networks: ips, ports: ports(), scopes: scopes(), expires});
  });
}
const publicKeyId = r => `am_live_${r.key_id}.••••`;
function reviewApplication(r) {
  page.replaceChildren();
  const owner = data.accounts[r.uid]?.username || r.uid;
  el(page,'h3',`审批 API 申请 · ${owner} / ${r.label}`);
  el(page,'p',`来源 ${r.ip}　入口 ${r.port}　${r.fingerprint ? '证书尾号 '+r.fingerprint.slice(-12) : 'HTTPS 网页申请'}`);
  if(!r.fingerprint) el(page,'p',`登录设备 ${r.platform || '未知'} · 浏览器编号尾号 ${r.browser_id || '未知'}。请私下核对申请人和用途。`);
  el(page,'code',publicKeyId(r));
  const scopes=choices(page,'授权范围（可以减少）',r.scopes.map(s=>[s,scopeNames[s]]),r.scopes);
  const lifetime=field(page,'密钥有效期','','select');
  lifetime.add(new Option('长期有效，直至撤销','0'));
  for(const days of [1,7,30,90,180,365]) lifetime.add(new Option(`${days} 天`,days));
  el(page,'p',r.fingerprint?'批准后员工须在 24 小时内回到原设备领取。':'批准即签发密钥并开启账号权限。请在此处查看并私下交付。全局开关独立控制。');
  const row=el(page,'div');row.className='row';
  btn(row,'返回列表',render);
  btn(row,'批准申请',()=>{
    if(!scopes().length)throw Error('请至少选择一项权限。');
    const expires=Number(lifetime.value)?Math.floor(data.server_time+Number(lifetime.value)*86400):null;
    return act('api_approve_request',{uid:r.uid,id:r.id,scopes:scopes(),expires},`批准 ${owner} 使用 ${r.ip} / ${r.port} 的申请？`);
  });
}
function applicationPanel() {
  const requests=data.api_requests || [];
  const keys=new Map(data.api_keys.map(k=>[k.id,k]));
  const bar=el(page,'div');bar.className='row';
  const search=field(bar,'查询申请');search.placeholder='账号、用途、Key 标识或 IP';
  const filter=field(bar,'状态','','select');
  const names={pending:'待审批', approved:'待领取', claimed:'已领取', rejected:'已拒绝', cancelled:'已取消'};
  filter.add(new Option('全部',''));
  for(const [k,v] of Object.entries(names))filter.add(new Option(v,k));
  btn(bar,'刷新列表',load);
  el(page,'p','核对小数点前的完整编号即可。编号从申请到领取保持一致，轮换后仍沿用。请勿索取密钥正文。');
  const list=el(page,'div');list.className='api-requests';
  function draw(){
    list.replaceChildren();
    const q=search.value.trim().toLowerCase();
    for(const r of requests){
      const owner=data.accounts[r.uid]?.username || r.uid;
      if(filter.value && r.state!==filter.value)continue;
      if(![owner,r.label,r.ip,r.id,publicKeyId(r),r.fingerprint].some(v=>v.toLowerCase().includes(q)))continue;
      const card=el(list,'div'), key=keys.get(r.key_id);
      const line=el(card,'div');line.className='row';
      el(line,'strong',`${owner} · ${r.label}`);
      const status=key ? (key.state==='revoked'?'已撤销':key.state==='paused'?'已暂停':key.expires && key.expires<=data.server_time?'已过期':'有效') : '';
      const stage=!r.fingerprint && ({approved:'待管理员签发',claimed:'已签发'})[r.state];
      el(line,'b',(stage || names[r.state])+(status?' / '+status:''));
      el(line,'small',time(r.created));
      const idLine=el(card,'div');idLine.className='row';
      el(idLine,'code',publicKeyId(r));
      btn(idLine,'复制标识',async()=>{const text=publicKeyId(r).split('.')[0];if(!navigator.clipboard)return prompt('复制标识',text);await navigator.clipboard.writeText(text);$('#notice').textContent='已复制核对标识';});
      el(card,'div',`${r.ip}　端口 ${r.port}　${r.fingerprint ? '设备证书尾号 '+r.fingerprint.slice(-12) : 'HTTPS 网页申请'}`);
      if(!r.fingerprint){
        el(card,'div',`${r.platform || '未知系统'} · 浏览器编号尾号 ${r.browser_id || '未知'}`);
        if(!data.issuance_disabled && key?.managed && key.state!=='revoked')btn(card,'查看完整密钥',()=>act('api_reveal',{uid:r.uid,id:r.key_id},`查看 ${owner} 的密钥？`));
      }
      el(card,'div',r.scopes.map(s=>scopeNames[s]).join(' · '));
      const more=el(card,'details');el(more,'summary','设备和申请详情');
      if(r.fingerprint)el(more,'div','证书 SHA-256　'+r.fingerprint);
      el(more,'div','申请编号　'+r.id);
      if(r.state==='pending'||r.state==='approved')el(more,'div','截止时间　'+time(r.until));
      if(key)el(more,'div',`最近签发 ${time(key.issued)}　最近使用 ${key.last?time(key.last):'暂无'}　到期 ${key.expires?time(key.expires):'长期'}`);
      const actions=el(card,'div');actions.className='row';
      if(!data.issuance_disabled && r.state==='pending')btn(actions,'审核',()=>reviewApplication(r));
      if(['pending','approved'].includes(r.state))btn(actions,r.state==='pending'?'拒绝':'撤回批准',()=>
        act('api_reject_request',{uid:r.uid,id:r.id},`终止 ${owner} 的 ${r.label} 申请？`),true);
      if(key)btn(actions,'管理密钥',()=>{apiOwner=r.uid;tab='API 密钥';render()});
      btn(actions,'记录',()=>showEvents(r.id));
    }
    if(!list.childElementCount)el(list,'p','没有符合条件的申请');
  }
  search.oninput=filter.onchange=draw;draw();
}

function keyOverview() {
  el(page,'h2','员工 API 密钥');
  if(data.issuance_disabled)el(page,'p','仅显示测试授权的状态和标识。自助发钥、轮换与完整密钥查看已停用。');
  else el(page,'p','员工验证动态码后自动签发。来源 IP 和浏览器为申请时的登记信息，查看完整密钥需要管理员动态码。');
  const query=field(page,'搜索账号、IP、浏览器或密钥标识','');
  const records=new Map(data.api_requests.map(r=>[r.key_id,r]));
  const rows=data.api_keys.map(k=>{
    const r=records.get(k.id);
    return {...k, username:data.accounts[k.uid]?.username || k.uid, source:r?.ip || k.networks.join(', '),
      browser:r ? `${r.platform || '未知'} · ${r.browser_id}` : '—',
      short:k.id.slice(-8), used:k.last?time(k.last):'尚未使用',
      status:k.state==='revoked'?'已撤销':k.state==='paused'?'已暂停':k.expires && k.expires<=data.server_time?'已过期':'有效'};
  });
  const list=el(page,'div');
  function draw(){
    list.replaceChildren();
    const q=query.value.trim().toLowerCase();
    const visible=rows.filter(k=>[k.username,k.source,k.browser,k.id,...k.networks].some(x=>x.toLowerCase().includes(q)));
    table(visible,{username:'账号',source:'申请 IP',browser:'系统 / 浏览器 · 编号',short:'标识尾号',ports:'端口',created:'签发时间',used:'最近使用',status:'状态'},(td,k)=>{
      if(!data.issuance_disabled && k.managed && k.state!=='revoked')btn(td,'查看完整密钥',()=>act('api_reveal',{uid:k.uid,id:k.id},`查看 ${k.username} 的密钥并记录本次操作？`));
      btn(td,'管理',()=>{apiOwner=k.uid;apiPanel()});
    },list);
  }
  query.oninput=draw;draw();
}

function employeePanel() {
  const global={...data.defaults,...policy('').body};
  const toggle=(key,on,off)=>btn(page,global[key]?off:on,()=>save('',{[key]:!global[key]}));
  el(page,'h3',`员工 API · 程序访问${global.programmatic_api_enabled?'开启':'关闭'} · 专用提交${global.employee_submit?'开启':'关闭'} · ${global.pause_api_submit?'暂停新增':'未暂停'}`);
  const resource=data.employee_resource;
  el(page,'p',!resource?'直连 API 资源保护状态未知，请检查策略服务。':
    `直连 API 资源保护 · 程序访问${resource.enabled?'开启':'关闭'} · 专用提交${resource.prompt?'开启':'关闭'}。在原资源保护面板配置。`);
  toggle('programmatic_api_enabled','开启程序访问','关闭程序访问');
  toggle('employee_submit','开启专用提交','关闭专用提交');
  toggle('pause_api_submit','暂停新增提交','恢复新增提交');
  const cap=el(el(page,'label','每人 API 在途上限（1 至 7）'),'input');
  Object.assign(cap,{type:'number',min:1,max:7,step:1,required:true,value:global.employee_inflight});
  btn(page,'保存上限',()=>{
    if(cap.reportValidity()) return save('',{employee_inflight:cap.valueAsNumber},'更新 API 在途上限？已受理任务将继续处理。');
  });
  btn(page,'刷新',load);
  const people=Object.entries(data.accounts).filter(([,u])=>!u.admin && u.staff).map(([id,u])=>{
    const p={...global,...policy(id).body}, g=data.employee_grants.find(r=>r.uid===id);
    const factor=data.factors.some(r=>r.uid===id && r.bound);
    const direct=resource?.accounts?.[id]||{};
    const reasons=[!resource&&'资源开关未核实',resource?.enabled===0&&'直连访问关闭',resource?.prompt===0&&'直连提交关闭',
      direct.enabled===0&&'账号直连暂停',direct.prompt===0&&'账号直连提交关闭',direct.query===0&&'直连查询关闭',
      direct.upload===0&&'直连上传关闭',direct.download===0&&'直连下载关闭',(u.disabled||p.disabled||p.mode==='emergency')&&'账号受限',!p.employee_api&&'无资格',!p.program&&'账号程序权限关闭',!factor&&'未绑定动态码',!g?.active&&'未激活',!g?.device_valid&&'无有效设备',g&&!g.verified&&'缺少受管设备证明',!p.programmatic_api_enabled&&'全局关闭',p.maintenance_pause&&'更新维护中',!p.employee_submit&&'专用提交关闭',!p.web_submit&&'工作流提交受限',(p.employee_pause||p.pause_api_submit)&&'暂停新增'].filter(Boolean);
    const recent=data.events.find(e=>e.name===u.username && e.kind.startsWith('employee_') && e.kind!=='employee_issue');
    const ipCheck=!g?.ip || !recent?'待核验':recent.ip===g.ip?'匹配':'不匹配';
    return {id,username:u.username,p,ipCheck,ip:g?.ip,asset:g?.asset,device:g?.device,key:g?.key_id,issued:time(g?.issued),last:g?.last,
      otp:factor?'已绑定':'未绑定',status:reasons.join('、')||'可用，逐请求核对 IP',eligible:p.employee_api?'允许':'未开放'};
  });
  table(people,{username:'员工',eligible:'申请',otp:'动态码',ip:'绑定 IP',ipCheck:'最近来源',asset:'设备编号',device:'证书尾号',key:'密钥摘要',issued:'签发',last:'最近连接',status:'生效情况'},(box,r)=>{
    const id=r.id,p=r.p;
    btn(box,p.employee_api?'关闭资格':'允许申请 API',()=>save(id,p.employee_api?{employee_api:false}:{employee_api:true,program:true},p.employee_api?'撤销全部 API 授权并关闭资格？':'同时开启该员工程序权限及申请资格？'));
    btn(box,p.employee_pause?'恢复提交':'暂停提交',()=>save(id,{employee_pause:!p.employee_pause}));
    btn(box,'撤销授权',()=>act('employee_revoke',{uid:id},'撤销全部 API 凭据，保留绑定限制？'),true);
    btn(box,'重置绑定',()=>act('employee_reset',{uid:id},'撤销全部 API 凭据并允许重新登记设备和 IP？'),true);
    btn(box,'事件',()=>showEvents(r.username));
  });
  const all=data.employee_totals;
  if(all && all.hits!=null) el(page,'p',`全部记录 · 排队 ${all.queued}　执行 ${all.running}　外部等待 ${all.waiting}　失败 ${all.failed}　待核对 ${all.reconciliation_required}　重复命中 ${all.hits}`);
  const tasks=data.employee_jobs||[];
  el(page,'h3',`最近 ${tasks.length} 条请求 · 重复命中 ${tasks.reduce((n,r)=>n+r.hits,0)}`);
  const totals={}; for(const r of tasks) totals[r.detail_status]=(totals[r.detail_status]||0)+1;
  el(page,'p',Object.entries(totals).map(([k,n])=>`${k} ${n}`).join('　'));
  table(tasks.map(r=>({...r,username:data.accounts[r.uid]?.username,at:r.created,start:time(r.started_at),review:r.reconciliation_required?'需核对':'',end:time(r.finished_at)})),{username:'员工',source:'来源',request_id:'请求编号',prompt_id:'任务编号',at:'提交',start:'执行',end:'结束',worker_port:'实例',detail_status:'状态',review:'核对',wait_round:'等待轮次',node_id:'节点号',node_type:'节点',summary:'诊断',hits:'防重'});
  el(page,'h3','近期拒绝 · 详细记录见安全事件');
  table(data.events.filter(e=>e.kind==='employee_denied'),{name:'员工',ip:'来源',detail:'拒绝原因',at:'时间'});
}

function apiPanel() {
  if(data.managed_gateway){
    page.replaceChildren();btn(page,'返回全部密钥',render);
  }
  const pick = field(page, "所属账号", "", "select");
  for (const [id, u] of Object.entries(data.accounts)) pick.add(new Option(u.username, id));
  if (data.accounts[apiOwner]) pick.value = apiOwner;
  const owner = apiOwner = pick.value;
  pick.onchange = () => { apiOwner = pick.value; render(); };
  if (!owner) return;
  const p = {...data.defaults, ...policy("").body, ...policy(owner).body};
  if(data.issuance_disabled)el(page,'p','隔离测试已停用发钥、轮换和密钥查看。');
  else if(data.managed_gateway)el(page,'p','员工首次验证动态码后自动签发。轮换后请通过安全渠道交付新密钥。');
  el(page, "p", `全局程序访问${p.programmatic_api_enabled ? "已开启" : "已关闭"} · 账号授权${p.program ? "已开启" : "已关闭"} · ${p.disabled ? "账号已禁用" : "账号正常"}。仍须满足原有 API 管理设置。`);
  const devices = data.api_devices.filter(d => d.uid === owner && !d.revoked);
  const keys = data.api_keys.filter(k => k.uid === owner);
  const controls = el(page, "div");
  controls.className = "row";
  btn(controls, "账号策略", () => { uid = owner; tab = "安全策略"; render(); });
  if(!data.managed_gateway)btn(controls, "登记证书设备", () => {
    const label = prompt("设备名称");
    if (!label) return;
    const fingerprint = prompt("请核对客户端证书的 SHA-256 指纹（64 位十六进制，不要输入私钥）");
    if (fingerprint) return act("api_device", {uid: owner, label, fingerprint});
  });
  if(!data.issuance_disabled && !data.managed_gateway)btn(controls, "创建 API Key", () => keyForm(devices.filter(d=>!d.fingerprint.startsWith("gateway:"))));
  btn(controls, "撤销该账号全部密钥", () => act("api_revoke_all", {uid: owner}, `永久撤销 ${data.accounts[owner].username} 的所有 API Key？`), true);
  el(page, "h3", "API 设备");
  table(devices.map(d=>({...d,fingerprint:d.fingerprint.startsWith("gateway:")?"网关 · 浏览器 "+d.fingerprint.slice(-8):d.fingerprint})), {label:"设备", fingerprint:"身份标识", created:"登记时间"}, (td, d) => {
    btn(td, "记录", () => showEvents(d.id));
    btn(td, "撤销设备及密钥", () => act("api_remove_device", {uid: owner, id:d.id}), true);
  });
  el(page, "h3", "独立密钥");
  table(keys.map(k => ({...k, title: `${k.label} · ${k.id.slice(-8)}`,
    pc: data.api_devices.find(d => d.id === k.device)?.label,
    permissions: k.scopes.map(s => scopeNames[s]).join("、"),
    used: k.last ? time(k.last) : "尚未使用", expiry: k.expires ? time(k.expires) : "长期",
    status: k.state === "revoked" ? "已撤销" : k.expires && k.expires <= data.server_time ? "已过期" :
      k.state === "paused" ? "已暂停" : data.server_time-k.issued >= 90*86400 ? "有效 · 建议轮换" : "有效"})),
    {title:"名称 / 标识", pc:"设备", networks:"允许来源", ports:"端口", permissions:"权限", used:"最近使用", expiry:"到期", status:"密钥状态"}, (td, k) => {
      const params = {uid: owner, id:k.id};
      btn(td, "记录", () => showEvents(k.id));
      if (k.state === "revoked") return;
      if(!data.issuance_disabled && k.managed) btn(td,'查看完整密钥',()=>act('api_reveal',params,'查看完整密钥并记录本次操作？'));
      btn(td, "修改", () => keyForm(devices.filter(d=>d.fingerprint.startsWith("gateway:")===!!k.managed), k));
      const paused = k.state === "paused";
      btn(td, paused ? "恢复" : "暂停", () => act(paused ? "api_resume" : "api_pause", params));
      if(!data.issuance_disabled)btn(td, "轮换", () => act("api_rotate", params, "原密钥将立即失效，确认轮换？"));
      btn(td, "撤销", () => act("api_revoke", params), true);
    });
}

function render() {
  page.replaceChildren();
  $("nav").replaceChildren();
  const tabs = [
    "身份验证器",
    "登录设备",
    "API 申请",
    "API 密钥",
    "在线会话",
    "IP 限制",
    "安全事件",
    "安全策略",
    ...(data.routes ? ["路由清单"] : []),
  ];
  if(data.enrollments && !data.managed_gateway) tabs.unshift('员工注册');
  if(data.managed_gateway) {
    tabs.splice(0,tabs.length,'API 密钥','安全事件','安全策略');
    if(data.enrollments) tabs.unshift('员工注册');
    if(!tabs.includes(tab))tab=tabs.find(t=>'#'+encodeURIComponent(t)===location.hash)||tabs[0];
  }
  tab ||= tabs.find((t) => `#${encodeURIComponent(t)}` === location.hash) || tabs[0];
  history.replaceState(null, "", `#${encodeURIComponent(tab)}`);
  for (const t of tabs) {
    const b = btn($("nav"), t, () => {
      tab = t;
      render();
    });
    if (t === tab) b.className = "selected";
  }
  if (tab === '员工注册') {
    const list = data.enrollments;
    const labels = {pending:'待审批',approved:'待绑定',active:'已绑定',expired:'已过期',rejected:'已拒绝',reset:'已重置'};
    el(page,'h3',`员工注册 · ${list.filter(r=>r.state==='pending').length} 份待审批`);
    el(page,'p','电脑名和系统由客户端报告。请独立核实员工、实物、申请编号和设备编号。使用注册工具的普通员工须在获批后 12 小时内完成绑定。已过期请重新申请。');
    if (data.single_admin) el(page,'p','单管理员模式 · 你可以审批自己重置的员工申请。员工还需使用原 Google 验证器确认。');
    btn(page,'刷新申请',load);
    return table(list.map(r=>({...r,
      until:['pending','approved','expired'].includes(r.state) ? r.until : null,
      status:r.state==='expired' && r.expires ? '绑定已过期' : labels[r.state],
    })),
      {employee:'申请人',username:'用户名',asset:'设备编号',host:'电脑名',platform:'系统',version:'版本',expires:'证书到期',ip:'来源',created:'申请时间',until:'申请或绑定截止',last:'最近登录',status:'状态'},
      (box,r)=>{
        const info = `${r.employee} · ${r.username} · ${r.asset}\n申请编号 ${r.id}`;
        if(r.state==='pending') {
          btn(box,'批准',()=>act('passkey_approve',{id:r.id},`${info}\n已核实员工和设备归属及完整申请编号，批准${r.platform ? "签发设备证书并绑定账号" : "绑定通行密钥"}？`));
          btn(box,'拒绝',()=>act('passkey_reject',{id:r.id},`${info}\n拒绝此申请？`),true);
        }
        if(r.state==='approved') btn(box,'撤回批准',()=>act('passkey_reject',{id:r.id},
          `${info}\n撤回批准并作废尚未完成的注册请求？`),true);
        if(r.state==='active') btn(box,'重置登录凭据',()=>act('passkey_reset',{id:r.id},
          `${info}\n立即撤销此设备的登录授权并清退会话，保留 Google 验证器。${data.single_admin ? "你可再次审批，员工须使用原 Google 验证器确认。" : "重新绑定需另一名管理员复核。"}`),true);
      });
  }
  if (tab === "安全策略") return settings();
  if (data.employee_pool && ["API 申请","API 密钥"].includes(tab)) return employeePanel();
  if (tab === "API 申请") return applicationPanel();
  if (tab === "API 密钥") return data.managed_gateway?keyOverview():apiPanel();
  if (tab === "安全事件") {
    const query = field(page, "账号、设备、密钥或任务编号", eventQuery);
    btn(page, "查询", () => { eventQuery = query.value.trim(); return load(); });
    btn(page, "清除筛选", () => showEvents(""));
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
      data.sessions.map((s) => ({ ...s, label: s.label ? `${s.label} · ${s.device.slice(-6)}` : "旧会话（未登记）" })),
      {
        name: "账号",
        label: "设备",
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
  if (tab === "身份验证器") {
    el(
      page,
      "p",
      "严格模式下首次绑定需要管理员发码。管理员每次登录都需要动态码，重置须通过服务器控制台。已发放的绑定码优先使用，15 分钟有效。",
    );
    btn(page, "更新我的恢复码", () =>
      act("regenerate", {}, "原恢复码将全部失效，确认重新生成？"),
    );
    const rows = Object.entries(data.accounts).map(([id, user]) => {
      const factor = data.factors.find((f) => f.uid === id);
      const invite = data.invitations.find((i) => i.uid === id);
      return {
        ...user,
        uid: id,
        status: factor?.bound
          ? "已绑定"
          : invite
            ? "已发码"
            : factor
              ? "待重新绑定"
              : "未绑定",
        allowed: (policy(id).body.allow || []).join(", ") || "继承全局",
        program: policy(id).body.program ? "已授权" : "关闭",
        boundAt: factor?.bound ? time(factor.bound) : "—",
        lastAt: factor?.verified ? time(factor.verified) : "—",
        remaining: factor?.remaining ?? 0,
        devices: data.devices.filter(
          (d) =>
            d.uid === id && d.state === "active" && d.until > data.server_time,
        ).length,
      };
    });
    return table(
      rows,
      {
        username: "账号",
        status: "验证器",
        allowed: "允许来源",
        program: "API",
        boundAt: "绑定时间",
        lastAt: "最近验证",
        remaining: "恢复码",
        devices: "已登记设备",
      },
      (td, r) => {
        const params = { uid: r.uid };
        btn(td, "策略", () => {
          uid = r.uid;
          tab = "安全策略";
          render();
        });
        if (!r.admin) {
          if (r.status === "已绑定")
            btn(
              td,
              "重置验证器",
              () =>
                act(
                  "reset",
                  params,
                  "已核实本人身份？将清退全部会话及设备并发放新绑定码。",
                ),
              true,
            );
          else {
            btn(td, "发放绑定码", () => act("invite", params));
            if (r.status === "已发码")
              btn(td, "撤销绑定码", () => act("cancel_invite", params));
          }
        }
        btn(td, "清除设备并下线", () => act("clear_devices", params), true);
      },
    );
  }
  el(page, "p", "严格模式下须核对申请编号后批准浏览器。管理员每次登录仍需二次验证。在线表示近 5 分钟有活动，空闲表示会话仍有效。");
  const sessions = new Map();
  for (const session of data.sessions) {
    if (!session.device) continue;
    sessions.set(session.device, Math.max(sessions.get(session.device) || 0, session.last));
  }
  const devices = data.devices.map((d) => {
    const last = sessions.get(d.id);
    const status = d.state === "pending" ? "待审批" : d.state === "expired" ? "已过期" : d.state !== "active" ? "已撤销"
      : !last ? "离线" : data.server_time - last <= 300 ? "在线" : "空闲";
    return {
      ...d, status, connected: !!last,
      label: `${d.label} · ${d.state === "pending" ? d.id : d.id.slice(-6)}`,
      exemption: d.trusted_until ? time(d.trusted_until) : "不免验",
    };
  });
  table(
    devices,
    {
      name: "账号",
      label: "设备",
      status: "状态",
      first_ip: "首次登录 IP",
      ip: "最近登录 IP",
      created: "登记时间",
      last: "最近活动",
      exemption: "免验证至",
    },
    (td, r) => {
      if (r.state === "pending") {
        btn(td, "批准", () => act("approve", { id: r.id }, `确认允许 ${r.name} 使用设备 ${r.id}？`));
        btn(td, "拒绝", () => act("reject", { id: r.id }), true);
      }
      if (r.state !== "active") return;
      if (r.connected)
        btn(td, "下线", () => act("logout_device", { id: r.id }, `结束 ${r.name} 在此设备上的全部会话？保留设备登记和免验证授权。`));
      btn(td, "撤销", () => act("revoke", { id: r.id }, `撤销 ${r.name} 的设备登记和免验证授权，并立即结束该设备的全部会话？`), true);
    },
  );
}
async function load() {
  data = await api();
  $("#notice").textContent =
    Math.abs(Date.now() / 1000 - data.server_time) > 30
      ? "本机与服务器时间相差超过 30 秒，请检查自动校时。"
      : "";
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
  const keys=data.api_keys;
  const recent=data.server_time-86400;
  const metrics=data.managed_gateway?{
    '密钥总数':keys.length,
    '可查看完整密钥':keys.filter(k=>k.managed).length,
    '24 小时内签发':keys.filter(k=>k.issued>=recent).length,
    '24 小时内使用':keys.filter(k=>k.last>=recent).length,
    '已暂停':keys.filter(k=>k.state==='paused').length,
    '已撤销':keys.filter(k=>k.state==='revoked').length,
  }:{
    "24 小时登录": count(["login", "unbound_login"]),
    "24 小时失败": count(["failure", "mfa_failure"]),
    "来源 / 设备告警": count(["source_denied", "device_invalid", "api_ip_denied", "api_device_denied", "api_key_revoked"]),
    "待审 API": (data.api_requests || []).filter(r=>r.state==="pending").length,
    "待审设备": data.devices.filter(d => d.state === "pending").length,
    已绑定: data.factors.filter((f) => f.bound).length,
    有效会话: data.sessions.length,
    限制来源: data.bans.length,
  };
  for (const [k,v] of Object.entries(metrics))
    el(el(box, "div", k), "strong", v);
  const c = $("#controls");
  c.replaceChildren();
  if(data.managed_gateway){
    el(c,'strong','安全中心 · API 入口 https://'+location.hostname+':8443');
    btn(c,'刷新',load);
    btn(c,'退出登录',async()=>{await fetch('/api/logout',{method:'POST'});location.replace('/login')});
  }
  if (data.employee_pool) {
    const paused=p.maintenance_pause;
    if (paused) el(c,'strong','更新维护中 · 网页和 API 已暂停接单');
    btn(c,paused?'结束维护，恢复接单':'更新维护，暂停新订单',()=>save('',{maintenance_pause:!paused},
      paused?'确认已完成更新及验证？恢复后仍按原账号权限与 API 开关接单。':
             '暂停所有员工网页和 API 新订单，并在画布显示维护提示？已受理任务会继续处理，仍可查询和下载。'),!paused);
  }
  btn(c, p.pause_api_submit ? "解除 API 提交暂停" : "暂停新增 API 提交",
      () => save("", {pause_api_submit: !p.pause_api_submit}), !p.pause_api_submit);
  if(data.managed_gateway)return render();
  btn(c, "清退普通用户", () => act("logout_staff"));
  btn(c, "撤销全部会话", () => act("logout_all"), true);
  btn(c, "仅管理员访问", () => save("", { mode: "emergency" }), true);
  render();
}
load().catch(error);
