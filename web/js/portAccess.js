import { registerRequestHook } from './requestHooks.mjs';
import { app } from '/scripts/app.js';
import { api } from '/scripts/api.js';

let blocked = false;
window.addEventListener('am-port-released', () => {
    if (blocked) return;
    blocked = true;
    // Confirmed refusal only: keep the editor intact, stop the reconnect entry.
    if (typeof api.createSocket === 'function') api.createSocket = () => {};
    api.socket?.close(1000, 'port released');
    const banner = document.createElement('div');
    banner.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:100000;padding:18px;background:#462d12;color:white;font:16px system-ui';
    banner.textContent = '此端口已释放或达到访问上限。后台任务继续执行，请先保存当前工作流。';
    const button = document.createElement('button'); button.textContent = '查看端口并主动切换';
    button.onclick = () => window.open('/am/access/limited', '_blank', 'noopener');
    banner.append(button); document.body.append(banner);
    const save = document.createElement('button'); save.textContent = '下载当前工作流 JSON';
    save.onclick = () => {
        const blob = new Blob([JSON.stringify(app.rootGraph.serialize(), null, 2)], {type:'application/json'});
        const url = URL.createObjectURL(blob), link = document.createElement('a');
        link.href = url; link.download = '工作流备份.json'; link.click(); setTimeout(()=>URL.revokeObjectURL(url),1000);
    };
    banner.append(save);
});

app.registerExtension({name:'AccountManager.PortAccess', setup() {
    registerRequestHook(api, 'ports', 0, () => true, async (original, route, ...args) => {
        if (blocked && !/^\/(?:api\/)?(?:am\/access|view|history|jobs|queue)(?:\/|\?|$)/.test(route))
            return new Response(JSON.stringify({error:'PORT_LEASE_RELEASED'}),{status:409,headers:{'Content-Type':'application/json'}});
        const response = await original(route, ...args);
        if (response.status === 409) {
            try {
                const value = await response.clone().json();
                if (['PORT_LEASE_RELEASED','ACTIVE_PORT_LIMIT_REACHED'].includes(value.error))
                    window.dispatchEvent(new CustomEvent('am-port-released',{detail:value}));
            } catch { /* Non-policy conflicts retain their original behavior. */ }
        }
        return response;
    });
}});
