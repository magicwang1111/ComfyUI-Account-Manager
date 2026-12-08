const status = document.querySelector('#status'), errors = document.querySelector('#error');
async function load() {
    const r = await fetch('/am/access'); const data = await r.json();
    if (!r.ok) { status.textContent = '端口状态暂时不可用，请稍后刷新。现有任务继续运行。'; return; }
    status.textContent = `允许同时使用：${data.max_active_ports || '不限制'} 个端口；本次访问：${data.requested_port}；当前模式：${data.mode === 'observe' ? '观察' : '正式限制'}`;
    document.querySelector('#ports').replaceChildren();
    for (const port of data.active_ports) {
        const a = document.createElement('a'); const url = new URL(location.href); url.port = port; url.pathname = '/'; url.search = ''; url.hash = '';
        a.href = url.href; a.textContent = `返回 ${port}`; document.querySelector('#ports').append(a);
        if (port === data.requested_port) continue;
        const label = document.createElement('label'), input = document.createElement('input'); input.type = 'checkbox'; input.value = port;
        input.checked = data.max_active_ports === 1; label.append(input, `释放 ${port}`); document.querySelector('#release').append(label);
    }
}
document.querySelector('#switch').onclick = async () => {
    if (!confirm('已保存原页面工作流并确认上传结束？切换不会取消后台任务。')) return;
    try {
        const r = await fetch('/am/access', {method:'POST', headers:{'Content-Type':'application/json','X-AM-Action':'1'},
            body:JSON.stringify({action:'switch', release_ports:[...document.querySelectorAll('#release input:checked')].map(x=>Number(x.value))})});
        const data = await r.json();
        if (r.ok) location.assign('/'); else errors.textContent = data.error || '无法切换，请保留额度内的端口后重试。';
    } catch { errors.textContent = '网络暂时不可用，请手动重试。'; }
};
load().catch(()=>{ status.textContent = '无法读取端口状态，请稍后刷新。'; });
