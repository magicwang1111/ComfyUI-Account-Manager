import { app } from '/scripts/app.js';

const KLING = 'Comfyui-Kling-Wrapper ';
const OLD_CLIENTS = new Set([
    'ComfyUI-Nanobanana Client', 'Comfyui-Kling-Wrapper Client', 'GouMei-Comfyui-Kling Client',
]);
const ALIASES = new Map([
    ['GouMei-Comfyui-Kling Image2Video', KLING + 'Image2Video'],
    ['GouMei-Comfyui-Kling Preview Video', KLING + 'Preview Video'],
    ['KLingAI Preview Video', KLING + 'Preview Video'],
]);

// Mutate only the graph being imported. Never inspect the old client widget values.
export function retireClients(graph) {
    if (!Array.isArray(graph?.nodes)) return 0;
    let removed = 0;
    for (const sub of graph.definitions?.subgraphs ?? []) removed += retireClients(sub);
    const ids = new Set();
    const slots = new Map();
    for (const node of graph.nodes) {
        if (OLD_CLIENTS.has(node.type) || node.type === 'Client') {
            ids.add(node.id);
            node.widgets_values = [];
            node.properties = {};
        }
    }
    const knownKling = graph.nodes.some(n => n.type === 'Client' &&
        n.outputs?.some(output => output.type === 'KLING_AI_API_CLIENT'));
    for (const node of graph.nodes) {
        if (ids.has(node.id)) continue;
        const alias = ALIASES.get(node.type) ?? (knownKling && ['Image2Video','Text2Video'].includes(node.type)
            ? KLING + node.type : null);
        if (alias) {
            node.type = alias;
            node.properties = { 'Node name for S&R': alias };
            // Old previews contain transient URLs or playback state, not model inputs.
            if (alias === KLING + 'Preview Video') node.widgets_values = [];
        }
        if (!ids.size || !Array.isArray(node.inputs)) continue;
        const map = new Map();
        let next = 0;
        node.inputs = node.inputs.filter((input, index) => {
            if (input.name === 'client') return false;
            map.set(index, next++);
            return true;
        });
        slots.set(node.id, map);
    }
    if (ids.size) {
        graph.nodes = graph.nodes.filter(node => !ids.has(node.id));
        const dropped = new Set();
        graph.links = (graph.links ?? []).filter(link => {
            const array = Array.isArray(link);
            const [id, source, target, slot] = array ? [link[0], link[1], link[3], link[4]]
                : [link.id, link.origin_id, link.target_id, link.target_slot];
            const map = slots.get(target);
            if (ids.has(source) || ids.has(target) || (map && !map.has(slot))) {
                dropped.add(id);
                return false;
            }
            if (map) link[array ? 4 : 'target_slot'] = map.get(slot);
            return true;
        });
        for (const node of graph.nodes) {
            for (const input of node.inputs ?? []) if (dropped.has(input.link)) input.link = null;
            for (const output of node.outputs ?? []) {
                if (Array.isArray(output.links)) output.links = output.links.filter(id => !dropped.has(id));
            }
        }
    }
    return removed + ids.size;
}

function migrate(graph) {
    if (retireClients(graph)) {
        const message = '已从本次导入中移除旧 Client 节点及其连线，未导入旧凭据。请检查模型和输入后另存为新文件。';
        const toast = app.extensionManager?.toast;
        if (toast?.add) toast.add({ severity: 'warn', summary: '旧工作流已调整', detail: message, life: 14000 });
        else window.alert(message);
    }
}

app.registerExtension({
    name: 'AM114.WorkflowMigration',
    init() {
        const original = app.loadGraphData;
        app.loadGraphData = function (graph, ...args) {
            migrate(graph);
            return original.call(this, graph, ...args);
        };
    },
    beforeConfigureGraph: migrate,
});

import { api } from '/scripts/api.js';

// Bump with a canvas release. This authenticated extension is served with no-store.
const canvasRevision = '20261230.2';
app.registerExtension({
    name: 'AM114.RefreshNotice',
    setup() {
        let checking = false;
        let dismissedUntil = 0;
        let notice;
        let reconnect = false;
        function show(expired) {
            if (notice || Date.now() < dismissedUntil) return;
            notice = document.createElement('section');
            notice.id = 'am114-refresh';
            notice.setAttribute('role', 'alert');
            notice.style.cssText = 'position:fixed;top:64px;left:50%;transform:translateX(-50%);z-index:2147483646;width:min(440px,90vw);box-sizing:border-box;padding:18px;border:1px solid #62748a;border-radius:12px;background:#1d2633;color:#f7fafc;box-shadow:0 8px 30px #0006;font:14px/1.6 system-ui';
            const title = document.createElement('strong');
            title.textContent = expired ? '登录已失效，请刷新页面重新登录' : '画布服务已更新或重新连接，请刷新页面';
            const detail = document.createElement('p');
            detail.textContent = '请先保存或导出未保存的工作流。刷新后请查看任务队列，避免重复提交。';
            const later = document.createElement('button');
            later.textContent = '稍后提醒';
            later.onclick = () => {
                dismissedUntil = Date.now() + 300000;
                notice.remove();
                notice = null;
            };
            const refresh = document.createElement('button');
            refresh.textContent = '立即刷新';
            refresh.onclick = () => window.location.reload();
            for (const button of [refresh, later]) {
                button.type = 'button';
                button.style.cssText = 'cursor:pointer;border:0;border-radius:6px;padding:7px 14px;margin-right:10px;color:white;background:#415066';
            }
            refresh.style.background = '#2563cc';
            notice.append(title, detail, refresh, later);
            document.body.append(notice);
        }
        async function check() {
            if (checking || notice || document.hidden || Date.now() < dismissedUntil) return;
            checking = true;
            try {
                const response = await fetch(import.meta.url, {cache:'no-store', redirect:'manual', signal:AbortSignal.timeout(8000)});
                if (response.type === 'opaqueredirect' || response.status === 401) show(true);
                else if (response.ok) {
                    const revision = (await response.text()).match(/^const canvasRevision = '([^']+)';/m)?.[1];
                    if (reconnect || (revision && revision !== canvasRevision)) show(false);
                }
            } catch {
                // Keep the native connection indicator during an outage.
            } finally {
                checking = false;
            }
        }
        api.addEventListener('reconnected', () => { reconnect = true; check(); });
        api.addEventListener('reconnecting', check);
        document.addEventListener('visibilitychange', check);
        window.setInterval(check, 60000);
    },
});
