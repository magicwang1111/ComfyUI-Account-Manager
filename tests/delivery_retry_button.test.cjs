// Drives the real web/js/apiRecovery.js against a minimal DOM: a job in
// /api/jobs with delivery_retry must show "视频已生成，重新下载", clicking it
// must POST the retry route once, and the button must disappear on success.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
    constructor(tag) {
        this.tagName = tag.toUpperCase();
        this.children = [];
        this.dataset = {};
        this.style = {};
        this.listeners = {};
        this.className = '';
        this.textContent = '';
        this.disabled = false;
        this.parent = null;
    }
    showModal() { this.open = true; }
    append(...items) { for (const item of items) { item.parent = this; this.children.push(item); } }
    remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    matches(selector) {
        if (selector.startsWith('[data-job-id]')) return 'jobId' in this.dataset;
        const [first, not] = selector.split(':not(');
        const has = cls => this.className.split(/\s+/).includes(cls);
        if (!has(first.replace('.', ''))) return false;
        return !(not && has(not.replace(/[.)]/g, '')));
    }
    all() { return this.children.flatMap(child => [child, ...child.all()]); }
    querySelector(selector) { return this.all().find(el => el.matches(selector)) || null; }
    querySelectorAll(selector) { return this.all().filter(el => el.matches(selector)); }
}

function harness(jobs, retryResponse) {
    const body = new Element('body');
    const card = new Element('div');
    card.dataset.jobId = jobs[0].id;
    body.append(card);
    const document = {
        body,
        head: new Element('head'),
        createElement: tag => new Element(tag),
        querySelectorAll: selector => body.querySelectorAll(selector),
    };
    const calls = [];
    const toasts = [];
    let extension, notify, historyReads = 0;
    const api = {
        fetchApi: async (route, options) => {
            calls.push([route, options && options.method]);
            if (route.startsWith('/api/jobs')) {
                return { ok: true, clone: () => ({ json: async () => ({ jobs }) }) };
            }
            return { ok: retryResponse.ok, status: retryResponse.status, json: async () => retryResponse.body };
        },
        getHistory: async () => { historyReads++; },
        getJobDetail: async () => jobs[0],
        apiURL: path => path,
    };
    const app = {
        registerExtension: value => { extension = value; },
        extensionManager: { toast: { add: item => toasts.push(item) } },
    };
    const source = fs.readFileSync(require.resolve('../web/js/apiRecovery.js'), 'utf8').replace(/^import .*;\r?\n/gm, '');
    let frame = null;
    const hooks = fs.readFileSync(require.resolve('../web/js/requestHooks.mjs'), 'utf8').replace('export function', 'function');
    vm.runInNewContext(hooks + '\n' + source, {
        app, api, document, console, URLSearchParams,
        requestAnimationFrame: fn => { frame = fn; return 1; },
        MutationObserver: class { constructor(fn) { notify = fn; } observe() {} },
    });
    extension.setup();
    return {
        body, card, calls, toasts,
        showCard() {
            notify([{type: 'childList', target: body, addedNodes: [card]}]);
            const run = frame; frame = null; run();
            return historyReads;
        },
        async listJobs() {
            await api.fetchApi('/api/jobs?limit=10');
            await new Promise(resolve => setImmediate(resolve));
            if (frame) { const run = frame; frame = null; run(); }
        },
    };
}

const button = card => card.querySelector('.am-delivery-retry-button');

test('a retryable job shows the button and a click retries the download once', async () => {
    const h = harness([{ id: 'p1', delivery_retry: { expires_at: 1, retries: 0 } }],
        { ok: true, status: 200, body: { prompt_id: 'p1', state: 'requeued', retries: 1 } });
    await h.listJobs();
    const b = button(h.card);
    assert.ok(b, 'button rendered');
    assert.equal(b.textContent, '视频已生成，重新下载');
    await b.listeners.click({ stopPropagation() {} });
    assert.deepEqual(h.calls.filter(([route]) => route.includes('delivery-retry')),
        [['/account_manager/delivery-retry/p1', 'POST']]);
    assert.equal(button(h.card), null, 'button removed after a successful retry');
    assert.equal(h.toasts.at(-1).severity, 'success');
});

test('a refused retry keeps the button and shows the reason', async () => {
    const h = harness([{ id: 'p2', delivery_retry: { expires_at: 1, retries: 0 } }],
        { ok: false, status: 409, body: { error: '视频链接或检查点已超过保留期' } });
    await h.listJobs();
    await button(h.card).listeners.click({ stopPropagation() {} });
    assert.ok(button(h.card), 'button stays so the user sees the state');
    assert.equal(button(h.card).disabled, false);
    assert.match(h.toasts.at(-1).detail, /保留期/);
});

test('a job without delivery_retry shows no button', async () => {
    const h = harness([{ id: 'p3' }], { ok: true, status: 200, body: {} });
    await h.listJobs();
    assert.equal(button(h.card), null);
});

test('recovered videos have a local preview and matching download link', async () => {
    const h = harness([{ id: 'p4', api_result_recovered: true, outputs: {
        api_recovery_a: { video: [{ filename: '000.mp4', subfolder: 'owner/recovered/a' }] },
    } }]);
    await h.listJobs();
    const open = h.card.querySelector('.am-recovered-video-button');
    assert.match(open.textContent, /已恢复/);
    await open.listeners.click({ stopPropagation() {} });
    const dialog = h.body.querySelector('.am-recovery-dialog');
    assert.ok(dialog.open);
    const video = dialog.children.find(el => el.tagName === 'VIDEO');
    const link = dialog.children.find(el => el.tagName === 'A');
    assert.equal(link.download, '000.mp4');
    assert.equal(link.href, video.src);
    assert.match(link.href, /^\/view\?filename=000.mp4&subfolder=owner%2Frecovered%2Fa/);
    assert.equal(h.calls.filter(([, method]) => method === 'POST').length, 0);
});

test('late cards fetch missing history once and reuse observed job requests', async () => {
    const late = harness([{ id: 'late' }]);
    assert.equal(late.showCard(), 1);
    assert.equal(late.showCard(), 1);
    const observed = harness([{ id: 'observed' }]);
    await observed.listJobs();
    assert.equal(observed.showCard(), 0);
});
