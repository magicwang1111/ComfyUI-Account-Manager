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
