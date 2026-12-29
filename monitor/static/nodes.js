"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const modes = {cpu: "本地 CPU", provider: "已接入独立服务", gateway: "待接入 API 网关", unknown: "待确认"};
  const listing = document.querySelector(".listing");
  let nodes = [];
  function text(tag, value) {
    const element = document.createElement(tag);
    element.textContent = value;
    return element;
  }
  function render() {
    const query = $("search").value.toLowerCase().trim();
    const plugin = $("plugin").value, mode = $("mode").value;
    const rows = document.createDocumentFragment();
    for (const node of nodes) {
      if ((plugin && node.source !== plugin) || (mode && node.mode !== mode)) continue;
      if (![node.display, node.name, node.category].some(s => s.toLowerCase().includes(query))) continue;
      const tr = document.createElement("tr"), first = document.createElement("td");
      first.append(text("b", node.display));
      if (node.name !== node.display) first.append(text("code", node.name));
      const badge = text("span", modes[node.mode]);
      badge.className = `tag ${node.mode}`;
      const state = document.createElement("td");
      state.append(badge);
      tr.append(first, text("td", node.source), text("td", node.category || "—"), state, text("td", node.output ? "是" : "否"));
      rows.append(tr);
    }
    $("matches").textContent = `共 ${rows.childElementCount} 项`;
    $("empty").hidden = !!rows.childElementCount;
    $("rows").replaceChildren(rows);
    document.querySelector(".scroll").scrollTop = 0;
  }
  async function load() {
    $("retry").hidden = true;
    $("notice").textContent = "正在读取节点清单…";
    $("notice").parentElement.classList.remove("failed");
    try {
      const response = await fetch("/api/nodes", {cache:"no-store", signal:AbortSignal.timeout(15000)});
      if (response.status === 401 || response.status === 403) {
        $("notice").textContent = "管理员会话已失效或无权查看，请重新登录。";
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      nodes = data.nodes;
      const plugins = [...new Set(nodes.map(n => n.source))].sort((a,b) => a.localeCompare(b,"zh-CN"));
      $("plugin").replaceChildren(new Option("全部插件及内置来源", ""), ...plugins.map(name => new Option(name, name)));
      $("plugins").textContent = plugins.length;
      $("total").textContent = nodes.length;
      for (const mode of ["cpu", "provider", "gateway"]) $(mode).textContent = data.legacy ? "—" : nodes.filter(n => n.mode === mode).length;
      const at = new Date(data.generated_at * 1000).toLocaleTimeString("zh-CN", {timeZone:"Asia/Shanghai"});
      const unknown = nodes.filter(n => n.mode === "unknown").length;
      const summary = data.legacy ? "旧版实例仅提供注册清单，执行方式待确认。" :
        "已接入独立服务的节点仍需单独验证首单是否成功。待接入网关的节点暂不可执行，本地节点仍需通过工作流校验。" +
        (unknown ? `另有 ${unknown} 个节点的执行方式待确认。` : "");
      $("notice").textContent = `更新于 ${at} · ${summary}`;
      render();
      listing.hidden = false;
    } catch {
      $("notice").textContent = "暂时无法读取画布实例 1 的节点，请检查实例状态后重试。";
      $("notice").parentElement.classList.add("failed");
      $("retry").hidden = false;
    }
  }
  for (const id of ["search", "plugin", "mode"]) $(id).addEventListener("input", render);
  $("reset").addEventListener("click", () => {
    for (const id of ["search", "plugin", "mode"]) $(id).value = "";
    render();
  });
  $("retry").addEventListener("click", load);
  load();
})();
