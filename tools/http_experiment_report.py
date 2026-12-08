"""Build a shareable result manifest from isolated HTTP experiment artifacts."""
import argparse
import json
from pathlib import Path


def build(root):
    def read(name):
        path=root/name
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
    keepalive=root/'http-keepalive-full.jsonl'
    lines=[json.loads(line) for line in keepalive.read_text(encoding='utf-8').splitlines()] if keepalive.exists() else []
    first=lines[0] if lines else None
    last=lines[-1] if lines else None
    checkpoints=[]
    if first:
        for seconds in (60,180,300,900,3600):
            checkpoint=next((row for row in lines if row['elapsed']>=first['elapsed']+seconds),None)
            checkpoints.append({'seconds_after_all_responses':seconds,'sample':checkpoint})
    browser_path=root/'http-browser.jsonl'
    browser=[]
    if browser_path.exists():
        for line in browser_path.read_text(encoding='utf-8').splitlines():
            row=json.loads(line)
            # Counts only; no page/browser IDs or account association details.
            if row['experiment']=='navigation':browser.append(row)
            else:browser.append({'experiment':row['experiment'],'at':row['at'],
                'instances':[{'port':s['port'],'counts':s['counts'],'http':s['http']} for s in row['instances']]})
    return {'scope':'isolated_loopback_tests_only_no_production_deployment',
        'keepalive':{'status':'complete' if last and last.get('final') else 'running_or_incomplete',
                     'first':first,'last':last,'checkpoints':checkpoints},
        'pressure_and_proxy':read('http-isolated.json'),'churn_and_overlap':read('http-churn.json'),
        'performance':read('http-monitor-benchmark.json'),'browser':browser,
        'browser_keepalive':read('http-browser-keepalive.json'),'ui':read('http-ui/result.json'),
        'user_port_regressions':read('user-ports-ui/results.json'),
        'limitations':['Company network forwarding has not been reproduced.',
            'Existing production HTTP connections cannot be retrospectively authenticated or classified.',
            'Client/server FD counts in keepalive harness are combined; separate worker pressure tests report server-only FD.',
            'Browser observations were recorded during incremental development; raw reuse ratios may include upgraded WS.',
            'No paid generation or production core changes; multi-day stability is not verified.']}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--outputs',type=Path,default=Path('outputs'))
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--require-complete',action='store_true')
    args=parser.parse_args()
    data=build(args.outputs)
    if args.require_complete and data['keepalive']['status']!='complete':parser.error('Real-time keepalive experiment has not finished')
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'keepalive_status':data['keepalive']['status'],'out':str(args.out)}))
