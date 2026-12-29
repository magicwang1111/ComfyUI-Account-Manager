"use strict";
(() => {
    const $ = id => document.getElementById(id);
    const plugin = location.pathname.startsWith('/am/');
    const business = element('a', '账号端口与素材上传管理');
    const businessUrl = new URL('/am/admin', location.href);
    if (!plugin) businessUrl.pathname = '/administration';
    business.href = businessUrl.href; business.target = '_blank'; business.rel = 'noopener';
    document.querySelector('header')?.append(business);
    if(!plugin){const uploads=element('a','素材上传监控');uploads.href='/uploads';document.querySelector('header')?.append(document.createTextNode(' · '),uploads);}
    const currentUrl = plugin ? '/am/monitor/current' : '/api/connections';
    const historyUrl = plugin ? '/am/monitor/history' : '/api/connections/history';
    let pool = false, samples = [], maintenance = [], pending = false, currentRows = [];
    const value = v => v === null || v === undefined ? '未知' : String(v);
    const date = t => t ? new Date(t * 1000).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12:false}) + ' 北京时间' : '未知';
    function element(tag, text) { const el = document.createElement(tag); if (text !== undefined) el.textContent = text; return el; }
    function table(headers, rows) {
        const wrap = element('div'); wrap.className = 'scroll';
        const result = element('table'), head = element('tr');
        headers.forEach(h => head.append(element('th', h))); result.append(head);
        rows.forEach(row => { const tr = element('tr'); row.forEach(v => tr.append(element('td', value(v)))); result.append(tr); });
        wrap.append(result); return wrap;
    }
    function detail(title, data) {
        const el = element('details'); el.append(element('summary', title), element('pre', JSON.stringify(data, null, 2))); return el;
    }
    const portsText = ports => [...ports].sort((a,b)=>a-b).join(', ') || '无';
    const liveConnection = c => !c.snapshotStale && c.disconnected_at == null && c.connection_state !== 'closed';
    const liveWS = c => c.connection_type === 'websocket' && c.connected_at != null && liveConnection(c);
    const reportedSum = (pages,key) => pages.some(p=>p[key]==null) ? null : pages.reduce((sum,p)=>sum+p[key],0);
    function heartbeatAge(at) {
        if(typeof at!=='number')return '未知';
        const seconds=Math.floor(Date.now()/1000-at);
        if(seconds<0)return '时钟偏差/未知';
        return seconds<60?`${seconds} 秒前`:seconds<3600?`${Math.floor(seconds/60)} 分钟前`:`${Math.floor(seconds/3600)} 小时前`;
    }
    function classifyPages(pages) {
        const current=pages.filter(p=>!p.snapshotStale && p.stale===false && !p.left), latest=new Map();
        for(const p of current) {
            if(!p.browser_id || !p.tab_id || typeof p.page_loaded_at!=='number')continue;
            const key=JSON.stringify([p.port,p.browser_id,p.tab_id]),old=latest.get(key);
            if(!old || p.page_loaded_at>old.page_loaded_at)latest.set(key,p);
        }
        for(const p of current) {
            const newer=latest.get(JSON.stringify([p.port,p.browser_id,p.tab_id]));
            // Diagnostic refresh correlation only. A still-reporting older document may
            // be a copied tab with a colliding tab ID, so keep both in that case.
            p.superseded=!!(newer && newer.page_id!==p.page_id && newer.page_loaded_at>p.page_loaded_at
                && typeof p.last_heartbeat_at==='number' && p.last_heartbeat_at<=newer.page_loaded_at);
        }
        return {active:current.filter(p=>!p.superseded), history:pages.filter(p=>p.snapshotStale || p.stale!==false || p.left || p.superseded)};
    }
    function pagesTable(pages, historical=false) {
        const result=table(['端口','页面','状态','JSON≈','视频/音频元素≈','本页观察到的重连','最后心跳','距今'],pages.map(p=>[
            p.port,p.page_id,historical?(p.superseded?'同标签较早记录/未知':'疑似离线/未知'):'有上报',p.workflow_count,
            `${value(p.video_count)}/${value(p.audio_count)}`,p.ws_reconnect_count,date(p.last_heartbeat_at),heartbeatAge(p.last_heartbeat_at)]));
        result.classList.add(historical?'history-pages':'active-pages');return result;
    }
    for (let p = 8180; p <= 8187; p++) { const o = element('option', String(p)); o.value = p; $('port').append(o); }
    function renderPool(rows) {
        $('instances').replaceChildren(table(['实例', '任务状态', '最近采样', '调度心跳', '进程 CPU（单核）', '常驻内存', '文件描述符 / 软上限', '启动时间'], rows.map(r => {
            const s = r.resource || {};
            if (r.stale || !r.pool) return [r.instance_port, '等待采样或快照过期', date(r.at), date(r.heartbeat), null, null, null, null];
            return [r.instance_port, r.busy ? '执行中' : '无活动任务', date(r.at), date(r.heartbeat),
                s.cpu_percent == null ? '采样预热中' : s.cpu_percent.toFixed(1)+'%',
                s.rss_bytes == null ? null : (s.rss_bytes/1048576).toFixed(1)+' MiB',
                s.fd_total == null ? null : `${s.fd_total} / ${s.fd_soft}`, date(s.started_at)];
        })));
        $('users').closest('section').hidden = true;
        $('http-instances').closest('section').hidden = true;
        $('details').closest('section').hidden = true;
        document.querySelector('header p').textContent = '隔离实例池每 5 秒采集进程资源，历史按分钟保留。实例没有上报浏览器页面、HTTP 或 WebSocket 连接。';
        if (!$('metric').querySelector('[value="rss"]')) {
            $('metric').replaceChildren(new Option('常驻内存（MiB）','rss'), new Option('进程 CPU（单核 %）','cpu'), new Option('文件描述符','fd'));
        }
    }
    function render(rows) {
        rows = rows.filter(r => !$('port').value || r.instance_port === Number($('port').value));
        if (pool) return renderPool(rows);
        $('instances').replaceChildren(table(['端口/类型', '状态', '启动时间', '运行小时', '账号≈', '页面≈', 'JSON≈', '入站TCP', '出站TCP', 'WS实测', '核心登记', '视频任务', '音频任务', 'FD/软上限', '使用率', '1h增长', '告警'], rows.map(r => {
            const c = r.counts || {}, s = r.resource || {}, unknown = r.stale;
            const shown = v => unknown ? null : v;
            const tcpCount = direction => unknown || !s.tcp_directions ? null : (s.tcp_complete === false ? '≥' : '') + value(s.tcp_directions[direction]);
            return [r.instance_port + '/' + (r.instance_port <= 8183 ? '前端' : '内部'), unknown ? '未知/快照过期' : '已采样', date(s.started_at), s.uptime_seconds == null ? null : (s.uptime_seconds/3600).toFixed(1),
                ...['users_reported', 'pages_reported', 'workflows_reported'].map(k => shown(c[k])), tcpCount('inbound'), tcpCount('outbound'),
                unknown ? null : (r.tracking_complete === false ? '≥' : '') + value(c.ws_tracked),
                ...['ws_registered', 'video_request_tasks', 'audio_request_tasks'].map(k => shown(c[k])),
                unknown ? null : value(s.fd_total) + '/' + value(s.fd_soft), s.fd_ratio == null || unknown ? null : (s.fd_ratio*100).toFixed(1)+'%', shown(s.fd_growth?.['3600']), [...(r.alerts || []).map(a => a.code),...(r.peaks?.conditions||[])].join(', ')];
        })));
        const users = new Map();
        function user(id, name) {
            const key = id == null ? 'unauthenticated' : String(id);
            if (!users.has(key)) users.set(key, {id:key, name:name || '未认证', activePagePorts:new Set(), wsPorts:new Set(),
                httpPorts:new Set(), historyPagePorts:new Set(), pages:[], connections:[], http:[], httpUnknownPorts:new Set()});
            return users.get(key);
        }
        for (const r of rows) {
            for (const p of r.pages || []) { const u=user(p.authenticated_user_id,p.authenticated_username); u.pages.push({...p, port:r.instance_port,snapshotStale:r.stale}); if(r.stale||!r.http)u.httpUnknownPorts.add(r.instance_port); }
            for (const c of r.connections || []) { const u=user(c.authenticated_user_id,c.authenticated_username); u.connections.push({...c,port:r.instance_port,snapshotStale:r.stale}); if(r.stale||!r.http)u.httpUnknownPorts.add(r.instance_port); }
            for (const c of r.http?.connections || []) {
                if(c.protocol==='websocket')continue;
                for(const [i,id] of (c.authenticated_user_ids||[]).entries()) {
                    const u=user(id,c.authenticated_usernames?.[i]);u.http.push({...c,port:r.instance_port,snapshotStale:r.stale});if(r.stale)u.httpUnknownPorts.add(r.instance_port);
                }
            }
        }
        for(const u of users.values()) {
            const pages=classifyPages(u.pages);u.activePages=pages.active;u.historyPages=pages.history;
            u.activeWS=u.connections.filter(liveWS);u.liveHTTP=u.http.filter(liveConnection);
            u.activePages.forEach(p=>u.activePagePorts.add(p.port));u.historyPages.forEach(p=>u.historyPagePorts.add(p.port));
            u.activeWS.forEach(c=>u.wsPorts.add(c.port));u.liveHTTP.forEach(c=>u.httpPorts.add(c.port));
        }
        $('users').replaceChildren();
        const sorted = [...users.values()].sort((a,b) => b.liveHTTP.length-a.liveHTTP.length || b.activeWS.length-a.activeWS.length || b.activePages.length-a.activePages.length);
        for (const u of sorted) {
            const fresh=u.activePages, ws=u.activeWS, http=u.liveHTTP;
            const keys = new Map(); ws.forEach(c => { if(c.client_id) { const k=c.instance_port+':'+c.client_id; keys.set(k,(keys.get(k)||0)+1); }});
            const duplicates = [...keys.values()].reduce((sum,n)=>sum+Math.max(0,n-1),0);
            const workflows=reportedSum(fresh,'workflow_count');
            const media = u.connections.filter(c=>liveConnection(c)&&['video','audio'].includes(c.connection_type)).length;
            const httpKnown=u.httpUnknownPorts.size===0;
            const idle=http.filter(c=>c.connection_state==='idle_http').length;
            const connectedWithoutPage=new Set([...u.wsPorts,...u.httpPorts].filter(p=>!u.activePagePorts.has(p)));
            const el=element('details');el.className='user-entry';el.dataset.userId=u.id;
            const summary=element('summary');summary.append(element('span',u.name+' · '));
            const activePorts=element('span','活跃页面端口：'+portsText(u.activePagePorts));activePorts.className='active-page-ports';summary.append(activePorts);
            summary.append(element('span',` · 页面≈${fresh.length} · JSON≈${value(workflows)}`));
            if(connectedWithoutPage.size){const hint=element('span',' · 仍有连接，页面状态未知：'+portsText(connectedWithoutPage));hint.className='connection-page-unknown';summary.append(hint);}
            el.append(summary);
            const portInfo=element('p');portInfo.className='connection-ports';
            const wsPorts=element('span','WebSocket 端口：'+portsText(u.wsPorts));wsPorts.className='ws-ports';
            const httpPorts=element('span','HTTP 关联端口：'+portsText(u.httpPorts));httpPorts.className='http-ports';
            portInfo.append(wsPorts,element('span',' · '),httpPorts);el.append(portInfo);
            const oldPorts=element('p','历史页面端口（不含活跃页面端口）：'+portsText(new Set([...u.historyPagePorts].filter(p=>!u.activePagePorts.has(p)))));
            oldPorts.className='history-page-ports muted';el.append(oldPorts);
            el.append(element('p',`WS ${ws.length} · 重复clientId ${duplicates} · 媒体任务 ${media} · 最长WS ${Math.round(Math.max(0,...ws.map(c=>c.duration||0)))}秒`));
            const mediaInfo=element('p',`活跃页面媒体元素≈ 视频 ${value(reportedSum(fresh,'video_count'))} / 音频 ${value(reportedSum(fresh,'audio_count'))}`);
            mediaInfo.className='active-media-elements';el.append(mediaInfo);
            const total=http.reduce((n,c)=>n+c.request_count,0);
            el.append(table(['HTTP关联','空闲关联','静态资源关联','近60秒首次发现','仅一次请求','复用连接占比','复用请求占比'],[[http.length,idle,
                http.filter(c=>Object.keys(c.route_category_counts).some(k=>['javascript','css','font','static','assets','extensions','scripts'].includes(k))).length,
                http.filter(c=>Date.now()/1000-c.first_observed_at<=60).length,http.filter(c=>c.request_count===1).length,
                http.length?(http.filter(c=>c.request_count>=2).length/http.length).toFixed(3):null,total?((total-http.length)/total).toFixed(3):null].map(v=>httpKnown?v:null)]));
            const allPorts=new Set([...u.activePagePorts,...u.historyPagePorts,...u.connections.map(c=>c.port),...u.http.map(c=>c.port)]);
            for(const port of [...allPorts].sort((a,b)=>a-b)) {
                const group=element('div');group.className='user-port-group';group.dataset.port=port;
                group.append(element('h3',`端口 ${port}`));
                const active=fresh.filter(p=>p.port===port), history=u.historyPages.filter(p=>p.port===port);
                if(active.length)group.append(pagesTable(active));
                const connections=u.connections.filter(c=>c.port===port && liveConnection(c));
                if(connections.length){const connectionsTable=table(['端口','连接ID','类型','页面关联','clientId','持续秒','最近活动'],connections.map(c=>[port,c.connection_id,c.connection_type,c.page_id||c.page_link||'未知',c.client_id,Math.round(c.duration||0),date(c.last_activity_at)]));connectionsTable.classList.add('ws-connections');group.append(connectionsTable);}
                const portHTTP=http.filter(c=>c.port===port);
                if(portHTTP.length)group.append(detail(`HTTP 关联连接明细（${portHTTP.length}；共享连接可能出现在多个账号下）`,portHTTP));
                if(history.length){const old=element('details');old.className='page-history muted';old.append(element('summary',`历史页面记录（${history.length}；疑似离线/未知）`),pagesTable(history,true));group.append(old);}
                const closed=[...u.connections,...u.http].filter(c=>c.port===port&&!liveConnection(c));
                if(closed.length)group.append(detail('历史连接记录（不计活跃）',closed));
                el.append(group);
            }
            $('users').append(el);
        }
        if (!sorted.length) $('users').append(element('p','暂无可用账号数据。需启用插件采集并等待页面上报。'));
        $('details').replaceChildren();
        for (const r of rows) {
            const s=r.resource||{};
            $('details').append(detail(`${r.instance_port} · FD分类、重复文件Top10、连接明细（路径已脱敏）`, {
                stale:r.stale, fd_categories:s.fd_categories, deleted_open:s.deleted_open, files_top10:s.files_top10,
                tcp_states:s.tcp_states, namespace_time_wait:s.namespace_time_wait,
                tcp:s.tcp, dropped:r.counts?.dropped, monitor_errors:r.counts?.monitor_errors,
                cpu_percent:s.cpu_percent, rss_bytes:s.rss_bytes, fd_peak:s.fd_peak,
                tracking_complete:r.tracking_complete,
                note:'first_seen_at 是首次采样时间，不是建立时间。private_peer 不能证明内部调用；出站连接不能直接证明外部API。',
            }));
        }
        renderHTTP(rows);
    }
    function renderHTTP(rows) {
        $('http-instances').replaceChildren(table(['端口','活跃HTTP','空闲HTTP','媒体/流式','WS transport','未分类TCP','FD当前/分钟峰值/本进程今日峰值','近窗口新增/关闭','有效Keep-Alive秒'],rows.map(r=>{
            const h=r.stale?null:r.http?.summary,p=r.peaks;
            return [r.instance_port,h?.active_http,h?.idle_http,h?.streaming_http,h?.websocket,
                h?.os_inbound_composition ? h.os_inbound_composition.unclassified_tcp||0:null,
                p&&!r.stale?`${value(p.fd.last)}/${value(p.fd.max)}/${value(p.fd_today_peak)}`:null,
                p&&!r.stale?`${value(p.opened_recent)}/${value(p.closed_recent)}（${Math.round(p.window_seconds)}秒）`:null,
                h?.effective_keepalive_timeouts?.join(',')];
        })));
        $('http-shared').replaceChildren();
        for(const r of rows.filter(r=>!r.stale&&r.http)){
            const h=r.http;
            $('http-shared').append(detail(`${r.instance_port} · 共享账号连接 ${h.summary.shared_identity_connections} / 未知归属 ${h.summary.unknown_identity_connections} · 空闲分布与采集状态`,{
                shared_or_unknown:h.connections.filter(c=>c.identity_confidence!=='observed_single'),
                route_families:h.route_families,
                idle_distribution:h.summary.idle_distribution,closed_idle_distribution:h.summary.closed_idle_distribution,
                counts:h.summary,peaks:r.peaks,recent_incidents:r.http_incidents, note:'分布关闭时间为采样上界；未知关闭原因不能认定为 Keep-Alive 超时。复用率统计当前被追踪连接。'}));
        }
        const previous=$('http-user').value,names=new Map();
        for(const r of rows)for(const [id,u] of Object.entries(r.http?.user_routes||{}))names.set(id,u.username);
        for(const s of samples){if($('port').value&&s.instance_port!==Number($('port').value))continue;
            for(const [id,u] of Object.entries(s.http_routes?.user_routes||{}))names.set(id,u.username);}
        $('http-user').replaceChildren();const all=element('option','全部（含未知）');all.value='';$('http-user').append(all);
        for(const [id,name] of names){const option=element('option',name);option.value=id;$('http-user').append(option);}
        if(names.has(previous))$('http-user').value=previous;
        renderRoutes(rows);
    }
    function renderRoutes(rows) {
        const uid=$('http-user').value,result=[];
        for(const r of rows.filter(r=>!r.stale)){
            const routes=uid?r.http?.user_routes?.[uid]?.routes:r.http?.routes;
            for(const [category,s] of Object.entries(routes||{})) {
                // For account filters, live connections are observed associations, requests
                // are only those authenticated as this account. Do not redistribute unknowns.
                const live=(r.http?.connections||[]).filter(c=>c.route_category_counts[category]&&(!uid||c.authenticated_user_ids.includes(uid)));
                result.push([r.instance_port,category,s.requests,s.connections,live.length,live.filter(c=>c.connection_state==='idle_http').length,
                    s.connections?(s.requests/s.connections).toFixed(2):null,date(s.last_request_at)]);
            }
        }
        $('http-routes').replaceChildren(element('p','当前进程生命周期累计；一条连接可涉及多个路由，路由连接数不能相加。'),
            table(['端口','路由类别','请求','独立连接','存活关联连接','空闲关联连接','请求/连接','最近请求'],result.sort((a,b)=>b[2]-a[2])));
        const groups=new Map(),history=[];
        for(const s of samples){if($('port').value&&s.instance_port!==Number($('port').value))continue;
            const key=s.instance_port+':'+s.lifecycle;if(!groups.has(key))groups.set(key,[]);groups.get(key).push(s);}
        for(const group of groups.values()){
            group.sort((a,b)=>a.at-b.at);if(group.length<2)continue;
            const first=group[0],last=group[group.length-1];
            const routes=s=>uid?s.http_routes?.user_routes?.[uid]?.routes:s.http_routes?.routes;
            for(const [category,end] of Object.entries(routes(last)||{})){
                if(!first.http_routes)continue;
                const start=routes(first)?.[category]||{requests:0,connections:0};
                history.push([last.instance_port,category,end.requests-start.requests,end.connections-start.connections,date(first.at),date(last.at)]);
            }
        }
        $('http-history-routes').replaceChildren(element('p','所选历史范围内同一进程的首尾样本差值；缺少基线的类别不推算，重启分段。'),
            table(['端口','路由类别','新增请求','首次涉及连接','基线时间','末样本时间'],history.sort((a,b)=>b[2]-a[2])));
    }
    function chart() {
        const canvas=$('trend'), ctx=canvas.getContext('2d'); ctx.clearRect(0,0,canvas.width,canvas.height);
        const metric=$('metric').value, groups=new Map();
        for(const s of samples) {if($('port').value && s.instance_port!==Number($('port').value))continue; if(!groups.has(s.instance_port))groups.set(s.instance_port,[]);groups.get(s.instance_port).push(s);}
        const colors=['#2563eb','#0d9488','#7c3aed','#d97706','#db2777','#475569','#65a30d','#0891b2'];
        const extract=(s,prev)=>{const c=s.counts||{},r=s.resource_summary||{}; switch(metric){
            case 'rss':return r.rss_bytes == null ? null : r.rss_bytes/1048576;case 'cpu':return r.cpu_percent;
            case 'fd':return r.fd_total;case 'tcp':return r.tcp_directions ? (r.tcp_directions.inbound||0)+(r.tcp_directions.outbound||0):null;
            case 'ws':return c.ws_tracked;case 'pages':return c.pages_reported;case 'users':return c.users_reported;case 'workflows':return c.workflows_reported;
            case 'media':return c.video_request_tasks==null?null:c.video_request_tasks+c.audio_request_tasks;
            case 'http_active':return s.http_summary?.active_http;
            case 'http_idle':return s.http_summary?.idle_http;
            case 'fd_minute_peak':return s.peaks?.fd?.max;
            case 'http_single':return s.http_summary?.ordinary_http_connections?s.http_summary.single_request_connections/s.http_summary.ordinary_http_connections:null;
            case 'http_old_idle':return s.http_summary?.idle_distribution ? s.http_summary.idle_distribution['60-65m']||0:null;
            case 'http_opened':case 'http_closed':case 'static_requests':{
                if(!prev||prev.lifecycle!==s.lifecycle)return null;
                const key=metric==='http_opened'?'opened':metric==='http_closed'?'closed':'static_requests';
                const a=prev.http_summary?.totals?.[key],b=s.http_summary?.totals?.[key];
                return a==null||b==null?null:Math.max(0,b-a)*60/(s.at-prev.at);
            }
            case 'opened':case 'closed': {if(!prev||prev.lifecycle!==s.lifecycle)return null;const count=x=>metric==='opened'?(x.websocket_open||0):(x.websocket_closed||0)+(x.websocket_abnormal_close||0);return Math.max(0,count(c)-count(prev.counts||{}))*60/(s.at-prev.at);}
        }};
        const series=[...groups].map(([port,rows])=>({port,points:rows.sort((a,b)=>a.at-b.at).map((s,i,a)=>({...s,value:extract(s,a[i-1])}))}));
        const all=series.flatMap(s=>s.points).filter(p=>p.value!=null);
        $('legend').replaceChildren();
        if(!all.length){ctx.fillText('此范围暂无历史样本',25,35);return;}
        const min=Math.min(...all.map(p=>p.at)),max=Math.max(...all.map(p=>p.at)), top=Math.max(1,...all.map(p=>p.value));
        ctx.fillStyle='#63758b';ctx.fillText(`0 — ${top.toFixed(1)}`,15,20);ctx.fillText(date(min),35,273);ctx.fillText(date(max),760,273);
        series.forEach((s,i)=>{ctx.strokeStyle=colors[i%8];ctx.beginPath();let previous=null;
            for(const p of s.points){if(p.value==null){previous=null;continue;}const x=35+(p.at-min)/Math.max(1,max-min)*1020,y=245-p.value/top*210;
                if(!previous||previous.lifecycle!==p.lifecycle||p.at-previous.at>Math.max(180,Number($('hours').value)*3600/200))ctx.moveTo(x,y);else ctx.lineTo(x,y);
                previous=p;
            }ctx.stroke();
            if(s.points.filter(p=>p.value!=null).length===1){const p=s.points.find(p=>p.value!=null);ctx.fillStyle=colors[i%8];ctx.fillRect(33+(p.at-min)/Math.max(1,max-min)*1020,243-p.value/top*210,4,4);}
            for(let n=1;n<s.points.length;n++)if(s.points[n].lifecycle!==s.points[n-1].lifecycle){const x=35+(s.points[n].at-min)/Math.max(1,max-min)*1020;ctx.setLineDash([3,4]);ctx.beginPath();ctx.moveTo(x,25);ctx.lineTo(x,245);ctx.stroke();ctx.setLineDash([]);}
        });
        $('legend').replaceChildren();series.forEach((s,i)=>{const label=element('span',` ● ${s.port} `);label.style.color=colors[i%8];$('legend').append(label);});
        ctx.strokeStyle='#a34216';ctx.fillStyle='#a34216';
        for(const event of maintenance){if(event.at<min||event.at>max)continue;
            const x=35+(event.at-min)/Math.max(1,max-min)*1020;
            ctx.beginPath();ctx.moveTo(x,25);ctx.lineTo(x,245);ctx.stroke();ctx.fillText('维护 '+event.instance_port,x+2,32);
        }
    }
    let historyKey, historyAt = 0;
    async function refresh(manual=true){if(pending)return;pending=true;$('status').textContent='读取中…';try{
        const query=new URLSearchParams({hours:$('hours').value});if($('port').value)query.set('port',$('port').value);
        const needHistory=manual || !pool || historyKey!==String(query) || Date.now()-historyAt>=60000;
        const requests=[fetch(currentUrl,{signal:AbortSignal.timeout(15000)})];
        if(needHistory)requests.push(fetch(historyUrl+'?'+query,{signal:AbortSignal.timeout(15000)}));
        const responses=await Promise.all(requests);
        if(responses.some(r=>!r.ok))throw new Error('需要管理员登录或采集数据暂不可用');
        const [current,history]=await Promise.all(responses.map(r=>r.json()));
        pool=current.pool===true;
        currentRows=current.instances;
        if(history){
            historyAt=Date.now();historyKey=String(query);
            samples=history.samples;maintenance=history.maintenance||[];
        }
        render(currentRows);
        if(history)chart();
        const visible=currentRows.filter(r=>!$('port').value||r.instance_port===Number($('port').value));
        const fresh=visible.filter(r=>!r.stale && r.at && (!pool || r.pool));
        $('status').textContent=fresh.length ? `有效快照 ${fresh.length}/${visible.length} · 最近采样 ${date(Math.max(...fresh.map(r=>r.at)))}` : '没有有效快照，请检查采集服务';
    }catch(e){$('status').textContent=e.message;}finally{pending=false;}}
    $('refresh').onclick=refresh;$('hours').onchange=refresh;$('port').onchange=refresh;$('metric').onchange=chart;
    $('http-user').onchange=()=>renderRoutes(currentRows.filter(r=>!$('port').value||r.instance_port===Number($('port').value)));
    let timer;
    async function poll(){
        clearTimeout(timer);
        if(!document.hidden)await refresh(false);
        clearTimeout(timer);
        timer=setTimeout(poll,pool?5000:60000);
    }
    document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll();});
    poll();
})();
