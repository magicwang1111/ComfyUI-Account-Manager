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
const canvasRevision = '20261231.1';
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

// Advisory only. Links through processing nodes have no reliable duration until execution.
export function inputWarning(node) {
    const wan = node.type === 'Wan 3.0 API Reference To Video';
    const happy = node.type === 'HappyWan Preview Reference To Video';
    const kling = node.type === KLING + 'Kling 4.5 Reference2Video';
    const seed = node.type === 'ComfyUI-Seedance 2.5 Omni-to-Video';
    if (!wan && !happy && !seed && !kling) return '';
    const linked = (node.inputs || []).filter(input => input.link != null);
    const value = key => linked.some(i => i.name === key) ? undefined : node.widgets?.find(w => w.name === key)?.value;
    const prompt = value('prompt');
    const duration = Number(value('duration'));
    if ((wan || happy) && typeof prompt === 'string' && Array.from(prompt).length > 20000) return '请将提示词缩短至 20000 字以内。';
    if ((seed || happy) && value(seed ? 'omni_reference_task_type' : 'reference_task_type') === 'edit' &&
        ((Number.isFinite(duration) && duration !== -1) || (value('ratio') && value('ratio') !== 'adaptive'))) {
        return '编辑视频请设置 duration 为 -1，ratio 为 adaptive。';
    }
    if ((seed || happy) && value(seed ? 'omni_reference_task_type' : 'reference_task_type') === 'extend' &&
        value('ratio') && value('ratio') !== 'adaptive') return '延长视频请设置 ratio 为 adaptive。';
    if (kling && typeof prompt === 'string') {
        const refs = new Set(linked.filter(i => /^image_[1-9]$/.test(i.name)).map(i => i.name));
        const ids = new Set([...prompt.matchAll(/@(image_[0-9]+)(?![a-zA-Z0-9_])/g)].map(m => m[1]));
        if (ids.size !== refs.size || [...ids].some(k => !refs.has(k))) return '请用 @image_1 至 @image_9 逐一引用已连接的参考图。';
    }
    if (!wan && !happy) return '';
    let total = 0;
    const limit = wan ? 15 : 45;
    for (const input of linked.filter(i => /^(reference_)?video_\d+$/.test(i.name))) {
        const source = node.getInputNode?.(node.inputs.indexOf(input));
        if (source?.type !== 'LoadVideo') return '';
        const preview = source.widgets?.find(w => w.name === 'video-preview');
        const video = preview?.element?.querySelector?.('video') || preview?.element || preview?.videoEl;
        const seconds = video?.duration;
        if (!Number.isFinite(seconds) || seconds <= 0) return '';
        if (seconds < 2 || seconds > limit) return `每段参考视频须为 2 至 ${limit} 秒。`;
        total += seconds;
    }
    if (total > limit) return `参考视频共 ${total.toFixed(3)} 秒，最多 ${limit} 秒。`;
    if (wan && total && duration > 0 && total + duration > 30) return `参考 ${total.toFixed(3)} 秒 + 生成 ${duration} 秒超过 30 秒。建议将 duration 改至 ${Math.floor(30-total)} 秒以内。`;
    return '';
}

app.registerExtension({
    name: 'AM114.Diagnostics',
    setup() {
        const previous = new WeakMap();
        function inspect() {
            if (document.hidden) return;
            for (const node of app.graph?._nodes || []) {
                try {
                    const warning = inputWarning(node);
                    if (warning && warning !== previous.get(node)) app.extensionManager?.toast?.add({
                        severity:'warn', summary:`节点 ${node.id} · 输入检查`, detail:warning, life:10000,
                    });
                    previous.set(node, warning);
                } catch { /* Older widgets can omit preview metadata. Execution still validates inputs. */ }
            }
        }
        let timer;
        const schedule = () => { clearTimeout(timer); timer = setTimeout(inspect, 450); };
        for (const event of ['change','input','pointerup','loadedmetadata']) document.addEventListener(event, schedule, true);
        api.addEventListener('execution_error', ({detail: data}) => {
            if (!/^\[AM114:[a-z]{1,16}\]/.test(data?.exception_message || '') || !/^[0-9a-f-]{36}$/.test(data.prompt_id)) return;
            document.getElementById('am114-task-help')?.remove();
            const box = document.createElement('section');
            box.id = 'am114-task-help'; box.setAttribute('role','status');
            box.style.cssText = 'position:fixed;right:20px;bottom:24px;z-index:2147483645;color:#f2f5fa;background:#202933;border:1px solid #51647a;border-radius:12px;padding:16px;max-width:min(400px,85vw);font:14px/1.6 system-ui;box-shadow:0 6px 28px #0006';
            const title = document.createElement('strong');
            title.textContent = `节点 ${data.node_id || '未确认'} · ${data.node_type || '任务执行失败'}`;
            const text = document.createElement('p');
            text.textContent = data.exception_message.replace(/^\[AM114:[a-z]+\]\s*/, '');
            box.append(title, text);
            if (data.am114_failure?.prior_calls) box.append('工作流已有调用记录，请核对后再运行。', document.createElement('br'));
            function action(label, click) {
                const button = document.createElement('button');
                button.textContent = label; button.type = 'button'; button.onclick = click;
                button.style.cssText = 'font:inherit;color:white;cursor:pointer;background:#365477;padding:5px 10px;border-radius:6px;border:0;margin:6px 8px 0 0';
                box.append(button);
            }
            const node = app.graph?.getNodeById?.(Number(data.node_id));
            if (node && node.type === data.node_type) action('定位错误节点', () => {
                app.canvas?.selectNode?.(node); app.canvas?.centerOnNode?.(node);
            });
            action('复制任务 ID', async e => {
                const button = e.currentTarget;
                try { await navigator.clipboard.writeText(data.prompt_id); button.textContent = '已复制'; }
                catch { button.textContent = data.prompt_id; button.style.userSelect = 'text'; }
            });
            action('关闭', () => box.remove());
            document.body.append(box);
        });
    },
});
