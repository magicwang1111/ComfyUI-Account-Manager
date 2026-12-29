// Employee self-service. No credentials are kept in browser storage.
const permissions = {upload:'上传素材', submit:'提交任意工作流', jobs:'本人任务', history:'本人历史', download:'本人结果'};
const messages = {
  key_already_issued:'该账号已有签发记录，请联系管理员查看、轮换或恢复密钥。', api_user_disabled:'账号的程序访问已被停用，请联系管理员。',
  https_required:'请使用 HTTPS 申请页。',
  client_certificate_required:'未识别这台电脑的设备证书。请使用公司配置好的电脑和浏览器，或联系运维完成首次配置。无需填写指纹。',
  staff_browser_required:'请使用普通员工账号在已登记的浏览器中登录。',
  request_exists:'已有申请，请刷新状态。', request_limit:'待处理申请已达上限。',
  request_unavailable:'申请状态已变化，请刷新后核对。', api_expired:'授权已过期，请重新申请。',
  invalid_application:'请刷新页面并输入新的 6 位动态码。', session_expired:'登录已过期，请重新登录。',
};
function add(parent, tag, text) {
  const el = document.createElement(tag);
  if (text) el.textContent = text;
  parent.append(el);
  return el;
}
async function request(data) {
  const response = await fetch(portal ? '/apply/'+port+'/request' : '/am/api-request', {credentials:'same-origin', cache:'no-store', redirect:'error',
    ...(data && {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)})});
  const result = await response.json();
  if (!response.ok) throw new Error(messages[result.error] || result.error || '请重新登录。');
  return result;
}
function openRequest() {
  if (document.querySelector('#am-api-dialog')) return;
  const dialog = add(document.body, 'dialog');
  dialog.id = 'am-api-dialog';
  dialog.setAttribute('aria-label', '申请 API');
  dialog.style.cssText = 'padding:0;border:0;border-radius:16px;width:min(450px,92vw);max-height:90vh;background:#192027;color:#eef4f6;box-shadow:0 22px 90px #0008';
  const root = dialog.attachShadow ? add(dialog,'div').attachShadow({mode:'closed'}) : dialog;
  add(root, 'style', `*{box-sizing:border-box}section{padding:24px;font:14px/1.6 system-ui;color:#edf4fa}header,footer,.line{display:flex;gap:10px;align-items:center;flex-wrap:wrap}header,.line{justify-content:space-between}h2{font-size:20px;margin:0}p{color:#bccbd5;margin:12px 0}strong{color:#75e3c8}label{display:block;margin:12px 0 6px}input:not([type=checkbox]){box-sizing:border-box;background:#10161c;color:white;border:1px solid #475360;border-radius:8px;padding:10px;width:100%;font:inherit}input[type=checkbox]{accent-color:#77e0c5}button{border:0;border-radius:8px;padding:9px 14px;color:#e4ecf2;background:#34424f;cursor:pointer;font:inherit}button.primary{background:#84ead1;color:#10382f;font-weight:650}button:disabled{opacity:.5;cursor:wait}footer{margin-top:20px;justify-content:flex-end}aside{color:#ffba9e;overflow-wrap:anywhere;margin-top:12px}code{display:block;font:13px/1.7 monospace;overflow-wrap:anywhere;color:#a8f1df;user-select:all}article{background:#11181e;border-radius:10px;padding:12px;margin-top:12px}.line{margin:5px 0}small{color:#a7bac7}fieldset{display:flex;flex-wrap:wrap;gap:4px 12px;border:0;padding:0;margin:6px 0}fieldset label{margin:0}`);
  const panel=add(root,'section'), header=add(panel,'header');
  add(header,'h2','申请 API');
  const close=add(header,'button','关闭');
  close.onclick=()=>dialog.close();
  const body=add(panel,'main'), notice=add(panel,'aside'), footer=add(panel,'footer');
  notice.setAttribute('role','status');
  let busy=false;
  dialog.oncancel=e=>{if(busy)e.preventDefault()};
  dialog.onclose=()=>{body.replaceChildren();dialog.remove()};
  async function run(fn) {
    if (busy) return;
    busy=true; notice.textContent=''; close.disabled=true;
    footer.querySelectorAll('button').forEach(b=>b.disabled=true);
    try { await fn(); }
    catch(e) { notice.textContent=e instanceof TypeError ? '连接异常，请先刷新核对状态。如已签发但未保存，请联系管理员。' : e.message; }
    finally { busy=false; close.disabled=false; footer.querySelectorAll('button').forEach(b=>b.disabled=false); }
  }
  function button(text, fn, primary=false) {
    const b=add(footer,'button',text); if(primary)b.className='primary'; b.onclick=()=>run(fn);
  }
  function otpInput() {
    const box=add(add(body,'label','Google 动态码（请使用新的 6 位码）'),'input');
    box.inputMode='numeric'; box.autocomplete='one-time-code'; box.maxLength=6;
    return ()=>{const code=box.value.trim();box.value='';if(!/^\d{6}$/.test(code))throw Error('请输入 6 位动态码。');return code};
  }
  async function refresh() {
    body.replaceChildren();footer.replaceChildren();button('刷新状态',refresh);
    const r=await request();
    const state={none:'新申请',pending:'待审批',approved:'已批准 · 待领取',claimed:'已领取',cancelled:'已取消',rejected:'已拒绝',expired:'已过期'};
    if(portal) Object.assign(state,{pending:'签发未完成',approved:'签发未完成',claimed:'已签发'});
    const card=add(body,'article');
    add(card,'strong',state[r.state]);
    add(card,'div',`${r.name}　${r.ip}　端口 ${r.port}`);
    if(r.certificate) add(card,'small',`已识别设备 · 证书尾号 ${r.certificate}`);
    else add(card,'small','程序统一使用 https://'+location.hostname+':8443。');
    if(portal && r.read_only){
      add(body,'p','隔离测试仅提供状态查询，自助发钥已停用。');
      return;
    }
    if(portal && r.state!=='claimed') {
      if(['pending','approved'].includes(r.state)) {
        add(body,'p','请刷新状态。如果仍未完成，可取消后用新的动态码重试。');
        button('取消申请',async()=>{await request({action:'cancel',id:r.id});await refresh()});return;
      }
      add(body,'p','验证后自动签发，支持上传、提交工作流、查询本人任务与历史、下载本人结果。提交工作流可能产生费用。');
      const otp=otpInput();
      button('提交申请',async()=>{
        const result=await request({action:'apply',otp:otp()});
        body.replaceChildren();footer.replaceChildren();
        add(body,'strong','已自动签发 API Key');
        add(body,'p','完整密钥只显示一次，请立即复制到安全存储。关闭后如需找回，请联系管理员。');
        const value=add(add(body,'article'),'code',result.secret);
        button('已保存，关闭',()=>dialog.close());
        button('复制密钥',async()=>{await navigator.clipboard.writeText(value.textContent);notice.textContent='已复制，请妥善保管并及时清理剪贴板。'},true);
      },true);
      return;
    }
    if(r.key_id){
      add(card,'div',r.label);add(card,'code',`am_live_${r.key_id}.••••`);
      add(card,'small','核对时只提供上面的标识，不要发送完整密钥。');
      add(card,'div',r.scopes.map(k=>permissions[k]).join(' · '));
    }
    if(!r.enabled) add(body,'p','程序访问当前未开放。申请和审批不会开启全局访问。');
    if(['pending','approved'].includes(r.state)) {
      add(body,'p',`${r.state==='pending'?'等待管理员审批':r.certificate?'请立即保存完整密钥，只显示一次':'请联系管理员私下领取'}。截止 ${new Date(r.until*1000).toLocaleString()}`);
      button('取消申请',async()=>{if(confirm('取消这次申请？')){await request({action:'cancel',id:r.id});await refresh()}});
      if(r.state==='approved' && r.certificate) {
        add(body,'p',r.expires?'密钥有效至 '+new Date(r.expires*1000).toLocaleString():'密钥长期有效，直至撤销。');
        const otp=otpInput();
        button('领取 API Key',async()=>{
          const result=await request({action:'claim',id:r.id,otp:otp()});
          body.replaceChildren();footer.replaceChildren();
          add(body,'p','完整密钥只显示一次。请保存到本机安全存储，不要发给任何人或 AI。');
          const value=add(add(body,'article'),'code',result.secret);
          button('已保存，关闭',()=>dialog.close());
          button('复制密钥',async()=>{await navigator.clipboard.writeText(value.textContent);notice.textContent='已复制，请妥善保管并及时清理剪贴板。'},true);
        },true);
      }
      return;
    }
    if(r.state==='claimed') {
      if(portal){add(body,'p','如需找回密钥或更换来源 IP，请联系管理员。');return;}
      add(body,'p','请凭标识联系管理员核对交付情况。遗失时请联系管理员撤销并重新申请。');
      button('另申请一把',form);return;
    }
    form();
  }
  function form() {
    footer.replaceChildren();button('刷新状态',refresh);
    const name=add(add(body,'label','工具名称或用途'),'input');name.maxLength=80;name.placeholder='例如 商品图助手';
    const group=add(body,'fieldset');
    for(const [id,title] of Object.entries(permissions)) {
      const label=add(group,'label'), box=add(label,'input');box.type='checkbox';box.value=id;box.checked=true;label.append(title);
    }
    const otp=otpInput();
    button('提交申请',async()=>{
      const scopes=[...group.querySelectorAll(':checked')].map(b=>b.value);
      if(!name.value.trim()||!scopes.length)throw Error('填写工具用途，并至少选择一项权限。');
      await request({action:'apply', label:name.value.trim(), scopes, otp:otp()});await refresh();
    },true);
  }
  dialog.showModal();run(refresh);
}
function mount() {
  const bar=document.querySelector('.side-tool-bar-end');
  const host=bar || document.body;
  const current=document.getElementById('am-api-apply');
  if(current?.parentElement===host)return;
  current?.remove();
  const button=add(host,'button','申请 API');button.id='am-api-apply';button.type='button';
  button.title='申请 API / 查看密钥标识';button.setAttribute('aria-label','申请 API');
  button.style.cssText='border:1px solid #398876;color:#93f0d7;background:#173c37;border-radius:8px;font:600 12px/1.4 system-ui;padding:6px 2px;white-space:normal;cursor:pointer;max-width:100%;min-height:38px';
  // Recent ComfyUI builds no longer expose a stable sidebar footer.
  if(!bar)Object.assign(button.style,{
    position:'fixed',right:'12px',top:'50%',transform:'translateY(-50%)',
    zIndex:'1000',padding:'8px 12px',whiteSpace:'nowrap',pointerEvents:'auto',
    boxShadow:'0 2px 10px #0004',fontSize:'14px'
  });
  button.onclick=()=>{
    if(!entry)return alert('未能获取当前实例的 API 申请地址，请刷新或联系管理员。');
    if(entry.mode==='direct'){
      if(location.protocol==='https:')openRequest();
      else alert(messages.https_required);
      return;
    }
    window.open(entry.application,'_blank','noopener,noreferrer');
  };
}
let entry=null;
async function loadInstance(){
  const response=await fetch('/am/instance',{credentials:'same-origin',cache:'no-store',redirect:'error'});
  if(!response.ok)return;
  const info=await response.json();
  if(info.mode==='direct'){entry=info;return;}
  if(info.mode!=='portal'||info.origin!==location.origin||!info.application)return;
  const link=new URL(info.application);
  if(link.protocol==='https:' && link.hostname===location.hostname && link.pathname===`/apply/${info.port}`)entry=info;
}
const portal=document.body.dataset.amPortal==='true' && location.protocol==='https:';
const port=portal ? location.pathname.split('/').at(-1) : null;
if(portal){
  document.querySelector('#open').onclick=openRequest;
  openRequest();
}else{
  loadInstance().catch(()=>{});
  mount();
  new MutationObserver(mount).observe(document.body,{childList:true,subtree:true});
}
