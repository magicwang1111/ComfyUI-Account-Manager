"""Validate redacted measurements independently of the producer's pass flag."""
import hashlib
import json
from pathlib import Path
import re

RESUME = dict(initial_worker='port', resumed_worker='port', job_sha256='hash', accepted_orders=1,
              duplicate_orders=0, duplicate_charges=0, deliveries=1, initial_worker_released=True,
              result_verified=True, status='completed', queries='positive')
RULES = {
    'browser_canvas': dict(canvas_loaded=True, upload=True, partial_execution=True, websocket=True, errors=0),
    'history_refill': dict(images='positive',videos='positive',multi_select=True,reexecuted=True,missing=0),
    'preview_download_range': dict(status=206, decoded_frames='positive', range_matches=True,
                                   source_sha256='hash',download_sha256='hash'),
    'ubuntu_acl': dict(service_uid='positive',created=True,read_back=True,rewritten=True,foreign_denied=True),
    'workflow_replay': dict(samples='positive',completed='positive',failed=0,skipped=0,corpus_sha256='hash'),
    'provider_replay': dict(accepted='positive',succeeded='positive',failed_case=True,timeout_case=True,
                            unknown_not_resent=True,download_retry=True,duplicate_orders=0),
    'billing': dict(same_node_calls=3,receipt_ids='three',charge_ids='three',duplicate_charges=0),
    'cross_worker_resume': RESUME,
    'workspace_isolation': dict(distinct_accounts=True,distinct_workspaces=True,same_filename=True,
                                own_reads=2,foreign_reads=0,denied_reads=2),
    'admin_audit': dict(receipts='positive',matched='positive',wrong_owner=0,missing=0,late_overwrites=0),
    'linux_transfer': dict(source_bytes='positive',received_bytes='positive',source_sha256='hash',
                           download_sha256='hash',permissions_verified=True),
    'durable_receipts': dict(restarted=True,before_sha256='hash',after_sha256='hash',resubmissions=0),
    'comfy_helpers': dict(passed_cases='positive',failed=0,skipped=0,folder_paths_sha256='hash'),
    'worker_release': dict(idle=True,heartbeat_pid='positive',worker_pid='positive',active_jobs=0,
                           result_retrieved=True,release_confirmed=True),
    'mixed_version_resume': dict(cases='matrix'),
}
EQUAL = {'workflow_replay':[('samples','completed')], 'admin_audit':[('matched','receipts')],
         'linux_transfer':[('source_bytes','received_bytes'),('source_sha256','download_sha256')],
         'preview_download_range':[('source_sha256','download_sha256')],
         'durable_receipts':[('before_sha256','after_sha256')], 'worker_release':[('heartbeat_pid','worker_pid')]}


def valid(value, rule):
    if rule == 'positive':
        return type(value) is int and value>0
    if rule == 'port':
        return type(value) is int and 8180<=value<=8187
    if rule == 'hash':
        return isinstance(value,str) and bool(re.fullmatch('[a-f0-9]{64}',value))
    if rule == 'three':
        return isinstance(value,list) and len(value)==3 and all(valid(v,'hash') for v in value) and len(set(value))==3
    return type(value) is type(rule) and value==rule


def measure(check, results, old, new):
    rules = RULES[check]
    if not isinstance(results,dict) or set(results)!=rules.keys():
        raise ValueError('Unexpected measurement fields: '+check)
    for key, rule in rules.items():
        value = results[key]
        if rule == 'matrix':
            if old==new or not isinstance(value,list) or len(value)!=4:
                raise ValueError('Missing mixed-version cases')
            pairs = set()
            for row in value:
                pairs.add((row['creator'],row['resumer']))
                measure('cross_worker_resume',row['resume'],old,new)
                if set(row)!={'creator','resumer','resume','checkpoint','receipt','schema','canvas'} or not all(
                        row[k] is True for k in ('checkpoint','receipt','schema','canvas')):
                    raise ValueError('Mixed-version incompatibility')
            if pairs!={(a,b) for a in (old,new) for b in (old,new)} or len({r['resume']['job_sha256'] for r in value})!=4:
                raise ValueError('Incomplete mixed-version matrix')
        elif not valid(value,rule):
            raise ValueError('Invalid measurement: '+check+'.'+key)
    if check=='cross_worker_resume' and results['initial_worker']==results['resumed_worker']:
        raise ValueError('Worker did not change')
    for a,b in EQUAL.get(check,()):
        if results[a]!=results[b]:
            raise ValueError('Inconsistent measurements: '+check)


def validate(check,item,old,new):
    if (item['ref']!=new or item['check']!=check or item['passed'] is not True or
            not valid(item['paid_calls'],0) or item['target']!='isolated'):
        raise ValueError('Invalid evidence: '+check)
    measure(check,item['results'],old,new)


def collect(source,dest,old,new):
    # Accept only the named, redacted outputs of independent trial probes.
    records = {}
    for check in RULES:
        item = json.loads((source/(check+'.json')).read_bytes())
        if set(item)!={'check','ref','results','paid_calls','target'}:
            raise ValueError('Invalid probe envelope: '+check)
        validate(check,dict(item,passed=True),old,new)
        item['passed'] = True
        raw = json.dumps(item,sort_keys=True,allow_nan=False).encode()
        records[check] = (hashlib.sha256(raw).hexdigest(),raw)
    dest.mkdir(parents=True,exist_ok=True)
    for digest,raw in records.values():
        path = dest/(digest+'.json')
        if path.exists() and path.read_bytes()==raw:
            continue
        with path.open('xb') as output:
            output.write(raw)
    return {key:v[0] for key,v in records.items()}
