import { registerRequestHook } from './requestHooks.mjs';
import { app } from "/scripts/app.js";
import { api } from "/scripts/api.js";

async function showRecoveredVideos(promptId) {
    const job = await api.getJobDetail(promptId);
    const videos = Object.entries(job?.outputs || {})
        .filter(([key]) => key.startsWith("api_recovery_"))
        .flatMap(([, output]) => output.video || []);
    if (!videos.length) throw new Error("Recovered videos are unavailable");

    const dialog = document.createElement("dialog");
    dialog.className = "am-recovery-dialog";
    const title = document.createElement("h2");
    title.textContent = "API 结果已恢复";
    const description = document.createElement("p");
    description.textContent = "原工作流已中断，后续节点未执行。以下是从原 API 任务取回的视频。";
    const close = document.createElement("button");
    close.textContent = "关闭";
    close.addEventListener("click", () => dialog.close());
    dialog.append(title, description, close);
    for (const reference of videos) {
        const video = document.createElement("video");
        video.controls = true;
        video.preload = "metadata";
        video.src = api.apiURL("/view?" + new URLSearchParams({
            filename: reference.filename, subfolder: reference.subfolder || "", type: reference.type || "output",
        }));
        const download = document.createElement("a");
        download.href = video.src;
        download.download = reference.filename;
        download.textContent = `下载已恢复视频 · ${reference.filename}`;
        dialog.append(video, download);
    }
    dialog.addEventListener("close", () => {
        for (const video of dialog.querySelectorAll("video")) {
            video.pause();
            video.removeAttribute("src");
            video.load();
        }
        dialog.remove();
    }, { once: true });
    document.body.append(dialog);
    dialog.showModal();
}

app.registerExtension({
    name: "ComfyUI.AccountManager.APIRecovery",
    setup() {
        const style = document.createElement("style");
        style.textContent = `
            .am-recovered-video-button { position:absolute; right:4px; bottom:2px; z-index:1; padding:3px 7px; border:1px solid #6199ca; border-radius:5px; background:#223e57; color:#fff; font-size:11px; cursor:pointer; }
            .am-recovery-dialog { margin:auto; padding:20px; width:min(900px,90vw); max-height:90vh; overflow:auto; border:1px solid #666; border-radius:10px; background:var(--comfy-menu-bg,#202020); color:var(--input-text,#eee); }
            .am-recovery-dialog::backdrop { background:#0009; }
            .am-recovery-dialog h2 { font-size:20px; margin:0 0 8px; }
            .am-recovery-dialog p { margin:0 55px 14px 0; }
            .am-recovery-dialog > button { position:absolute; top:20px; right:20px; cursor:pointer; }
            .am-recovery-dialog a { display:inline-block; margin:8px 0; color:inherit; text-decoration:underline; }
            .am-recovered-video-button.am-delivery-retry-button { bottom:30px; }
            .am-recovery-dialog video { display:block; width:100%; max-height:65vh; margin-top:12px; }
        `;
        document.head.append(style);
        const recovered = new Set();
        const diskWaiting = new Map();
        // Paid results whose download failed; retrying re-runs only the download.
        const deliveryRetry = new Map();
        let frame, historyRequested = false;
        const updateCards = () => {
            frame = undefined;
            for (const card of document.querySelectorAll("[data-job-id]")) {
                // The first history response may predate extension setup and card mounting.
                if (!historyRequested) {
                    historyRequested = true;
                    api.getHistory().catch(() => {});
                }
                const promptId = card.dataset.jobId;
                if (card.dataset.amBoundJob && card.dataset.amBoundJob !== promptId) {
                    card.querySelectorAll('.am-recovered-video-button,.am-disk-wait').forEach(el => el.remove());
                }
                card.dataset.amBoundJob = promptId;
                let diskLabel = card.querySelector('.am-disk-wait');
                const reason = diskWaiting.get(promptId);
                if (reason && !diskLabel) {
                    diskLabel = document.createElement('span');
                    diskLabel.className = 'am-disk-wait';
                    diskLabel.style.cssText = 'display:block;color:#e9ae51;font-size:12px;padding:4px';
                    diskLabel.textContent = reason;
                    card.append(diskLabel);
                } else if (reason && diskLabel.textContent !== reason) {
                    diskLabel.textContent = reason;
                } else if (!reason) {
                    diskLabel?.remove();
                }
                let retryButton = card.querySelector(".am-delivery-retry-button");
                if (deliveryRetry.has(promptId) && !retryButton) {
                    card.style.position = "relative";
                    retryButton = document.createElement("button");
                    retryButton.className = "am-recovered-video-button am-delivery-retry-button";
                    retryButton.textContent = "视频已生成，重新下载";
                    retryButton.title = "只重新下载已生成的视频，不会再次生成或扣费";
                    retryButton.addEventListener("click", async event => {
                        event.stopPropagation();
                        retryButton.disabled = true;
                        try {
                            const response = await api.fetchApi(
                                "/account_manager/delivery-retry/" + encodeURIComponent(promptId), { method: "POST" });
                            const body = await response.json().catch(() => ({}));
                            if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
                            deliveryRetry.delete(promptId);
                            retryButton.remove();
                            app.extensionManager.toast.add({ severity: "success", summary: "已重新排队下载，不会再次生成", life: 5000 });
                            api.getHistory().catch(() => {});
                        } catch (error) {
                            retryButton.disabled = false;
                            app.extensionManager.toast.add({ severity: "warn", summary: "无法重新下载", detail: String(error.message || error), life: 8000 });
                        }
                    });
                    card.append(retryButton);
                } else if (!deliveryRetry.has(promptId)) {
                    retryButton?.remove();
                }
                const existing = card.querySelector(".am-recovered-video-button:not(.am-delivery-retry-button)");
                if (!recovered.has(promptId)) {
                    existing?.remove();
                    continue;
                }
                if (existing) continue;
                card.style.position = "relative";
                const button = document.createElement("button");
                button.className = "am-recovered-video-button";
                button.textContent = "视频已恢复 · 预览 / 下载";
                button.addEventListener("click", async event => {
                    event.stopPropagation();
                    button.disabled = true;
                    try {
                        await showRecoveredVideos(promptId);
                    } catch (error) {
                        console.error("[Account Manager] Recovered video could not be opened", error);
                        app.extensionManager.toast.add({ severity: "warn", summary: "无法读取已恢复视频，请稍后重试", life: 5000 });
                    } finally {
                        button.disabled = false;
                    }
                });
                card.append(button);
            }
        };
        const scheduleUpdate = () => { frame ??= requestAnimationFrame(updateCards); };
        const installed = registerRequestHook(api, 'recovery', 20, route => /^\/(?:api\/)?jobs(?:\?|$)/.test(route),
            async (fetchApi, route, ...args) => {
            historyRequested = true;
            const response = await fetchApi(route, ...args);
            if (response.ok) {
                response.clone().json().then(({ jobs }) => {
                    for (const job of jobs) {
                        if (job.disk_wait) diskWaiting.set(job.id, job.disk_wait);
                        else diskWaiting.delete(job.id);
                        if (job.delivery_retry) deliveryRetry.set(job.id, job.delivery_retry);
                        else deliveryRetry.delete(job.id);
                        const available = job.api_result_recovered || (
                            job.preview_output?.nodeId?.startsWith("api_recovery_") && job.preview_output.mediaType === "video"
                        );
                        if (available) recovered.add(job.id);
                        else recovered.delete(job.id);
                    }
                    scheduleUpdate();
                }).catch(() => {});
            }
            return response;
        });
        if (!installed) return;
        // Ignore unrelated canvas/log edits. Virtual lists may reuse an existing card.
        const selector = '[data-job-id]';
        new MutationObserver(records => {
            for (const record of records) {
                if (record.type === 'attributes' || record.target.closest?.(selector) ||
                    [...record.addedNodes].some(node => node.matches?.(selector) || node.querySelector?.(selector))) {
                    scheduleUpdate();
                    return;
                }
            }
        }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-job-id'] });
        if (document.querySelector?.(selector)) scheduleUpdate();
    },
});
