const $=id=>document.getElementById(id), el=(tag,text)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n;};
const workbench=['/accounts','/administration','/uploads'].includes(location.pathname);
let config, users=[], tab=new URLSearchParams(location.search).get('tab')==='direct'?'direct':location.pathname==='/accounts'?'members':location.pathname==='/uploads'?'uploads':'ports', timer, offset=0;
if(workbench){const links=document.querySelectorAll('header a');links[0].href='/';links[0].textContent='返回管理工作台';links[1].href='/resources';document.title='端口与上传管理 · ComfyUI 管理工作台';}
function selectTab(){
 for(const button of document.querySelectorAll('[data-tab]')){
  const active=button.dataset.tab===tab;
  $(button.dataset.tab).hidden=!active;
  button.setAttribute('aria-pressed',String(active));
 }
}
selectTab();
const fields={port_limit_enabled:['启用普通用户端口限制','checkbox'],port_limit_mode:['上线模式','mode'],default_max_active_ports:['默认允许端口数（0不限）','number'],frontend_ports:['受管理前端端口','text'],port_lease_ttl_seconds:['租约超时（秒）','number'],port_heartbeat_interval_seconds:['页面心跳（秒）','number'],upload_monitor_enabled:['启用上传监控','checkbox'],upload_min_bytes:['慢速最小文件（字节）','number'],upload_slow_bytes_per_second:['慢速阈值（字节/秒）','number'],upload_slow_seconds:['持续低速（秒）','number'],upload_stall_seconds:['停滞时间（秒）','number'],upload_retention_days:['历史保留天数','number'],upload_keep_curves:['保留速度曲线','checkbox'],upload_alerts_enabled:['启用慢速告警','checkbox']};
const number=(v,d=1)=>v==null?'—':Number(v).toFixed(d), time=v=>v?new Date(v*1000).toLocaleString():'—';
const speed=v=>v==null?'—':number(v/1e6*($('unit').value==='Mbps'?8:1),2)+' '+$('unit').value;
const size=v=>v==null?'—':v>=1e9?number(v/1e9)+' GB':v>=1e6?number(v/1e6)+' MB':number(v/1e3)+' KB';
async function api(path,data){if(workbench)path=path.replace('/am/admin/config','/api/administration').replace('/am/uploads','/api/uploads');const r=await fetch(path,data?{method:'POST',headers:{'Content-Type':'application/json','X-AM-Action':'1'},body:JSON.stringify(data)}:{signal:AbortSignal.timeout(15000)});if(!r.ok)throw Error(`操作失败 HTTP ${r.status}: ${(await r.text()).slice(0,180)}`);return r.json();}
function table(target,headers,rows){const t=el('table'),head=el('tr');headers.forEach(x=>head.append(el('th',x)));t.append(head);for(const row of rows){const tr=el('tr');for(const value of row){const td=el('td');if(value instanceof Node)td.append(value);else td.textContent=value??'—';tr.append(td);}t.append(tr);}$(target).replaceChildren(t);}
function button(text,fn){const b=el('button',text);b.onclick=()=>Promise.resolve(fn()).catch(showError);return b;}
function showError(e){$('message').textContent=e.message;$('message').className='warn';}
function buildFields(){for(const [key,[label,type]]of Object.entries(fields)){const parent=el('label',label);let input;if(type==='mode'){input=el('select');for(const [v,t]of [['observe','观察（不阻止）'],['enforce','正式限制']]){const o=el('option',t);o.value=v;input.append(o);}}else{input=el('input');input.type=type;}input.id='cfg-'+key;if(type==='checkbox')input.checked=config[key];else input.value=Array.isArray(config[key])?config[key].join(','):config[key];parent.append(input);$(key.startsWith('upload_')?'upload-fields':'port-fields').append(parent);}}
let memberData;
function renderMembers(data){
 memberData=data;
 const defaults=data.scheduler_defaults, query=$('member-search').value.trim().toLowerCase();
 const matches=users.filter(u=>u.username.toLowerCase().includes(query));
 $('member-count').textContent=`${matches.length} / ${users.length}`;
 $('limit-note').textContent=defaults?'个人设置覆盖各资源默认值，按全部运行中任务合计。保存后从下次调度生效，不中断已运行任务。':'共享调度器未启用，无法调整任务并发。';
 const dynamic=defaults?.dynamic_concurrency;
 const resources={...defaults?.resources};
 if(dynamic?.enabled){
  resources.api=`基础 ${dynamic.base_limit}，最高 ${dynamic.burst_limit}`;
  $('limit-note').textContent+=` 普通账号可借用空闲 API 实例，单账号借用时为其他账号预留 ${dynamic.reserved_workers} 个。整机 CPU 达到 ${dynamic.max_cpu_percent}% 时暂停新增借用，低于 ${dynamic.resume_cpu_percent}% 且内存、系统负载满足条件后恢复。`;
 }
 const standard=defaults?[`默认 ${defaults.default}`,...Object.entries(resources).map(([k,v])=>`${k.toUpperCase()} ${v}`)].join(' · '):'未启用';
 table('member-list',['用户名','身份','任务并发','操作'],matches.map(u=>{
  const ops=el('div');
  if(defaults)ops.append(button('调整并发',()=>editMember('concurrency',u)));
  ops.append(button('重置密码',()=>editMember('reset_password',u)));
  if(!u.admin){const remove=button('删除',()=>editMember('delete_user',u));remove.className='danger';ops.append(remove);}
  const fallback=u.admin&&defaults?`管理员默认 ${defaults.admin||'不限'}`:standard;
  return [u.username,u.admin?'管理员':'普通用户',u.limit==null?fallback:`总并发 ${u.limit}`,ops];
 }));
 if(!matches.length)$('member-list').append(el('p','没有匹配的账户'));
}
$('member-search').oninput=()=>{if(memberData)renderMembers(memberData);};
$('add-member').onclick=()=>editMember('create_user');
const memberDialog=$('member-dialog'), memberForm=$('member-form'), passwordInput=$('member-password');
$('reveal-password').onchange=e=>passwordInput.type=e.target.checked?'text':'password';
$('member-cancel').onclick=()=>memberDialog.close();
memberDialog.onclose=()=>{memberForm.reset();passwordInput.type='password';};
function editMember(action,u){
 const create=action==='create_user',reset=action==='reset_password',remove=action==='delete_user';
 const title={create_user:'创建用户',reset_password:'重置密码',delete_user:'删除用户',concurrency:'调整并发'}[action];
 $('member-title').textContent=title+(u?` · ${u.username}`:'');
 $('name-field').hidden=$('member-name').disabled=!create;
 $('password-field').hidden=passwordInput.disabled=!(create||reset);
 $('limit-field').hidden=$('member-limit').disabled=action!=='concurrency';
 $('member-limit').value=u?.limit??'';
 $('member-hint').textContent=remove?'确认删除此账户？该用户将无法登录。保留历史文件和任务记录，已提交的任务不会自动取消。':reset?'保存后旧密码及原登录令牌失效。':create?'新账户为普通用户，使用默认并发策略。':'输入正整数，留空恢复默认策略。';
 $('member-error').textContent='';$('member-save').textContent=remove?'确认删除':'保存';$('member-save').className=remove?'danger':'primary';
 memberForm.onsubmit=async event=>{
  event.preventDefault();
  const payload={action,user_id:u?.id};
  if(create){payload.username=$('member-name').value;if(users.some(x=>x.username===payload.username)){$('member-error').textContent='用户名已存在';return;}}
  if(remove)payload.username=u.username;
  if(create||reset)payload.password=passwordInput.value;
  if(action==='concurrency')payload.limit=$('member-limit').value===''?null:$('member-limit').valueAsNumber;
  $('member-save').disabled=$('member-cancel').disabled=true;
  try{
   const result=await api('/am/admin/config',payload);
   memberDialog.close();users=result.users;renderMembers(result);
   $('message').className='';$('message').textContent=`${title}成功 · ${u?.username||payload.username}`;
  }catch(e){$('member-error').textContent=e.message.includes('HTTP 400')?'请检查用户名、密码字符或并发值。':'操作结果未确认，请刷新核对后再试。';}
  finally{$('member-save').disabled=$('member-cancel').disabled=false;}
 };
 memberDialog.showModal();
}
memberDialog.oncancel=e=>{if($('member-save').disabled)e.preventDefault();};
const apiLimits=$('api-limits'), limitSave=apiLimits.querySelector('button'), limitStatus=apiLimits.querySelector('output');
function showLimits(settings){
 for(const input of apiLimits.querySelectorAll('input')){
  if(!Number.isInteger(settings[input.name])){limitStatus.textContent='当前服务不支持 API 上传限制';return;}
  input.value=settings[input.name];
 }
 limitSave.disabled=false;
}
apiLimits.oninput=()=>{limitStatus.textContent='尚未保存';};
apiLimits.onsubmit=async event=>{
 event.preventDefault();
 if(limitSave.disabled)return;
 const changes=Object.fromEntries([...new FormData(apiLimits)].map(([key,value])=>[key,Number(value)]));
 limitSave.disabled=true;
 for(const input of apiLimits.querySelectorAll('input'))input.readOnly=true;
 limitStatus.textContent='保存中…';
 try{
  const data=await api('/am/admin/config',{action:'configure',config:changes});
  const matches=Object.entries(changes).every(([key,value])=>data.config[key]===value);
  limitStatus.textContent=matches?'已保存，下次请求生效':'配置已变化，请刷新后确认';
  if(matches)refreshDirect().catch(showError);
 }catch(e){limitStatus.textContent=e.message;}
 finally{limitSave.disabled=false;for(const input of apiLimits.querySelectorAll('input'))input.readOnly=false;}
};
let poolData, selectedPort=null;
function renderWorkspaces(data){
 const pool=data.workspace_pool;
 poolData=pool;
 $('lease-access').hidden=true;
 $('pool-access').hidden=false;
 if(pool.unavailable){
  for(const id of ['pool-summary','pool-ports','accounts','events'])$(id).replaceChildren();
  showError(Error('工作区分配数据暂不可读，正在等待重试。'));
  return;
 }
 const rows=pool.rows;
 const summary=$('pool-summary');summary.replaceChildren();
 for(const [title,value] of [['已分配账号',rows.filter(r=>r.port).length],['在线账号',rows.filter(r=>r.status==='online').length],['空闲账号',rows.filter(r=>r.status==='idle').length],['有效会话',rows.reduce((n,r)=>n+r.sessions,0)]]){
  const card=el('div');card.className='card';card.append(el('span',title),el('strong',value));summary.append(card);
 }
 const ports=$('pool-ports');ports.replaceChildren();
 for(const port of [null,...pool.ports]){
  const own=rows.filter(r=>r.port===port);
  const title=port===null?'全部端口':`${port} · ${own.filter(r=>r.status==='online').length}/${own.length}`;
  const item=button(title,()=>{selectedPort=port;renderWorkspaces(data);});
  item.setAttribute('aria-pressed',String(selectedPort===port));item.title='在线账号 / 已分配账号';ports.append(item);
 }
 renderWorkspaceRows();
 const account=id=>rows.find(r=>r.user_id===id)?.username||users.find(u=>u.id===id)?.username||id;
 const changes=[...data.events,...pool.events.map(e=>({...e,action:'结束画布会话'}))].sort((a,b)=>b.at-a.at);
 table('events',['时间','操作者','用户','端口','事件','详情'],changes.map(e=>[time(e.at),account(e.actor),account(e.user_id),e.port,e.action,e.detail]));
 if(tab==='ports'){
  $('message').className='';
  $('message').textContent=`工作区端口 · 在线 / 已分配　更新于 ${time(pool.at)}`;
 }
}
function renderWorkspaceRows(){
 if(!poolData?.rows)return;
 const q=$('pool-search').value.trim().toLowerCase();
 const visible=poolData.rows.filter(r=>(selectedPort===null||r.port===selectedPort)&&r.username.toLowerCase().includes(q));
 table('accounts',['用户','工作区端口','状态','有效会话','最近活动','操作'],visible.map(r=>{
  const badge=el('span',({online:'在线',idle:'空闲',offline:'离线'})[r.status]);badge.className='presence '+r.status;
  const disconnect=button('下线',async()=>{
   if(!confirm(`结束 ${r.username} 在 ${r.port} 的全部画布会话？未保存的编辑可能丢失。工作区和已提交任务保留。`))return;
   disconnect.disabled=true;
   await api('/am/admin/config',{action:'disconnect_workspace',user_id:r.user_id,port:r.port,created:r.created});
   await loadPorts();
  });
  return [r.username,r.port??'待分配',badge,r.sessions,time(r.last),r.sessions&&r.port?disconnect:'—'];
 }));
 if(!visible.length)$('accounts').append(el('p','当前筛选下没有匹配的账号。'));
}
$('pool-search').oninput=renderWorkspaceRows;
async function loadPorts(first=false){const data=await api('/am/admin/config');config=data.config;users=data.users;if(first)buildFields();
 const selected=$('user').value;$('user').replaceChildren(new Option('全部账号',''));
 const choices=new Map(users.map(u=>[u.id,u.username]));
 for(const row of data.workspace_pool?.rows||[])choices.set(row.user_id,row.username);
 for(const [id,name] of choices)$('user').append(new Option(name,id));
 if(choices.has(selected))$('user').value=selected;
 renderMembers(data);
 if(data.workspace_pool){renderWorkspaces(data);return;}
 table('accounts',['用户','身份','生效额度','当前占用','活跃端口 / 最近活动','操作'],users.map(u=>{
 const own=data.leases.filter(l=>l.user_id===u.id&&config.frontend_ports.includes(l.port)),maximum=u.admin?0:(data.quotas[u.id]??config.default_max_active_ports),select=el('select');
 for(const [value,label]of [['','跟随全局'],...config.frontend_ports.map((_,i)=>[String(i+1),`${i+1} 个`]),['0','不限制']]){const o=el('option',label);o.value=value;select.append(o);}select.value=data.quotas[u.id]==null?'':String(data.quotas[u.id]);select.disabled=u.admin;
 select.onchange=()=>api('/am/admin/config',{action:'quota',user_id:u.id,max_active_ports:select.value===''?null:Number(select.value)}).then(()=>loadPorts()).catch(showError);
 const ops=el('div');ops.append(select);for(const lease of own)ops.append(button(`释放 ${lease.port}`,async()=>{if(confirm(`释放 ${u.username} 的 ${lease.port}？不会取消后台任务。`)){await api('/am/admin/config',{action:'release',user_id:u.id,port:lease.port});await loadPorts();}}));
 return [u.username,u.admin?'管理员':'普通用户',maximum||'不限制',`${own.length}/${maximum||'∞'}${maximum&&own.length>maximum?' 当前超额':''}`,own.map(l=>`${l.port} (${time(l.last_seen_at)})`).join('、'),ops];}));
 table('events',['时间','操作者','用户','端口','事件','详情'],data.events.map(e=>[time(e.at),users.find(u=>u.id===e.actor)?.username||e.actor,users.find(u=>u.id===e.user_id)?.username||e.user_id,e.port,e.action,e.detail]));
 if(tab!=='ports')return;
 $('message').textContent=data.emergency_disabled?'应急环境开关已关闭限制':`当前模式：${config.port_limit_enabled?(config.port_limit_mode==='observe'?'观察，不阻止用户':'正式限制'):'已关闭'}；管理员始终豁免`;
}
for(const form of ['port','upload'])$(form+'-config').onsubmit=async event=>{event.preventDefault();const changes={};for(const [key,[,type]]of Object.entries(fields)){if(key.startsWith('upload_')!==(form==='upload'))continue;const input=$('cfg-'+key);changes[key]=type==='checkbox'?input.checked:type==='number'?Number(input.value):key==='frontend_ports'?input.value.split(/[,，\s]+/).filter(Boolean).map(Number):input.value;}try{await api('/am/admin/config',{action:'configure',config:changes});await loadPorts();}catch(e){showError(e);}};
$('cleanup').onclick=()=>api('/am/admin/config',{action:'cleanup'}).then(()=>loadPorts()).catch(showError);
function query(){let end=Date.now()/1000,start;const range=$('range').value;if(range==='custom'){start=Date.parse($('from').value)/1000;end=Date.parse($('to').value)/1000;}else if(range==='today')start=Math.floor((end+28800)/86400)*86400-28800;else start=end-Number(range)*3600;return new URLSearchParams({from:start,to:end,user_id:$('user').value,port:$('port').value,size_group:$('size').value,offset});}
function progress(r){if(r.body_progress==null)return '—';const box=el('span'),p=el('progress');p.max=1;p.value=r.body_progress;box.append(p,` ${number(r.body_progress*100,0)}% 请求体`);return box;}
function stage(r){return ({receiving:'读取中',processing:'保存/后续处理',completed:'成功',failed:'失败',unknown_interrupted:'中断或状态未知'})[r.stage]||r.stage;}
function chart(points,canvas,field='bps'){const ctx=canvas.getContext('2d');ctx.clearRect(0,0,canvas.width,canvas.height);if(!points.length){ctx.fillStyle='#bbb';ctx.fillText('无曲线数据',20,30);return;}const max=Math.max(1,...points.map(p=>p[field]||0));ctx.strokeStyle='#80d8e8';ctx.beginPath();points.forEach((p,i)=>{const x=20+i*(canvas.width-40)/Math.max(1,points.length-1),y=canvas.height-20-(p[field]||0)/max*(canvas.height-50);i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.stroke();ctx.fillStyle='#bbb';ctx.fillText(`峰值 ${(field==='bps'?speed(max):number(max))}；时间从左至右`,20,18);}
const uploadSource=r=>({web:'网页授权',api:'直连 API',internal:'内部服务'})[r.request_source]||'待确认';
async function detail(r){const params=query();params.set('upload_id',r.upload_id);const data=await api('/am/uploads?'+params);const box=$('detail-content');box.replaceChildren(el('p','请求来源 · '+uploadSource(data)),stageTable(data));for(const d of data.diagnostics)box.append(el('p',`${d.code} [${d.confidence}]：${d.evidence}`));const canvas=el('canvas');canvas.width=1000;canvas.height=220;box.append(canvas);chart((data.curve||[]).map(p=>({bps:p[3]})),canvas);const p=el('pre',JSON.stringify(data,null,2));const details=el('details');details.append(el('summary','全部观测字段（未知值为 null）'),p);box.append(details);$('detail').showModal();}
async function loadUploads(){const data=await api('/am/uploads?'+query()),o=data.overview;$('overview').replaceChildren();for(const [label,value]of [['当前上传用户',o.active_users],['已识别文件 / 请求',`${o.active_files} / ${o.active_requests}`],['服务端总读取速率',speed(o.current_body_bps)],['今日成功文件',o.today_files],['今日上传量',size(o.today_bytes)],['近1小时 P50 文件速率',speed(o.hour_p50_file_bps)],['近1小时加权文件速率',speed(o.hour_weighted_file_bps)],['近1小时慢速 / 失败',`${o.hour_slow} / ${o.hour_failed}`],['当前停滞',o.stalled]]){const card=el('div');card.className='card';card.append(el('span',label),el('strong',value));$('overview').append(card);}
 table('live',['用户','来源','端口','素材','文件字节','请求已读 / 预计','请求进度','5秒读取速度','文件平均速度','耗时','预计剩余','阶段','详情'],data.active.map(r=>[r.authenticated_username,uploadSource(r),r.instance_port,r.files.map(f=>f.extension).join(',')||'未知',size(r.file_bytes),`${size(r.body_bytes)} / ${size(r.expected_body_bytes)}`,progress(r),speed(r.body_rate_5s),speed(r.file_average_bps),number(r.duration_seconds)+' s',number(r.eta_seconds)+' s',r.stalled?'停滞':stage(r),button('查看',()=>detail(r))]));
 table('ranking',['用户','成功文件','成功总量','当前请求','当前总读取','最近速率','P50','P10','平均耗时','失败率','慢速占比','最近时间'],data.users.map(r=>[r.username,r.files,size(r.bytes),r.current_uploads,speed(r.current_bps),speed(r.last_bps),speed(r.p50_bps),speed(r.p10_bps),number(r.average_seconds)+' s',r.failure_ratio==null?'—':number(r.failure_ratio*100)+'%',r.slow_ratio==null?'—':number(r.slow_ratio*100)+'%',time(r.last_at)]));
 table('history',['时间','用户','来源','端口','素材','文件大小','平均文件速度','读取耗时','读取后处理','总耗时','状态','详情'],data.history.map(r=>[time(r.started_at),r.authenticated_username,uploadSource(r),r.instance_port,r.files.map(f=>f.extension).join(','),size(r.file_bytes),speed(r.file_average_bps),number(r.receive_seconds)+' s',number(r.post_receive_seconds)+' s',number(r.duration_seconds)+' s',stage(r),button('查看',()=>detail(r))]));
 const status=$('gateway-state'), g=data.gateway;
 status.hidden=!g;
 if(g){
  status.className=g.online&&g.enabled&&!g.unmeasured?'':'warn';
  const state=!g.online?'网关采集心跳中断，实时数据可能不完整':g.enabled==null?'等待同步监控设置':g.enabled?'网关采集正常':'上传监控已关闭，仅展示历史';
  status.textContent=state+'。端口为工作区入口，文件速度按原始文件大小和网关读取请求体的时间计算。'+(g.unmeasured?`有 ${g.unmeasured} 个文件未上报大小，上传量仅计已测部分。`:'');
 }
 if(!data.history.length)$('history').append(el('p','当前筛选下暂无已结束的上传。'));
 if(!data.active.length)$('live').append(el('p','当前筛选下暂无进行中的上传。'));
 $('trend-note').textContent=data.note;chart(data.trend,$('trend'),$('trend-metric').value);$('alerts').replaceChildren();for(const r of [...data.active,...data.history].filter(r=>r.alert||r.error)){const p=el('p',`${r.authenticated_username} · ${r.instance_port} · ${time(r.started_at)}：${r.diagnostics.map(d=>d.evidence).join(' ')}`);$('alerts').append(p);}
 $('message').className='';
 $('message').textContent=`${!config?'账号与配置服务暂不可用 · ':''}更新 ${new Date().toLocaleTimeString()}${data.partial?' · 结果截断或部分实例不可读，请缩小范围':''} · 监控错误 ${data.failures??'—'} / 丢弃 ${data.dropped??'—'}`;
}
let refreshId=0;
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
async function refresh(){
 clearTimeout(timer);
 const id=++refreshId;
 try{
  if(tab==='direct')await refreshDirect();
  else if(tab==='uploads'){
   if(!config){
    try{await loadPorts(true);}catch(e){$('upload-config').hidden=true;}
    if(config)$('upload-config').hidden=false;
   }
   if(id===refreshId)await loadUploads();
  }else await loadPorts(!config);
 }catch(e){if(id===refreshId)showError(e);}
 if(id===refreshId)timer=setTimeout(refresh,document.hidden?15000:tab==='uploads'?2000:workbench&&tab==='direct'?5000:10000);
}
document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{
 tab=b.dataset.tab;$('message').textContent='';selectTab();
 const url=new URL(location.href);
 if(tab==='direct')url.searchParams.set('tab',tab);else url.searchParams.delete('tab');
 history.replaceState(null,'',url);refresh();
});
for(const id of ['range','user','port','size','from','to'])$(id).onchange=()=>{offset=0;refresh();};
$('refresh').onclick=()=>{offset=0;refresh();};$('previous').onclick=()=>{offset=Math.max(0,offset-100);refresh();};$('next').onclick=()=>{offset+=100;refresh();};$('close-detail').onclick=()=>$('detail').close();


function stageTable(data) {
    const box=el('div'), table=el('table');
    const rows=[
        ['观测开始',time(data.started_at)],
        ['HTTP 入口时间（已有连接监控）',time(data.http_timing?.request_entered_at)],
        ['请求体读取阶段',number(data.receive_seconds)+' 秒'],
        [data.observation==='gateway_body_interval'?'网关读取区间':'文件内容读取区间',number(data.file_receive_seconds)+' 秒'],
        ['读取后保存/校验/后续处理合计',number(data.post_receive_seconds)+' 秒'],
        ['单独保存耗时','—（当前入口未提供独立保存事件）'],
        ['业务处理总耗时',number(data.duration_seconds)+' 秒'],
        ['浏览器选择文件后等待',data.client?.before_request_ms==null?'—':number(data.client.before_request_ms/1000)+' 秒'],
        ['浏览器发送阶段',data.client?.send_ms==null?'—':number(data.client.send_ms/1000)+' 秒'],
        ['浏览器发送后等待响应',data.client?.wait_response_ms==null?'—':number(data.client.wait_response_ms/1000)+' 秒'],
        ['浏览器发起至响应',data.client?.total_ms==null?'—':number(data.client.total_ms/1000)+' 秒'],
        ['响应写完（已有连接监控）',time(data.http_timing?.response_completed_at)],
    ];
    for(const [label,value] of rows) {const tr=el('tr');tr.append(el('td',label),el('td',value));table.append(tr);}
    box.append(table,el('p','接收与临时文件写入可能重叠，以上区间不能直接相加。客户端阶段为声明值，不用于鉴权和计费。'));
    return box;
}
$('trend-metric').onchange=refresh;

let directBusy=false, limitsLoaded=false, directDirty=false;
async function refreshDirect(){
 const data=await api('/am/admin/config');
 if(tab!=='direct'||directBusy)return;
 if(!limitsLoaded){showLimits(data.config);limitsLoaded=!limitSave.disabled;}
 renderDirect(data);
}
$('direct-refresh').onclick=()=>refreshDirect().catch(showError);
async function saveDirect(changes,user_id='',clear=false){
 if(directBusy)return;
 directBusy=true;
 try{
  const data=await api('/am/admin/config',{action:'direct',user_id,config:changes,clear});
  if(!data.direct)throw Error('未能确认配置，请刷新核对');
  if(!user_id && !('enabled' in changes))directDirty=false;
  renderDirect(data,true);
  if(!directDirty)$('direct-feedback').textContent='已保存';
 }finally{directBusy=false;}
}
function renderDirect(data,reset=false){

 const d=data.direct,state=$('direct-state'),toggle=$('direct-switch'),form=$('direct-form');
 if(!d){state.textContent='服务端暂未提供直连保护状态，请确认各实例已更新并重启。';toggle.disabled=form.querySelector('button').disabled=true;return;}
 const m=d.metrics,c=d.config, name=id=>data.users.find(u=>u.id===id)?.username||id;
 state.className=d.warning?'warn':'';
 state.textContent=(d.warning?'❌ 保护中 · '+d.warning:cpuPending(m,c,d.hits)?'🟡 CPU 观察中 · 暂未触发保护':'✅ 资源检查正常')+` · 采样 ${time(m.at)} · 管理开关 ${c.enabled?'开':'关'}`;
 const count=kind=>d.active.filter(r=>r.kind===kind).length;
 toggle.classList.toggle('pause',Boolean(c.enabled));
 const capacity=$('direct-capacity');capacity.replaceChildren();
 for(const [label,value] of [
  ...(d.employee_pool?[
   ['员工 API 提交开关',!c.enabled?'直连访问关闭':!c.prompt_enabled?'直连提交关闭':!d.security?'安全状态未知':
     !d.security.programmatic_api_enabled?'程序访问关闭':d.security.maintenance_pause?'维护中':
     !d.security.employee_submit||d.security.pause_api_submit||!d.security.web_submit?'安全策略暂停':'已开启'],
   ['每人在途（含外部等待）',`${d.security?.employee_inflight??'—'} 单`],
   ['最多同时使用',`${c.pool_users??'—'} 人`],
   ['每人运行 / 排队',`${c.user_tasks} / ${c.user_waiting} 单`],
   ['每人工作流提交间隔',`${c.task_interval} 秒`],
   ['全机最多执行（8 台全空闲）',`${Math.max(0,Math.min(c.tasks,c.heavy,8-c.workers))} 单`],
   ['网页预留',`${c.workers} 台`],['全机在途上限',`${c.tasks+c.waiting} 单`]]:[]),
  ['同时上传上限',`${Math.min(c.uploads,c.heavy)} 个请求`],
  ['全机上传频率',`${c.per_minute} 次 / 60 秒`],
  ['每账号上传间隔',`至少 ${data.config.api_upload_interval_seconds} 秒`],
  ['同时下载上限',`${c.downloads} 个请求`],
  ['状态与列表查询',`${c.queries} 次 / 秒`]]){
  const card=el('div');card.className='card';card.append(el('span',label),el('strong',value));capacity.append(card);
 }
 if(d.employee_pool){
  state.textContent+=' · 网页排队时新单让行，网页运行时最多补至 1 单 API。优先分给当前运行数较少的员工。上传和执行共用通道，外部等待仍占在途和人数名额。网页预留为 0 时，网页可能要等执行位释放。';
 }
 const cards=$('direct-cards');cards.replaceChildren();
 for(const [label,value] of [['CPU',number(m.cpu)+'%'],['系统负载',number(m.load)],['可用内存',number(m.memory)+' GiB'],
  ['磁盘扣除预留后',number(m.free==null||m.reserved==null?null:m.free-m.reserved)+' GiB'],['空闲 Worker',m.idle??'—'],['磁盘忙碌 / IO PSI',`${number(m.busy)}% / ${number(m.psi)}%`],
  ['网页优先队列 运行 / 等待',`${m.running??'—'} / ${m.queued??'—'}`],['网页并发上传 / 暂停线',`${count('web')} / ${c.web_uploads??'—'}`],['直连上传 / 下载',`${count('upload')} / ${count('download')}`],
  [d.employee_pool?'员工 API 运行 / 排队':'交付重试 运行 / 等待',`${count('running')} / ${count('queued')}`]]){
  const card=el('div');card.className='card';card.append(el('span',label),el('strong',value));cards.append(card);
 }
 toggle.disabled=false;toggle.textContent=c.enabled?'暂停直连 API':'恢复直连 API';
 toggle.onclick=()=>saveDirect({enabled:c.enabled?0:1}).catch(showError);
 const thresholds=['cpu','cpu_seconds','cpu_critical','memory','disk','busy','io_seconds','io_critical','io_resume','short_resume','short_recover','psi','load','running','queued','web_uploads','workers','sample_ttl','recover'];
 const isolation=['pixels','isolate','cores','ram','read','write'];
 $('direct-version').hidden=thresholds.every(key=>key in d.fields);
 for(const [key,[initial,min,max,label]] of Object.entries(d.fields)){
  if(key==='enabled')continue;
  let input=form.elements.namedItem(key);
  if(!input){
   const group=thresholds.includes(key)?'thresholds':isolation.includes(key)?'isolation':'channels';
   const wrap=el('label'),caption=el('span',label);
   caption.append(el('small',`默认 ${initial} · 范围 ${min}–${max}`));
   input=el('input');
   Object.assign(input,{type:'number',required:true,name:key,min,max,value:c[key]});
   wrap.append(caption,input);$('direct-'+group).append(wrap);
  }else if(!directDirty && document.activeElement!==input)input.value=c[key];
 }
 form.querySelector('button').disabled=false;
 form.oninput=()=>{directDirty=true;$('direct-feedback').textContent='尚未保存';};
 form.onsubmit=e=>{e.preventDefault();saveDirect(Object.fromEntries([...new FormData(form)].map(([k,v])=>[k,Number(v)]))).catch(showError);};
 if(reset||!$('direct-accounts').contains(document.activeElement)){
  table('direct-accounts',['用户','直连状态','分项权限 · 点击切换','上传 / 下载','当前请求','冷却至','上传间隔（秒）','操作'],data.users.filter(u=>!u.admin).map(u=>{
   const a=d.accounts[u.id]||{},enabled=a.enabled!==0,stats=d.stats.filter(r=>r.owner===u.id);
   const traffic=k=>size(stats.find(r=>r.kind===k)?.bytes||0);
   const interval=el('input');Object.assign(interval,{type:'number',min:60,max:86400,value:a.interval||60});
   const ops=el('div');ops.append(button('保存间隔',()=>{if(interval.reportValidity())return saveDirect({interval:Number(interval.value)},u.id);}),
    button(enabled?'暂停':'恢复',()=>saveDirect({enabled:enabled?0:1},u.id)),button('解除冷却',()=>saveDirect({},u.id,true)));
   const permissions=el('div');permissions.className='api-permissions';
   for(const [key,label] of [['prompt','提交'],['upload','上传'],['query','查询'],['download','下载']]){
    const on=(a[key]??1)===1;
    const toggle=button(`${label} ${on?'开':'关'}`,()=>saveDirect({[key]:on?0:1},u.id));
    toggle.setAttribute('aria-pressed',String(on));toggle.disabled=!('task_interval' in d.fields);
    toggle.setAttribute('aria-label',`${u.username} ${label} ${on?'已开':'已关'}`);permissions.append(toggle);
   }
   return [u.username,enabled?'开启':'暂停',permissions,`${traffic('upload')} / ${traffic('download')}`,d.active.filter(r=>r.owner===u.id).map(r=>r.kind).join('、'),time(d.cooling[u.id]),interval,ops];
  }));
 }
 if($('direct-prompts')){
  if(d.prompts?.length)table('direct-prompts',['时间','账号','端口','对端 IP','客户端','请求大小','节点数','耗时','结果','任务 ID'],
   d.prompts.map(r=>[time(r.at),name(r.owner),r.port,r.peer,r.client,size(r.bytes),r.nodes,`${r.ms} ms`,
    `${r.status===200?'✅':'❌'} ${r.status} ${r.code||''}`,r.prompt_id]));
  else $('direct-prompts').textContent=d.prompts?'暂无提交记录。拒绝信息见下方。':'等待实例加载提交记录功能。';
 }
 renderDiagnostics(d,name,data.users,reset);
}


const units={web_uploads:' 个',running:' 个',queued:' 个',workers:' 个',cpu:'%',busy:'%',psi:'%',memory:' GiB',disk:' GiB',sample_ttl:' 秒'};
const labelMap={cpu:'CPU',busy:'磁盘忙碌',psi:'IO PSI',memory:'可用内存',disk:'扣除预留后磁盘',load:'负载',web_uploads:'网页并发上传',queued:'网页等待',running:'网页运行',workers:'空闲 Worker',sample_ttl:'快照年龄'};
const metric=(v,u='',precision=1)=>v==null?'—':number(v,precision)+u;
const pct=v=>metric(v,'%');
const reading=(k,v)=>v==null?'—':Number(v.toFixed(3))+(units[k]||'');
const cpuPending=(m,c,hits)=>m.cpu>=c?.cpu && m.cpu_elapsed!=null && m.cpu_elapsed<c.cpu_seconds && !hits?.some(([k])=>k==='cpu');
const showHits=hits=>(hits||[]).map(([k,v,t])=>`${labelMap[k]||k} ${v}${units[k]||''} ${['memory','disk','workers'].includes(k)?'≤':'≥'} ${reading(k,t)}`).join('，');
function checks(m,limits,hits,age){
 const grid=el('div');grid.className='resource-checks';
 const values={...m,workers:m.idle,sample_ttl:age,disk:m.free==null||m.reserved==null?null:m.free-m.reserved};
 const stale=age==null||age<0||age>=limits?.sample_ttl;
 for(const [k,label] of Object.entries(labelMap)){
  const v=values[k],t=limits?.[k];
  const unknown=v==null||t==null||!hits||(stale&&k!=='sample_ttl')||age<0;
  const fail=hits?.some(([key])=>key===k);
  const pending=k==='cpu'&&cpuPending(m,limits,hits)||k==='busy'&&!fail&&m.io_window?.observing;
  const row=el('div');row.className=unknown?'unknown':fail?'fail':pending?'pending':'pass';
  const status=unknown?'⚪ 数据不足':fail?'❌ 触发':pending?'🟡 观察中':'✅ 正常';
  const op=['memory','disk','workers'].includes(k)?'≤':'≥';
  let text=`${reading(k,v)} · 暂停 ${op} ${reading(k,t)}`;
  if(k==='cpu'&&limits?.cpu_seconds){
   text=`${reading(k,v)} · ≥ ${t}% 持续 ${limits.cpu_seconds} 秒或 ≥ ${limits.cpu_critical}% 立即暂停`;
   if(!unknown&&pending)text+=` · 已连续 ${Math.floor(m.cpu_elapsed*10)/10} / ${limits.cpu_seconds} 秒`;
  }
  if(k==='busy'&&limits?.io_critical&&m.io_window){
   text=`${reading(k,v)} · ≥ ${t}% 持续 ${limits.io_seconds} 秒或 ≥ ${limits.io_critical}% 持续 2 秒，≥ 85% 立即暂停`;
   if(!unknown&&pending)text+=` · 已连续 ${number(m.io_window.elevated)} 秒，严重 ${number(m.io_window.severe)} 秒`;
  }
  row.append(el('b',`${status} · ${label}`),el('span',text));
  grid.append(row);
 }
 return grid;
}
function explain(box,m,hits,missing){
 box.replaceChildren();
 const line=t=>box.append(el('p',t));
 if(missing)line('⚪ 缺少资源快照 · '+missing);
 if(hits?.length)line('❌ 采样时达到阈值 · '+showHits(hits));
 if(m.web_upload)line('网页正在上传，优先保留资源。');
 const {disk,other}=m.protection||{};
 const stable=t=>`${t.since==null?0:Math.max(0,Math.floor(m.at-t.since))} / ${t.required} 秒`;
 if(disk?.required){
  const tier={short:'短时波动',sustained:'持续压力',critical:'严重压力',uncertain:'采样连续性待确认'}[disk.tier]||'磁盘保护';
  line(`${disk.since==null?"❌ 未达恢复条件":"⏳ 恢复中"} · ${tier} · 磁盘恢复要求低于 ${disk.target}% · 当前 ${pct(m.busy)} · 已稳定 ${stable(disk)}`);
  line(disk.last?`首次触发 ${time(disk.first)} · 最近 ${time(disk.last)} · ${pct(disk.trigger)} ≥ ${disk.limit}%`:'沿用已有暂停标志，本轮采样未观察到最初触发值。');
  if(disk.reset)line(`最近重置 ${time(disk.reset)} · ${disk.why}`);
 }
 for(const [key,t] of Object.entries(m.protection?.resources||{})){
  const name={cpu:'CPU',memory:'可用内存',disk:'磁盘余量',psi:'IO PSI',load:'一分钟负载'}[key];
  const op=['memory','disk'].includes(key)?'>':'<';
  const unit=['cpu','psi'].includes(key)?'%':['memory','disk'].includes(key)?' GiB':'';
  line(`${t.since==null?'❌ 未达恢复条件':'⏳ 恢复中'} · ${name} ${op} ${t.target}${unit} · 已稳定 ${stable(t)} · 最近触发 ${time(t.last)} ${showHits(t.hits)}`);
 }
 if(other?.required){
  line(`${other.since==null?"❌ 未达恢复条件":"⏳ 恢复中"} · 其他资源已稳定 ${stable(other)} · 首次触发 ${time(other.first)} · 最近 ${time(other.last)} ${showHits(other.hits)}`);
  if(other.reset)line(`最近重置 ${time(other.reset)} · ${showHits(other.criteria)}`);
 }
}
function showDiagnosis(r,user){
 const m=r.metrics,info=m.diagnosis,box=$('diagnosis');
 box.replaceChildren(el('h2',user+' · '+r.message),el('p',`${time(r.at)} · ${r.code} · 本分钟 ${r.count} 次`));
 const line=t=>box.append(el('p',t));
 if(info){
  line(`${info.source||'直连判定'} · ${info.binding||'识别信息未知'} · ${info.phase} · 端口 ${info.port??'—'} · ${info.route||'—'}`);
  if(info.client)line(`对端 IP ${info.peer||'—'} · 客户端 ${info.client} · 请求大小 ${size(info.bytes)}`);
  if(info.interval)line(`最短间隔 ${info.interval} 秒 · 已间隔 ${metric(info.elapsed,' 秒',2)} · 建议等待 ${metric(info.retry,' 秒',0)}`);
  if(info.retry!=null&&!info.interval)line(`当时建议等待 ${info.retry} 秒，恢复时间取决于实时资源。`);
 }else line('旧记录未保存请求来源、触发阈值和恢复计时。合并记录可能保留的是首次采样。');
 const reason=el('div');reason.className='diagnostic-block';box.append(reason);
 explain(reason,m,info?.hits,info?.missing||(!m.at?'旧记录未保存快照':''));
 const stats=x=>`CPU ${pct(x.cpu)} · 磁盘忙碌 ${pct(x.busy)} · IO PSI ${pct(x.psi)} · 可用内存 ${metric(x.memory,' GiB')} · 负载 ${number(x.load)}`;
 box.append(el('h4','拒绝时的暂停条件'),checks(m,info?.limits,info?.hits,info?.age),el('h4','资源快照'));
 line(`采样端口 ${m.sampler_port??'—'} · PID ${m.sampler??'—'} · 采样时间 ${time(m.at)} · 快照年龄 ${metric(info?.age,' 秒',3)}`);
 line(stats(m));
 if(m.device)line(`${m.device} · 读 / 写 ${number(m.read_rate)} / ${number(m.write_rate)} MiB/s · 延迟 ${number(m.read_ms)} / ${number(m.write_ms)} ms · 队列深度 ${number(m.queue_depth,2)}`);
 if(info?.first&&r.count>1){
  box.append(el('h4','分钟聚合'));
  line(`首次 ${time(info.first.at)} · ${info.first.request.route||'—'} · ${stats(info.first.metrics)}`);
  line('峰值（内存取最低） · '+stats(info.peak));
 }
 if(m.top_io?.length){
  box.append(el('h4','附近采样的进程读写 · '+time(m.process_at)));
  for(const p of m.top_io)line(`${p.name} (${p.pid}) · 读取 ${p.read} MiB/s · 写入 ${p.write} MiB/s`);
 }
 $('direct-detail').showModal();
}
function renderTrend(rows){
 const box=$('disk-trend');box.replaceChildren();
 if(!rows?.length){box.append(el('p','暂无趋势数据'));return;}
 const node=tag=>document.createElementNS('http://www.w3.org/2000/svg',tag);
 const svg=node('svg');svg.setAttribute('viewBox','0 0 900 100');svg.setAttribute('preserveAspectRatio','none');
 for(const [at,io,psi,cpu] of rows){
  const x=890-(rows.at(-1)[0]-at);
  [io,psi,cpu].forEach((v,i)=>{
   const rect=node('rect'),title=node('title');title.textContent=`${time(at)} · IO ${io}% · PSI ${psi}% · CPU ${cpu}%`;
   for(const [key,value] of Object.entries({x:x+i*3,y:100-v,width:3,height:v,fill:['#006a55','#b84912','#315fb5'][i]}))rect.setAttribute(key,value);
   rect.append(title);svg.append(rect);
  });
 }
 box.append(svg,el('p',`${time(rows[0][0])} 至 ${time(rows.at(-1)[0])} · 绿为磁盘忙碌，橙为 IO PSI，蓝为 CPU（0–100%）`));
}
function renderDiagnostics(d,name,users,reset){
 const m=d.metrics,r=d.report||{},health=d.health||[];
 explain($('direct-explain'),m,d.hits,d.missing);
 $('direct-checks')?.replaceChildren(checks(m,d.config,d.hits,m.at?d.server_at-m.at:null));
 table('direct-denials',['最近时间','账号','详情','错误码','原因','次数','端口','CPU / IO / PSI','可用内存'],d.denials.map(row=>{
  const s=row.metrics;
  return [time(row.at),name(row.owner),button('诊断',()=>showDiagnosis(row,name(row.owner))),row.code,row.message,row.count,s.diagnosis?.port,
   [s.cpu,s.busy,s.psi].map(pct).join(' / '),metric(s.memory,' GiB')];
 }));
 if(!d.denials.length)$('direct-denials').replaceChildren(el('p','暂无拒绝记录'));
 const disk=$('disk-values');disk.replaceChildren();
 for(const [label,value] of [['设备',m.device||'—'],['读 / 写 MiB/s',number(m.read_rate,2)+' / '+number(m.write_rate,2)],['读 / 写 IOPS',number(m.read_iops)+' / '+number(m.write_iops)],['读 / 写延迟 ms',number(m.read_ms,2)+' / '+number(m.write_ms,2)],['平均队列深度',number(m.queue_depth,2)],['CPU 等待 IO',pct(m.iowait)],['PSI some / full',pct(m.psi)+' / '+pct(m.psi_full)],['忙碌均值 10 秒 / 60 秒',pct(m.avg10)+' / '+pct(m.avg60)],['60 秒峰值 · 达线样本',`${pct(m.peak60)} · ${m.hot60??'—'} / ${m.samples60??'—'}`]]){
  const card=el('div');card.className='card';card.append(el('span',label),el('strong',value));disk.append(card);
 }
 renderTrend(r.trend);
 $('process-note').textContent=`进程 IO 前 12 项 · ${time(r.process_at)} · 约每 5 秒采样，CPU 按单核 100% 计算。${r.partial?'本轮扫描达到预算，仅展示部分进程。':''}`;
 table('process-list',['进程','PID','端口','CPU','读取 MiB/s','写入 MiB/s'],(r.top||[]).map(p=>[p.name,p.pid,p.port,pct(p.cpu),p.read,p.write]));
 table('worker-list',['端口','PID','账号','任务','写入阶段','预留写入','可写媒体'],(r.workers||[]).map(w=>[w.port,w.pid,w.owner?name(w.owner):'—',w.task||'空闲',w.stage,size(w.inflight),w.media?.join('、')||'—']));
 table('transfer-list',['账号','通道','开始时间'],d.active.filter(a=>['web','upload','download'].includes(a.kind)).map(a=>[name(a.owner),{web:'网页上传',upload:'直连上传',download:'直连下载'}[a.kind],time(a.started)]));
 $('health-note').textContent=`采样端口 ${m.sampler_port??'—'} · PID ${d.sampler_pid??'—'} · 耗时 ${metric(m.sample_ms,' ms',2)} · 快照年龄 ${metric(m.at&&d.server_at?d.server_at-m.at:null,' 秒',2)}。按实例启动后累计，首表写锁统计仅覆盖账号租约和直连共享库。`;
 table('health-list',['端口','角色','最近成功','当选次数','采样或读取失败','缺快照轮次','诊断异常','写锁申请','等待 ≥10ms','锁错误','平均 / 最长等待 ms'],health.map(h=>[h.port,h.leader?'采样':'读取',time(h.last_ok),h.elections,h.failures,h.missing,h.diagnostic_errors,h.writes,h.slow,h.locked,`${h.writes?number(h.wait_ms/h.writes,2):'—'} / ${number(h.max_ms,2)}`]));
 renderWriters(d.writers);
 renderWebUsage(d,users,reset);
}
function renderWriters(data){
 const filter=$('writer-db');
 if(!filter)return;
 const dbNames={scheduler:'调度',agent:'Agent',history:'历史',leases:'租约与直连'};
 const ops=data?.operations||[], ports=data?.ports||[];
 $('writer-note').textContent=ports.length?`已收到 ${ports.join('、')} 的显式写事务快照。未上报的进程不计入。WAL 帧数为只读估算。`:'等待实例上报写事务快照';
 table('db-files',['数据库','主文件','WAL 文件','待回写帧 / 总帧'],(data?.files||[]).map(f=>[dbNames[f.name],size(f.size),size(f.wal),f.frames==null?'—':`${f.pending} / ${f.frames}`]));
 const active=data?.active||[], phases={waiting:'等待',holding:'持锁',committing:'提交',rolling_back:'回滚',statement:'执行语句'};
 $('writer-active').textContent=active.length?active.map(r=>`${r.port} ${r.op} ${phases[r.phase]||r.phase} ${r.ms} ms`).join(' · '):'快照中未发现持续 1 秒以上的写操作';
 const render=()=>table('writer-list',['端口','数据库','操作','近 1 / 5 分钟','次/秒（近 1 分钟）','忙锁 1 / 5 分钟','等待 P50 / P95 / P99 / 最长','持锁 P95 / 最长','心跳重试成功 / 耗尽','累计申请'],
  ops.filter(r=>!filter.value||r.db===filter.value).map(r=>[r.port,dbNames[r.db],r.op,`${r.minute} / ${r.five}`,number(r.minute/60,2),`${r.busy} / ${r.busy5}`,r.wait.map(v=>number(v,2)).join(' / '),r.held.map(v=>number(v,2)).join(' / '),r.op==='scheduler_store.heartbeat'?`${r.retries} / ${r.exhausted}`:'—',r.count]));
 filter.onchange=render;
 render();
}
function renderWebUsage(d,users,reset){
 const box=$('web-usage');
 if(!d.web_usage){box.textContent='等待服务端更新并重启后提供网页统计。';return;}
 if(!reset&&(box.contains(document.activeElement)||box.dataset.editing))return;
 const usage=new Map(d.web_usage.map(x=>[x.owner,x]));
 const sorted=users.filter(u=>!u.admin).sort((a,b)=>(usage.get(b.id)?.recent||0)-(usage.get(a.id)?.recent||0));
 table('web-usage',['账号','任务 / 分','查询 / 分','上传 / 分','上传中','观察','网页上限（次 / 分钟）','操作'],sorted.map(u=>{
  const {recent=0,active=0}=usage.get(u.id)||{},warn=recent>=10||active>=3;
  const mark=el('span',warn?'建议复核':'—');if(warn)mark.className='hit';
  const input=el('input');Object.assign(input,{type:'number',required:true,min:0,max:600,value:d.accounts[u.id]?.web_max||0});
  input.setAttribute('aria-label',u.username+' 网页上传上限');input.oninput=()=>{box.dataset.editing='1';};
  const usageInfo=d.web_activity?.[u.id];
  return [u.username,usageInfo?.tasks??0,usageInfo?.reads??0,recent,active,mark,input,button('保存网页上限',async()=>{
   if(!input.reportValidity()||directBusy)return;
   const web_max=Number(input.value);
   await saveDirect({web_max},u.id);delete box.dataset.editing;
   $('web-feedback').textContent=`${u.username} · ${web_max?`网页上传每 60 秒最多 ${web_max} 次`:'已关闭网页上传频率限制'}`;
  })];
 }));
}
refresh();
