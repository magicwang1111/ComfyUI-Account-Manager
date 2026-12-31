// Loaded by the shared staff canvas. The browser never handles the program credential.
const panel = document.createElement('dialog');
panel.style.cssText = 'width:min(430px,90vw);padding:24px;background:#202933;color:#eef5fc;border:1px solid #506077;border-radius:14px;font:14px/1.65 system-ui';
document.body.append(panel);
const add = (tag, text, host=panel) => {
    const item = document.createElement(tag);
    item.textContent = text;
    host.append(item);
    return item;
};
function button(label, action, host=panel) {
    const b = add('button',label,host);
    b.style.cssText = 'background:#365477;color:white;border:none;border-radius:7px;cursor:pointer;padding:7px 12px;margin:5px 6px 4px 0;font:inherit';
    b.onclick = async () => {
        b.disabled = true;
        try { await action(); }
        catch (e) { add('p',e.message); }
        finally { b.disabled = false; }
    };
    return b;
}
async function call(body) {
    const r = await fetch('/am/employee',body ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {});
    const data = await r.json();
    if (!r.ok) throw Error(data.message || data.error);
    return data;
}
const date = n => n ? new Date(n*1000).toLocaleString('zh-CN') : '尚无记录';
const mac = /Mac/.test(navigator.platform); // Display only. The gateway verifies the TLS identity.
function launch() {
    if (!mac) { location.href='comfy-am://activate'; return; }
    const link=document.createElement('a');
    link.href='/am/employee/mac';
    link.download='comfy-am-mac.zip';
    link.click();
}
let timer;
function form() {
    panel.replaceChildren();
    add('h2','谷歌身份验证');
    add('p','请输入 Google Authenticator 中新的六位动态验证码。');
    if (mac) add('p','验证后自动下载 Mac 免安装版。首次打开后，API Key 自动保存在本机钥匙串。');
    const code = add('input','');
    code.type='password'; code.maxLength=6; code.inputMode='numeric'; code.autocomplete='one-time-code';
    code.setAttribute('aria-label','谷歌动态验证码');
    code.style.cssText='width:100%;box-sizing:border-box;padding:10px;font-size:20px;letter-spacing:6px;margin-bottom:14px';
    const verify = button('验证并开通',async()=>{
        const otp=code.value; code.value='';
        if (!/^\d{6}$/.test(otp)) throw Error('请输入六位数字。');
        const result = await call({action:mac?'apply_mac':'apply',otp});
        if (result.state==='pending') launch();
        await show();
    });
    code.onkeydown=e=>{if(e.key==='Enter') verify.click();};
    button('返回',show); button('关闭',()=>panel.close()); code.focus();
}
function available(s) {
    return s.eligible && s.enabled && s.verified && s.device_match && (!s.bound_ip || s.bound_ip===s.ip);
}
function ready(s) {
    return available(s) && ['inactive','expired'].includes(s.state);
}
function caption(s) {
    entry.textContent = mac && ready(s) ? '申请 API' : 'API 访问';
}
async function show(start=false) {
    clearTimeout(timer);
    if (!panel.open) panel.showModal();
    panel.replaceChildren();
    button('关闭',()=>panel.close()).style.float='right';
    const s=await call();
    caption(s);
    if (start && mac && ready(s)) return form();
    if (!s.eligible) {
        add('h2','API 未开放'); add('p','请联系管理员开通使用资格'); return;
    }
    const usable=available(s);
    add('h2',!usable?'API 访问受限':s.state==='active'?'API 已开通':'API 访问');
    add('p','用于 Codex、Claude 和本地自动化工具调用 ComfyUI。');
    add('div',`当前来源 IP　${s.ip}　·　设备 ${s.device}`);
    if (s.bound_ip) add('div',`绑定 IP　${s.bound_ip}`);
    const mismatch=!s.device_match || (s.bound_ip && s.bound_ip!==s.ip);
    if (mismatch) add('p','当前 IP 或设备不匹配，已拒绝访问。请联系管理员重置授权。');
    if (!s.verified) add('p','当前设备缺少受管设备证明，请联系管理员核实证书。');
    if (!s.enabled) add('p','全局程序访问暂时关闭。');
    if (s.state==='active') {
        add('div',`授权时间　${date(s.issued)}`); add('div',`最近连接　${date(s.last)}`);
    }
    if (usable) actions(s);
    button('刷新',show);
    if (['pending','active'].includes(s.state)) button('撤销当前授权',async()=>{
        if (confirm('立即撤销程序授权？重新申请需要新的动态码。')) {await call({action:'revoke'});await show();}
    });
}
function actions(s) {
    if (s.state==='pending') {
        add('p',mac?'在下载文件夹中解压，双击打开 Comfy AM。已解压时直接打开，保留这个应用即可。':'请允许打开 Comfy AM。');
        add('p',`等待本机工具激活。请在申请后 2 小时内完成，截止 ${date(s.pickup_until)}。`);
        button('继续开通',launch);
        add('p',mac?'没有自动下载时，点「继续开通」重新下载，无需再申请。':'没有弹出窗口？请联系管理员检查本机组件，无需重复申请。');
        timer=setTimeout(()=>show().catch(e=>add('p',e.message)), Date.now()/1000-s.issued<60?3000:30000);
    } else if (s.state==='active') {
        if (!s.submit) add('p','暂停新增提交，仍可查询已有任务。');
        else add('p',mac?'本机已开通，可以直接使用 Codex 或 Claude。':'已登记当前设备。');
        button('验证连接',async()=>{
            location.href='comfy-am-check://status';
            const hint=add('p','请允许打开本机工具，正在等待新的认证记录。');
            for(let i=0;i<10 && hint.isConnected && panel.open;i++) {
                await new Promise(resolve=>setTimeout(resolve,1500));
                const latest=await call();
                if (!hint.isConnected || !panel.open) return;
                if (!available(latest) || latest.state!=='active' || latest.submit!==s.submit) return show();
                if (latest.last>s.last) {
                    hint.textContent='已收到设备连接记录　'+date(latest.last); return;
                }
            }
            hint.textContent='尚未收到新记录，请联系管理员检查本机连接。';
        });
        if (mac) button('重新下载免安装版',launch);
        button('复制 API 入口地址',()=>navigator.clipboard.writeText(location.origin));
    } else {
        add('p',s.state==='expired'?'初始化已过期，请重新验证。':'当前状态　未开通');
        if (mac) add('p','开通后，API Key 自动保存在这台 Mac 的钥匙串中。');
        if (ready(s)) button('申请 API',form);
    }
    if (!mac) button('下载调用工具',()=>{location.href='/am/employee/tool';});
    if (mac && s.state==='active') {
        button('复制给 AI 的说明',async()=>{
            const note='请使用我从公司 ComfyUI 下载并已打开的 Comfy AM.app。先核验应用签名，使用包内 Contents/MacOS/comfy-am 运行 doctor --json，按 Contents/Resources/skills/comfy-am/SKILL.md 操作。禁止读取密钥、绕过系统安全提示或自动重提任务。先检查连接，不提交。';
            try { await navigator.clipboard.writeText(note); add('p','已复制，请粘贴给 Codex 或 Claude Code。'); }
            catch { add('p',note); }
        });
    } else if (!mac) button('AI 调用说明',()=>add('p','让 Codex 或 Claude 运行 comfy-am doctor --json，再用 nodes search 和 workflow validate 检查。只在已授权时提交，断线后按 request_id 恢复。'));
}
panel.onclose=()=>clearTimeout(timer);
const entry=button('API 访问',()=>show(true),document.body);
if (mac) call().then(caption).catch(()=>{});
entry.style.cssText+=';position:fixed;bottom:14px;right:16px;z-index:1000;font-size:13px;box-shadow:0 2px 8px #0005';
