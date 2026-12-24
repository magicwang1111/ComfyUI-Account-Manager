import { app } from "/scripts/app.js";
import { api } from "/scripts/api.js";

// No WebSocket constructor/API replacement; one low-frequency timer per document.
const uuid = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, "0")).join("");
const pageId = uuid();
window.__amDiagnosticPageId = pageId;
const pageLoadedAt = Date.now() / 1000;
function stored(storage, key) {
    try {
        const old = storage.getItem(key);
        if (old && /^[a-f0-9]{32}$/.test(old)) return old;
        const id = uuid(); storage.setItem(key, id); return id;
    } catch { return uuid(); }
}
let browserId, tabId;
try { browserId = stored(localStorage, "AM.DiagnosticBrowser"); } catch { browserId = uuid(); }
try {
    const shared = document.cookie.split('; ').find(item => item.startsWith('am_diag_browser='))?.split('=')[1];
    if (shared && /^[a-f0-9]{32}$/.test(shared)) browserId = shared;
    else document.cookie = `am_diag_browser=${browserId}; Path=/; SameSite=Lax; Max-Age=2592000${location.protocol === 'https:' ? '; Secure' : ''}`;
} catch { /* origin-local anonymous ID remains available */ }
try { tabId = stored(sessionStorage, "AM.DiagnosticTab"); } catch { tabId = uuid(); }
let timer, channel, stopped = false, interval = 60000, opens = 0, lastDisconnect = null;
const workflowIds = new WeakMap();
const sockets = new WeakSet();
let detachSocket = () => {};
let performanceObserver;
let heartbeatRoute = '/am/access/heartbeat';
const mediaEntries = {media_resource_entries: 0, media_external_entries: 0, media_zero_transfer_entries: 0};

function observeSocket() {
    const ws = api.socket;
    if (!ws || sockets.has(ws)) return;
    sockets.add(ws);
    detachSocket();
    const opened = () => { opens += 1; };
    const closed = () => {
        lastDisconnect = Date.now() / 1000;
        if (!stopped) { clearTimeout(timer); timer = setTimeout(heartbeat, 1000); }
    };
    if (ws.readyState === WebSocket.OPEN) opened();
    else ws.addEventListener("open", opened, { once: true });
    ws.addEventListener("close", closed, { once: true });
    detachSocket = () => { ws.removeEventListener("open", opened); ws.removeEventListener("close", closed); };
}

function collect(left = false) {
    observeSocket();
    const workflow = app.extensionManager?.workflow;
    const active = workflow?.activeWorkflow;
    if (active && !workflowIds.has(active)) workflowIds.set(active, uuid());
    const media = new Set(document.querySelectorAll("video,audio"));
    // Include preview objects held by the active graph even if detached from the DOM.
    for (const node of app.graph?._nodes || []) {
        for (const item of node.imgs || []) if (item instanceof HTMLMediaElement) media.add(item);
    }
    return {
        page_id: pageId, tab_id: tabId, browser_id: browserId,
        client_id: api.clientId || null, hidden: document.hidden, left,
        workflow_count: workflow?.openWorkflows?.length ?? null,
        active_workflow_id: active ? workflowIds.get(active) : null,
        video_count: [...media].filter(el => el.tagName === "VIDEO").length,
        audio_count: [...media].filter(el => el.tagName === "AUDIO").length,
        media_loading: [...media].filter(el => el.networkState === HTMLMediaElement.NETWORK_LOADING).length,
        ws_state: api.socket?.readyState ?? null, ws_open_count: opens,
        ws_reconnect_count: Math.max(0, opens - 1),
        page_loaded_at: pageLoadedAt, last_disconnected_at: lastDisconnect, ...mediaEntries,
    };
}

let cpuNotice, expiry;
function showCpuLimit(seconds) {
    clearTimeout(expiry);
    cpuNotice?.remove();
    if (!(seconds > 0)) return;
    cpuNotice = document.createElement('aside');
    cpuNotice.setAttribute('role', 'status');
    cpuNotice.style.cssText = 'position:fixed;right:18px;bottom:24px;z-index:100000;max-width:min(380px,80vw);padding:14px 18px;background:#352710;color:#ffe2ac;border:1px solid #ad8039;border-radius:10px;font:14px/1.6 system-ui;box-shadow:0 4px 18px #0005';
    cpuNotice.textContent = '您的任务估算占用超过服务器 CPU 的 40%，并发暂时降为 1。已开始的任务会继续运行。请先在本机压缩视频再提交。若用量回落，约 ' + Math.ceil(seconds / 60) + ' 分钟内自动恢复。';
    document.body.append(cpuNotice);
    expiry = setTimeout(() => cpuNotice.remove(), seconds * 1000);
}

async function heartbeat() {
    clearTimeout(timer);
    if (stopped) return;
    try {
        const response = await api.fetchApi(heartbeatRoute, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(collect()), signal: AbortSignal.timeout(5000),
        });
        if (response.status === 404 && heartbeatRoute !== '/am/monitor/page') {
            heartbeatRoute = '/am/monitor/page'; timer = setTimeout(heartbeat, 1000); return;
        }
        if (response.status === 409) {
            const data = await response.json();
            if (['PORT_LEASE_RELEASED', 'ACTIVE_PORT_LIMIT_REACHED'].includes(data.error)) {
                stop(); window.dispatchEvent(new CustomEvent('am-port-released', {detail:data})); return;
            }
        }
        if ([401, 403, 404, 405].includes(response.status)) { stop(); return; }
        if (response.ok) {
            const config = await response.json();
            showCpuLimit(config.cpu_limit_seconds);
            if (!config.enabled) { stop(); return; }
            interval = Math.max(10, Number(config.interval) || 60) * 1000;
        }
    } catch { /* Monitoring is optional; never interfere with the editor. */ }
    if (!stopped) timer = setTimeout(heartbeat, interval);
}

function stop() {
    stopped = true; clearTimeout(timer); detachSocket();
    channel?.close(); channel = null;
    performanceObserver?.disconnect();
    api.removeEventListener("status", observeSocket);
}

app.registerExtension({
    name: "AccountManager.ResourceDiagnostics",
    setup() {
        if (window.__amResourceDiagnostics) return;
        window.__amResourceDiagnostics = true;
        const startChannel = () => {
            try {
                performanceObserver = new PerformanceObserver(list => {
                    for (const entry of list.getEntries()) {
                        if (!['video', 'audio'].includes(entry.initiatorType)) continue;
                        mediaEntries.media_resource_entries++;
                        if (new URL(entry.name).origin !== location.origin) mediaEntries.media_external_entries++;
                        if (entry.transferSize === 0) mediaEntries.media_zero_transfer_entries++;
                    }
                });
                performanceObserver.observe({type: 'resource'});
            } catch { /* resource timing unsupported */ }
            try {
                channel = new BroadcastChannel("AM.DiagnosticTabs");
                channel.onmessage = ({ data }) => {
                    if (data?.tab !== tabId || data.page === pageId) return;
                    if (data.type === "hello") channel.postMessage({ type: "collision", tab: tabId, page: pageId, target: data.page });
                    if (data.type === "collision" && data.target === pageId) {
                        tabId = uuid();
                        try { sessionStorage.setItem("AM.DiagnosticTab", tabId); } catch { /* storage unavailable */ }
                    }
                };
                channel.postMessage({ type: "hello", tab: tabId, page: pageId });
            } catch { /* pageId still uniquely identifies duplicated tabs */ }
        };
        startChannel();
        api.addEventListener("status", observeSocket);
        window.addEventListener("pagehide", () => {
            try { navigator.sendBeacon("/am/access/heartbeat", new Blob([JSON.stringify(collect(true))], { type: "application/json" })); } catch { /* best effort */ }
            stop();
        });
        window.addEventListener("pageshow", event => {
            if (!event.persisted) return;
            stopped = false; startChannel(); api.addEventListener("status", observeSocket); heartbeat();
        });
        heartbeat();
    },
});
