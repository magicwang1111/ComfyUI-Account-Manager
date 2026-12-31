// Loaded by the shared staff canvas. The browser never handles the program credential.
const panel = document.createElement('dialog');
panel.style.cssText = 'width:min(430px,90vw);padding:24px;background:#202933;color:#eef5fc;border:1px solid #506077;border-radius:14px;font:14px/1.65 system-ui';
document.body.append(panel);
const add = (tag, text, host=panel) => {
    const item = document.createElement(tag);
    item.textContent = text;
    if (tag==='h2') item.style.cssText='font-size:19px;font-weight:650;margin:0 0 10px;line-height:1.55';
    if (tag==='p') item.style.cssText='margin:6px 0 10px;line-height:1.65';
    if (tag==='div') item.style.cssText='font-size:12px;color:#b5c7db;margin:3px 0';
    if (tag==='details') item.style.cssText='margin:10px 0;cursor:pointer;color:#c0d4e9';
    host.append(item);
    return item;
};
function button(label, action, host=panel) {
    const b = add('button',label,host);
    b.style.cssText = 'background:#365477;color:white;border:none;border-radius:7px;cursor:pointer;padding:7px 12px;margin:5px 6px 4px 0;font:inherit';
    if (['申请 API','验证并开通','复制给 AI 的说明'].includes(label)) {
        b.style.cssText+=';background:#2468b8;font-weight:600;box-shadow:inset 0 0 0 1px #5294df';
    }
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
function manualLaunch() {
    if (!mac) { location.href='comfy-am://activate'; return; }
    const link=document.createElement('a');
    link.href='/am/employee/mac';
    link.download='comfy-am-mac.zip';
    link.click();
}
let timer;
function form(s) {
    panel.replaceChildren();
    add('h2','谷歌身份验证');
    if (edition(s)==='mac_python') add('p','使用 Mac Python 版，无需安装 App。本机需有 Python 3.10 或更高版本。');
    add('p','输入 Google Authenticator 中新的六位动态码。');
    add('p','密钥会自动保存在'+(mac?'本机钥匙串。':'当前 Windows 账号下。'));
    const code = add('input','');
    code.type='password'; code.maxLength=6; code.inputMode='numeric'; code.autocomplete='one-time-code';
    code.setAttribute('aria-label','谷歌动态验证码');
    code.style.cssText='width:100%;box-sizing:border-box;padding:8px 12px;font-size:20px;letter-spacing:6px;margin:4px 0 12px;background:#121c27;color:white;outline:1px solid #76ace5;border-radius:6px;';
    const verify = button('验证并开通',async()=>{
        const otp=code.value; code.value='';
        if (!/^\d{6}$/.test(otp)) throw Error('请输入六位数字。');
        await call({action:'apply_'+edition(s),otp});
        await show();
    });
    code.onkeydown=e=>{if(e.key==='Enter') verify.click();};
    if (edition(s)==='mac_python' && macProbe(s)) {
        button('复制设备自检说明',()=>copyText(macProbe(s)+'仅自检，不下载、不申请、不激活、不提交。'));
        add('div','首次接入遇到问题，可先把自检说明交给本机 AI，无需验证码。');
    }
    button('返回',show); button('关闭',()=>panel.close()); code.focus();
}
function available(s) {
    return s.eligible && s.enabled && s.verified && s.device_match && (!s.bound_ip || s.bound_ip===s.ip);
}
function ready(s) {
    return available(s) && ['inactive','expired'].includes(s.state) && !missingClient(s);
}
function edition(s) {
    return mac ? (s.mac_python?'mac_python':'mac') : 'windows';
}
function missingClient(s) {
    return s.client_available?.[edition(s)]===false;
}
function caption(s) {
    entry.textContent = ready(s) ? '申请 API' : 'API 访问';
}
async function show(start=false) {
    clearTimeout(timer);
    if (!panel.open) panel.showModal();
    panel.replaceChildren();
    button('关闭',()=>panel.close()).style.float='right';
    const s=await call();
    caption(s);
    if (start && ready(s)) return form(s);
    if (!s.eligible) {
        add('h2','API 未开放'); add('p','请联系管理员开通使用资格'); return;
    }
    const usable=available(s);
    add('h2',!usable?'API 访问受限':s.state==='active'?'API 已开通':s.state==='pending'?'验证成功，最后一步':'API 访问');
    if (usable) actions(s);
    else add('p','用于 Codex、Claude 和本地自动化工具调用 ComfyUI。');
    add('div',`当前来源 IP　${s.ip}`);
    if (s.asset) add('div',`设备编号　${s.asset}`);
    add('div',`证书尾号　${s.device}`);
    if (s.bound_ip) add('div',`绑定 IP　${s.bound_ip}`);
    const mismatch=!s.device_match || (s.bound_ip && s.bound_ip!==s.ip);
    if (mismatch) add('p','当前 IP 或设备不匹配，已拒绝访问。请联系管理员重置授权。');
    if (!s.verified) add('p','当前设备缺少受管设备证明，请联系管理员核实证书。');
    if (!s.enabled) add('p','全局程序访问暂时关闭。');
    if (s.state==='active') {
        add('div',`授权时间　${date(s.issued)}`); add('div',`最近连接　${date(s.last)}`);
    }
    button('刷新',show);
    if (['pending','active'].includes(s.state)) button('撤销当前授权',async()=>{
        if (confirm('立即撤销程序授权？重新申请需要新的动态码。')) {await call({action:'revoke'});await show();}
    });
}
function macProbe(s) {
    if (!/^MAC-[0-9A-F]{10}$/.test(s.asset) || !/^[a-f0-9]{64}$/.test(s.certificate) ||
        s.device!==s.certificate.slice(-12)) return '';
    return `请在登录网页的同一 macOS 用户下操作，不用 sudo。仅验证连接，不读取或展示任何凭据。设备 ${s.asset}，登记证书 SHA-256 ${s.certificate}。用 /usr/bin/security find-identity -p ssl-client "$HOME/Library/Keychains/login.keychain-db" 和 find-certificate -a -Z -c ${s.asset} 辅助诊断，不打印清单。发现过期、撤销、明确拒绝信任或冲突证书就停止。身份枚举为 0 不能单独判定失败。先实际运行 /usr/bin/curl -q --cert ${s.asset} --noproxy '*' --proto '=https' --connect-timeout 10 --max-time 20 -sS -H 'X-AM-Install: 1' -w ' HTTP%{http_code}' https://172.16.4.114/am/api/device-check 。禁止重定向、代理、Cookie、Bearer，不修改信任，不导出私钥。仅 HTTP 200 且 asset 和 certificate 与上述登记值完全一致才通过。失败立即停止，报告错误码。curl 58 请核对钥匙串私钥访问权限和系统 curl 支持，60 核对 HTTPS 证书，api_ip_denied 请恢复原网络。`;
}
async function copyText(note) {
    try {
        await navigator.clipboard.writeText(note);
        add('p','已复制，请粘贴给本机 Codex 或 Claude Code。');
    } catch {
        clearTimeout(timer);
        const field=add('textarea','');
        field.readOnly=true; field.value=note; field.rows=6; field.style.width='100%';
        field.setAttribute('aria-label','给 AI 的说明'); field.select();
        add('p','请复制选中的说明，交给本机 AI。完成后点「刷新」。');
    }
}
function copyInstructions(s) {
    const platform=edition(s);
    const sha=s.client_sha256?.[platform];
    if (!/^[a-f0-9]{64}$/.test(sha || '')) {
        add('p','暂时无法核验本机工具，请联系管理员检查发布包。');
        return;
    }
    if (platform==='mac_python' && !macProbe(s)) {
        add('p','无法核对本机 Mac 证书，请确认设备登记信息后刷新。');
        return;
    }
    const transport=platform==='mac_python'
        ? `用上述系统 curl 及 --cert ${s.asset} 选择同一证书。`
        : mac ? '用系统 /usr/bin/curl -q（需支持钥匙串身份）和 --cert 选择钥匙串中唯一有效的 MAC- 加十位大写十六进制字符的员工证书，不能导出私钥。'
        : '用 Windows PowerShell 5.1 的 HttpClientHandler，禁用代理、重定向和 Cookie，选择 Cert:\\CurrentUser\\My 中唯一有效、含私钥且 CN 为 WIN- 加十位大写十六进制字符的员工证书。';
    const runtime=platform==='mac_python'
        ? '这是 Mac Python 版。用本机现有的 Python 3.10+，将核验过的 ZIP 保存在 ~/Library/Application Support/ComfyAM/client/ 下的新目录中，禁止执行 ZIP 内的安装脚本。无需解压，用 python3 -I -S -B "ZIP绝对路径" 作为命令前缀。Skill 位于 ZIP 内 skills/comfy-am/SKILL.md。缺少 Python、系统 curl 不支持钥匙串证书或系统拒绝访问时立即停止。'
        : mac
        ? '在 ~/Library/Application Support/ComfyAM/client 下用 ditto -x -k 解压到新目录。通过 codesign --verify --deep --strict 和 spctl --assess --type execute 检查 Comfy AM.app。使用包内 Contents/MacOS/comfy-am，Skill 位于 Contents/Resources/skills/comfy-am/SKILL.md。'
        : '在 %LOCALAPPDATA%\\ComfyAM\\client 下解压到新目录。用已有 Python 3.10+ 在包根目录运行 python -E -s -B -m comfy_am.cli，Skill 位于 skills/comfy-am/SKILL.md。';
    const action=s.state==='pending'
        ? '先用 status --json 检查。只在尚无本机授权或旧授权已撤销时执行一次 activate --json。领取响应丢失先查 status，禁止反复申请。'
        : '当前已开通，只用现有授权，禁止重新领取。';
    const note=`请在这台${mac?' Mac':' Windows 电脑'}上接入公司 ComfyUI，仅检查连接，不上传、不提交。${platform==='mac_python'?macProbe(s):''}仅复用与本说明版本、摘要均相符的已核验客户端。首次缺少工具时，${transport}仅从 https://172.16.4.114/am/api/client/${platform} 用 mTLS GET 获取公司通用 ZIP，带 X-AM-Install: 1，直连、验证 HTTPS、不跟随重定向、不带网页或 API 凭据，不直接调用领取接口。仅接受 HTTP 200 且 ZIP 的 SHA-256 严格等于 ${sha}。${runtime}${platform==='mac_python'?`先执行 device-check --asset ${s.asset} --sha256 ${s.certificate} --json，成功后再继续。`:''}${action}最后运行 doctor --json，后续按包内 Skill 操作。任何校验失败、证书不唯一或系统拦截都停止，不绕过安全检查。不要读取或展示密钥、私钥、密码或验证码。`;
    const copy=()=>copyText(note);
    button('复制给 AI 的说明',copy);
    return copy;
}
function actions(s) {
    if (s.state==='pending') {
        add('p','将说明粘贴给本机的 Codex 或 Claude Code。AI 会获取并核验工具，无需手动下载。');
        copyInstructions(s);
        add('p','等待本机工具激活。请在申请后 2 小时内完成。');
        const deadline=add('div',`截止 ${date(s.pickup_until)}`);
        if (edition(s)!=='mac_python') {
            const more=add('details','');
            add('summary',mac?'不用 AI，手动开通':'已安装客户端，直接开通',more);
            add('p',mac?'点击「继续开通」后解压，双击打开 Comfy AM。':'点击「继续开通」后允许打开 Comfy AM。',more);
            button('继续开通',manualLaunch,more);
        }
        const poll=async()=>{
            if (!panel.open || !deadline.isConnected) return;
            const latest=await call();
            if (!panel.open || !deadline.isConnected) return;
            if (!available(latest) || latest.state!=='pending' || latest.issued!==s.issued) return show();
            schedule();
        };
        const schedule=()=>{timer=setTimeout(()=>poll().catch(e=>add('p',e.message)),Date.now()/1000-s.issued<60?3000:30000);};
        schedule();
    } else if (s.state==='active') {
        if (s.resource_error) add('p',`资源保护暂不允许访问，请联系管理员（${s.resource_error}）。`);
        else if (!s.submit) add('p','暂停新增提交，仍可查询已有任务。');
        else add('p','本机已开通，可以直接使用 Codex 或 Claude Code。');
        const copy=copyInstructions(s);
        const check=async(registered)=>{
            if (registered) location.href='comfy-am-check://status';
            else if (copy) await copy();
            else return;
            const hint=add('p',registered?'请允许打开本机工具，正在等待新的认证记录。':'请让本机 AI 执行刚复制的连接检查，页面会自动核对最近连接时间。');
            for(let i=0;i<(registered?10:40) && hint.isConnected && panel.open;i++) {
                await new Promise(resolve=>setTimeout(resolve,1500));
                const latest=await call();
                if (!hint.isConnected || !panel.open) return;
                if (!available(latest) || latest.state!=='active' || latest.submit!==s.submit) return show();
                if (latest.last>s.last) {
                    hint.textContent='已收到设备连接记录　'+date(latest.last); return;
                }
            }
            hint.textContent='尚未收到新记录，请在检查完成后点「刷新」查看最近连接。';
        };
        if (copy || edition(s)!=='mac_python') button('验证连接',()=>check(edition(s)==='mac' || !copy));
        if (!mac && copy) {
            const installed=add('details','');
            add('summary','已注册 Windows 客户端',installed);
            button('打开客户端检查',()=>check(true),installed);
        }
        if (edition(s)==='mac') button('重新下载免安装版',manualLaunch);
        button('复制 API 入口地址',()=>navigator.clipboard.writeText(location.origin));
    } else {
        if (missingClient(s)) {
            add('p',`${mac?'Mac':'Windows'} 客户端暂不可用，请等待管理员发布可用版本。暂时无需输入谷歌动态码。`);
            return;
        }
        add('p',s.state==='expired'?'初始化已过期，请重新验证。':'当前状态　未开通');
        if (mac) add('p','开通后，API Key 自动保存在这台 Mac 的钥匙串中。');
        if (ready(s)) button('申请 API',()=>form(s));
    }
}
panel.onclose=()=>clearTimeout(timer);
const entry=button('API 访问',()=>show(true),document.body);
call().then(caption).catch(()=>{});
entry.style.cssText+=';position:fixed;right:min(270px,calc(100vw - 108px));bottom:10px;margin:0;z-index:1000;font-size:13px;box-shadow:0 2px 8px #0005';

// All logged-in shared workspaces, including employees without API eligibility.
const maintenance=document.createElement('aside');
maintenance.setAttribute('role','alert');
maintenance.style.cssText='position:fixed;top:52px;left:50%;transform:translateX(-50%);z-index:2147483646;pointer-events:none;width:max-content;max-width:calc(100vw - 32px);box-sizing:border-box;padding:12px 20px;border:1px solid #f1bd65;border-radius:10px;background:#372811;color:#ffebc6;box-shadow:0 5px 24px #0006;font:14px/1.6 system-ui;text-align:center';
const heading=document.createElement('strong');
heading.textContent='系统正在更新，请暂时不要提交新订单';
heading.style.cssText='display:block;font-size:16px;color:#ffd383';
maintenance.append(heading,'已提交的任务会继续处理，可查询和下载结果。提示消失后即可提交。');
let checking=false;
async function checkMaintenance() {
    if (checking || document.hidden) return;
    checking=true;
    const controller=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),5000);
    try {
        const r=await fetch('/am/maintenance',{cache:'no-store',redirect:'error',signal:controller.signal});
        if (!r.ok) return;
        const {paused}=await r.json();
        if (paused===true && !maintenance.isConnected) document.body.append(maintenance);
        if (paused===false) maintenance.remove();
    } catch { /* Keep the last confirmed notice through a gateway restart. */ }
    finally {clearTimeout(timeout); checking=false;}
}
document.addEventListener('visibilitychange',checkMaintenance);
window.addEventListener('pageshow',checkMaintenance);
setInterval(checkMaintenance,10000);
checkMaintenance();
