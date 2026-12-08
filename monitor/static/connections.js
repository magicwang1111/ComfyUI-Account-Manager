"use strict";
(() => {
    const $ = id => document.getElementById(id);
    const plugin = location.pathname.startsWith('/am/');
    const currentUrl = plugin ? '/am/monitor/current' : '/api/connections';
    const historyUrl = plugin ? '/am/monitor/history' : '/api/connections/history';
    let samples = [], maintenance = [], pending = false;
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
    for (let p = 8180; p <= 8187; p++) { const o = element('option', String(p)); o.value = p; $('port').append(o); }
    function render(rows) {
        rows = rows.filter(r => !$('port').value || r.instance_port === Number($('port').value));
        $('instances').replaceChildren(table(['端口/类型', '状态', '启动时间', '运行小时', '账号≈', '页面≈', 'JSON≈', '入站TCP', '出站TCP', 'WS实测', '核心登记', '视频任务', '音频任务', 'FD/软上限', '使用率', '1h增长', '告警'], rows.map(r => {
            const c = r.counts || {}, s = r.resource || {}, unknown = r.stale;
            const shown = v => unknown ? null : v;
            const tcpCount = direction => unknown || !s.tcp_directions ? null : (s.tcp_complete === false ? '≥' : '') + value(s.tcp_directions[direction]);
            return [r.instance_port + '/' + (r.instance_port <= 8183 ? '前端' : '内部'), unknown ? '未知/快照过期' : '已采样', date(s.started_at), s.uptime_seconds == null ? null : (s.uptime_seconds/3600).toFixed(1),
                ...['users_reported', 'pages_reported', 'workflows_reported'].map(k => shown(c[k])), tcpCount('inbound'), tcpCount('outbound'),
                unknown ? null : (r.tracking_complete === false ? '≥' : '') + value(c.ws_tracked),
                ...['ws_registered', 'video_request_tasks', 'audio_request_tasks'].map(k => shown(c[k])),
                unknown ? null : value(s.fd_total) + '/' + value(s.fd_soft), s.fd_ratio == null || unknown ? null : (s.fd_ratio*100).toFixed(1)+'%', shown(s.fd_growth?.['3600']), (r.alerts || []).map(a => a.code).join(', ')];
        })));
        const users = new Map();
        function user(id, name) {
            const key = id || 'unauthenticated';
            if (!users.has(key)) users.set(key, {id:key, name:name || '未认证', ports:new Set(), pages:[], connections:[]});
            return users.get(key);
        }
        for (const r of rows.filter(r => !r.stale)) {
            for (const p of r.pages || []) { const u=user(p.authenticated_user_id,p.authenticated_username); u.ports.add(r.instance_port); u.pages.push({...p, port:r.instance_port}); }
            for (const c of r.connections || []) { const u=user(c.authenticated_user_id,c.authenticated_username); u.ports.add(r.instance_port); u.connections.push(c); }
        }
        $('users').replaceChildren();
        const sorted = [...users.values()].sort((a,b) => b.connections.length-a.connections.length);
        for (const u of sorted) {
            const fresh = u.pages.filter(p=>!p.stale), ws = u.connections.filter(c=>c.connection_type==='websocket' && c.connected_at);
            const keys = new Map(); ws.forEach(c => { if(c.client_id) { const k=c.instance_port+':'+c.client_id; keys.set(k,(keys.get(k)||0)+1); }});
            const duplicates = [...keys.values()].reduce((sum,n)=>sum+Math.max(0,n-1),0);
            const workflows = fresh.some(p=>p.workflow_count==null) ? '未知' : fresh.reduce((s,p)=>s+p.workflow_count,0);
            const media = u.connections.filter(c=>['video','audio'].includes(c.connection_type)).length;
            const summary = `${u.name} · 端口 ${[...u.ports].join(',')} · 页面≈${fresh.length} · JSON≈${workflows} · WS ${ws.length} · 重复clientId ${duplicates} · 媒体任务 ${media} · 最长连接 ${Math.round(Math.max(0,...ws.map(c=>c.duration)))}秒`;
            const el = element('details'); el.append(element('summary',summary));
            el.append(table(['页面', '状态', 'JSON≈', '视频/音频元素≈', '本页观察到的重连', '心跳'],u.pages.map(p=>[p.page_id,p.stale?'疑似离线/未知':'有上报',p.workflow_count,`${p.video_count}/${p.audio_count}`,p.ws_reconnect_count,date(p.last_heartbeat_at)])));
            el.append(table(['连接ID','类型','页面关联','clientId','持续秒','最近活动'],u.connections.map(c=>[c.connection_id,c.connection_type,c.page_id||c.page_link||'未知',c.client_id,Math.round(c.duration||0),date(c.last_activity_at)])));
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
    }
    function chart() {
        const canvas=$('trend'), ctx=canvas.getContext('2d'); ctx.clearRect(0,0,canvas.width,canvas.height);
        const metric=$('metric').value, groups=new Map();
        for(const s of samples) {if($('port').value && s.instance_port!==Number($('port').value))continue; if(!groups.has(s.instance_port))groups.set(s.instance_port,[]);groups.get(s.instance_port).push(s);}
        const colors=['#2563eb','#0d9488','#7c3aed','#d97706','#db2777','#475569','#65a30d','#0891b2'];
        const extract=(s,prev)=>{const c=s.counts||{},r=s.resource_summary||{}; switch(metric){
            case 'fd':return r.fd_total;case 'tcp':return r.tcp_directions ? (r.tcp_directions.inbound||0)+(r.tcp_directions.outbound||0):null;
            case 'ws':return c.ws_tracked;case 'pages':return c.pages_reported;case 'users':return c.users_reported;case 'workflows':return c.workflows_reported;
            case 'media':return c.video_request_tasks==null?null:c.video_request_tasks+c.audio_request_tasks;
            case 'opened':case 'closed': {if(!prev||prev.lifecycle!==s.lifecycle)return null;const count=x=>metric==='opened'?(x.websocket_open||0):(x.websocket_closed||0)+(x.websocket_abnormal_close||0);return Math.max(0,count(c)-count(prev.counts||{}))*60/(s.at-prev.at);}
        }};
        const series=[...groups].map(([port,rows])=>({port,points:rows.sort((a,b)=>a.at-b.at).map((s,i,a)=>({...s,value:extract(s,a[i-1])}))}));
        const all=series.flatMap(s=>s.points).filter(p=>p.value!=null);
        if(!all.length){ctx.fillText('此范围暂无历史样本',25,35);return;}
        const min=Math.min(...all.map(p=>p.at)),max=Math.max(...all.map(p=>p.at)), top=Math.max(1,...all.map(p=>p.value));
        ctx.fillStyle='#63758b';ctx.fillText(`0 — ${top.toFixed(1)}`,15,20);ctx.fillText(date(min),35,273);ctx.fillText(date(max),760,273);
        series.forEach((s,i)=>{ctx.strokeStyle=colors[i%8];ctx.beginPath();let previous=null;
            for(const p of s.points){if(p.value==null){previous=null;continue;}const x=35+(p.at-min)/Math.max(1,max-min)*1020,y=245-p.value/top*210;
                if(!previous||previous.lifecycle!==p.lifecycle||p.at-previous.at>Math.max(180,Number($('hours').value)*3600/200))ctx.moveTo(x,y);else ctx.lineTo(x,y);
                previous=p;
            }ctx.stroke();
            for(let n=1;n<s.points.length;n++)if(s.points[n].lifecycle!==s.points[n-1].lifecycle){const x=35+(s.points[n].at-min)/Math.max(1,max-min)*1020;ctx.setLineDash([3,4]);ctx.beginPath();ctx.moveTo(x,25);ctx.lineTo(x,245);ctx.stroke();ctx.setLineDash([]);}
        });
        $('legend').replaceChildren();series.forEach((s,i)=>{const label=element('span',` ● ${s.port} `);label.style.color=colors[i%8];$('legend').append(label);});
        ctx.strokeStyle='#a34216';ctx.fillStyle='#a34216';
        for(const event of maintenance){if(event.at<min||event.at>max)continue;
            const x=35+(event.at-min)/Math.max(1,max-min)*1020;
            ctx.beginPath();ctx.moveTo(x,25);ctx.lineTo(x,245);ctx.stroke();ctx.fillText('维护 '+event.instance_port,x+2,32);
        }
    }
    async function refresh(){if(pending)return;pending=true;$('status').textContent='读取中…';try{
        const query=new URLSearchParams({hours:$('hours').value});if($('port').value)query.set('port',$('port').value);
        const responses=await Promise.all([fetch(currentUrl,{signal:AbortSignal.timeout(15000)}),fetch(historyUrl+'?'+query,{signal:AbortSignal.timeout(15000)})]);
        if(responses.some(r=>!r.ok))throw new Error('需要管理员登录或采集数据暂不可用');
        const [current,history]=await Promise.all(responses.map(r=>r.json()));render(current.instances);samples=history.samples;maintenance=history.maintenance||[];chart();$('status').textContent='已更新 '+new Date().toLocaleTimeString();
    }catch(e){$('status').textContent=e.message;}finally{pending=false;}}
    $('refresh').onclick=refresh;$('hours').onchange=refresh;$('port').onchange=refresh;$('metric').onchange=chart;
    refresh();const timer=setInterval(()=>{if(!document.hidden)refresh();},60000);window.addEventListener('pagehide',()=>clearInterval(timer),{once:true});
})();
