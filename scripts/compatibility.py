"""114 compatibility gates for committed Git objects, isolated probes and reviewed artifacts."""
import argparse
import asyncio
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
REVIEW = 'refs/remotes/origin/compatibility-114'
QUICK = 'business_nodes canvas_business native_media pool_calls provider_worker'.split()
FULL = QUICK + ('legacy_114 canvas_workspace pool_dispatch pool_gateway pool_media pool_worker '
                'provider_receipts provider_audit workflow_inventory').split()
CANDIDATE = 'compatibility_114 roll_114 stage_native 114_native release_114 mixed_114'.split()
if not __package__:
    sys.path.insert(0, str(ROOT))
from scripts import evidence_114
from deploy import stage_114_pool as stage, runtime_114 as runtime
REQUIRED = tuple(evidence_114.RULES)


def classify(ref):
    names = {p for p in git('ls-tree','-r','--name-only',ref,'tests').decode().splitlines()
             if p.endswith('.py') and (Path(p).name.startswith('test_') or p.endswith('_test.py'))}
    offline = {'tests/test_'+n+'.py' for n in FULL+CANDIDATE}
    deferred = set(json.loads(git('show',ref+':compatibility/separate-tests.json')))
    if names != offline | deferred or deferred & offline:
        raise ValueError('Unclassified, duplicate or missing tests: '+str(sorted((names ^ (offline|deferred)) | (deferred & offline))))


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT)


def commit(ref):
    return git('rev-parse', '--verify', '--end-of-options', ref+'^{commit}').decode().strip()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def files(ref, *patterns):
    with zipfile.ZipFile(io.BytesIO(git('archive', '--format=zip', ref, '--', *patterns))) as archive:
        for entry in archive.infolist():
            if not entry.is_dir():
                yield entry.filename, archive.read(entry)


def route(call):
    if not isinstance(call.func, ast.Attribute) or not call.args:
        return
    owner = ast.unparse(call.func.value).split('.')[-1]
    verb = call.func.attr
    if owner == 'router' and verb.startswith('add_'):
        verb = verb[4:]
    elif owner not in ('web', 'routes'):
        return
    args = call.args
    if verb == 'route' and len(args) >= 2:
        verb, args = ast.unparse(args[0]).strip("'"), args[1:]
    if verb.lower() in ('get','post','put','patch','delete','head','options','*'):
        path = args[0]
        return verb.upper()+' '+(path.value if isinstance(path, ast.Constant) and isinstance(path.value, str)
                                 else ast.unparse(path))


def changes(ref, since):
    log = git('log','--reverse','--format=%x1e%H%x09%aI%x09%s%x00','--name-only','-z',
              '--diff-merges=first-parent','--since='+since,ref).decode()
    rows = []
    for entry in log.split('\x1e')[1:]:
        header, paths = entry.split('\0',1)
        rev, date, subject = header.split('\t', 2)
        paths = paths.strip('\0\n')
        rows.append(dict(ref=rev,date=date,subject=subject,files=paths.split('\0') if paths else []))
    return rows


def inventory(ref):
    routes, nodes, tests, deps = set(), {}, {}, {}
    for name, raw in files(ref, '*.py', '*requirements.txt', 'pyproject.toml'):
        if not name.endswith('.py'):
            deps[name] = hashlib.sha256(raw.replace(b'\r\n',b'\n')).hexdigest()
            continue
        if name.startswith('tests/'):
            if name.startswith('tests/test_'):
                tests[name] = sum(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                                  n.name.startswith('test_') for n in ast.walk(ast.parse(raw)))
            continue
        tree = ast.parse(raw, name)
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and (endpoint := route(n)):
                routes.add(name+' '+endpoint)
            if name == 'deploy/business_nodes.py' and isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == 'TABLE':
                for repo, names in ast.literal_eval(n.value):
                    for kind in names:
                        if kind in nodes:
                            raise ValueError('Duplicate node registration')
                        nodes[kind] = repo
    return dict(ref=ref, routes=sorted(routes), registry=nodes, tests=tests, dependencies=deps)


def node_contract(info):
    if not isinstance(info, dict) or not info:
        raise ValueError('Missing /object_info')
    result = {}
    for name, node in info.items():
        if not isinstance(node['input'], dict) or not isinstance(node['output'], list):
            raise ValueError('Malformed /object_info')
        # Preserve widget order even on old backends without input_order. Never export option values.
        shape = {k: digest(node[k]) for k in ('output','output_name','output_is_list','output_node','input_order') if k in node}
        for group, ports in node['input'].items():
            shape[group+'/order'] = digest(list(ports))
            for port, spec in ports.items():
                shape[group+'/'+port] = digest(spec)
        result[name] = shape
    return result


def differences(old, new):
    errors = ['route removed '+v for v in sorted(set(old['routes'])-set(new['routes']))]
    for field in ('registry','dependencies','nodes','http'):
        for key, expected in old.get(field, {}).items():
            actual = new.get(field, {}).get(key)
            if actual != expected:
                if field == 'nodes' and actual is not None:
                    errors.extend(f'node {key} {p}' for p in sorted(set(expected)|set(actual)) if expected.get(p)!=actual.get(p))
                else:
                    errors.append(f'{field} changed or missing {key}')
    if old.get('dependencies', {}).keys() != new.get('dependencies', {}).keys():
        errors.append('Dependency manifest set changed')
    return errors


def regression(ref, oracle, suite, cases=None, comfy=None):
    names = QUICK if suite == 'quick' else FULL
    if suite == 'candidate':
        if not sys.platform.startswith('linux'):
            raise ValueError('Candidate archive tests require Linux network isolation')
        classify(ref)
        names = CANDIDATE
    if suite == 'quick' and sys.platform.startswith('linux'):
        names = [*names, 'legacy_114', 'provider_audit']
    selected = cases or ['tests/test_'+s+'.py' for s in names]
    with tempfile.TemporaryDirectory(prefix='am114-') as folder:
        base = Path(folder).resolve()
        root = base/'custom_nodes'/'account_manager'
        if comfy:
            (base/'folder_paths.py').write_bytes((comfy/'folder_paths.py').read_bytes())
        for revision, testing in ((ref, False), (ref if suite == 'candidate' else oracle, True)):
            patterns = ['*.py']
            if suite=='candidate' and not testing:
                patterns.extend(['monitor/static/app.js','monitor/static/business/migrate.js'])
            for name, data in files(revision, *patterns):
                if name.startswith('tests/') != testing:
                    continue
                path = root/name
                if not path.resolve().is_relative_to(root):
                    raise ValueError('Invalid archive path')
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(data)
        if suite == 'candidate':
            for name, data in files(oracle, 'deploy/*.py', 'utils/scheduler_store.py'):
                path = root/'previous'/name
                if not path.resolve().is_relative_to(root/'previous'):
                    raise ValueError('Invalid previous archive')
                path.parent.mkdir(exist_ok=True,parents=True)
                path.write_bytes(data)
        env = {k: os.environ[k] for k in ('PATH','SystemRoot','WINDIR','SYSTEMROOT','LANG') if k in os.environ}
        env.update(HOME=folder, USERPROFILE=folder, TEMP=folder, TMP=folder, TMPDIR=folder,
                   PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        if suite == 'candidate':
            env.update(PATH='/usr/bin:/bin', AM114_TEST_GIT='1', GIT_CONFIG_NOSYSTEM='1')
        report = base/'results.json'
        cmd = [sys.executable,'-I','-B',str(ROOT/'scripts/offline_114.py'),str(report),*selected]
        if sys.platform.startswith('linux'):
            cmd = ['unshare','--user','--map-current-user','--net','--keep-caps',
                   'sh','-ec','ip link set lo up && exec "$@"','offline',*cmd]
        run = subprocess.run(cmd, cwd=root, env=env, timeout=240)
        stats = json.loads(report.read_bytes()) if report.exists() else {}
        return dict(ref=ref, oracle=oracle, suite=suite, **stats, exit_code=run.returncode,
                    isolation='netns' if sys.platform.startswith('linux') else 'python-hook',
                    passed=run.returncode == 0 and not stats.get('failed') and not stats.get('skipped')
                    and all(any(case.startswith(item.removeprefix('tests/')) for case in stats.get('passed_cases', []))
                            for item in selected))



ORACLE = 'c045462d9276d6495e419927d49bd2101afac4ee'
HTTP = {'POST /prompt','GET /queue','GET /history','GET /history/{prompt_id}',
        'GET /view','POST /upload/image','POST /upload/mask','GET /object_info',
        'GET /ws','POST /am/api/prompt'}
INCIDENTS = {
    'f65b1e2':'legacy_114.py::test_native_video_and_widget',
    '21a4c56':'legacy_114.py::test_public_video_name',
    '4ccdeb4':'legacy_114.py::test_legacy_video_binding',
    '85860a1':'canvas_business.py::test_browser_subgraph',
    '3f998e2':'canvas_business.py::test_gateway_forwards_native_inputs',
    'bae9884':'provider_audit.py::test_home_audit_across_resume',
}


EXPECTED_FAILURE = {
    'f65b1e2': "KeyError: 'video'",
    '21a4c56': "== 'video'",
    '4ccdeb4': '404 == 206',
    '85860a1': "KeyError: 'front'",
    '3f998e2': 'ProtectedInput',
    'bae9884': 'DID NOT RAISE',
}


def incidents():
    if not sys.platform.startswith('linux'):
        raise ValueError('Historical Range replay requires Linux')
    rows = []
    for fix, case in INCIDENTS.items():
        outcomes = [regression(commit(r), ORACLE, 'incident', ['tests/test_'+case]) for r in (fix+'^', fix)]
        before, after = outcomes
        expected = EXPECTED_FAILURE[fix]
        rows.append(dict(parent=before['ref'], fix=after['ref'], test=case, expected=expected,
                         passed=before.get('failed') == ['test_'+case] and before['exit_code'] == 1
                         and expected in before.get('failure_messages', {}).get('test_'+case,'') and after['passed']))
    return dict(incidents=rows, oracle=ORACLE, passed=all(row['passed'] for row in rows))


def snapshot(ref, observations=None):
    result = inventory(ref)
    if observations:
        raw = observations if isinstance(observations,dict) else json.loads(observations.read_bytes())
        if raw['ref'] != ref or not raw['versions'] or not HTTP <= raw['http'].keys():
            raise ValueError('Incomplete or mismatched runtime evidence')
        result['nodes'] = node_contract(raw['object_info'])
        result['http'] = {}
        for endpoint, response in raw['http'].items():
            if not (100 <= response['status'] <= 599 and response['request'] and response['response']):
                raise ValueError('Incomplete HTTP probe')
            result['http'][endpoint] = digest(response)
        result['versions'] = raw['versions']
    return result


def validate_review(old, new, approval, read):
    if not old.get('nodes') or not HTTP <= old.get('http', {}).keys() or not old.get('versions'):
        raise ValueError('Missing stable runtime contract')
    if not new.get('nodes') or not new.get('versions') or not HTTP <= new.get('http', {}).keys():
        raise ValueError('Missing candidate runtime contract')
    if not new['registry'] or not set(new['registry']) <= new['nodes'].keys():
        raise ValueError('Candidate registration coverage incomplete')
    if not old['registry'] or not set(old['registry']) <= old['nodes'].keys():
        raise ValueError('Stable registration coverage incomplete')
    if (approval['baseline'] != digest(old) or approval['candidate'] != digest(new) or
            not evidence_114.valid(approval['paid_calls'],0) or not approval['reviewer'].strip() or approval['rollback'] != old['ref']):
        raise ValueError('Approval does not match these snapshots')
    for check in REQUIRED:
        record = approval['checks'][check]
        if not re.fullmatch('[0-9a-f]{64}', record):
            raise ValueError('Missing acceptance: '+check)
        evidence = read('evidence/'+record+'.json')
        evidence_114.validate(check,evidence,old['ref'],new['ref'])
        if digest(evidence) != record:
            raise ValueError('Invalid acceptance: '+check)
        if check=='comfy_helpers' and 'folder_paths_sha256' in new['versions']:
            if evidence['results']['folder_paths_sha256'] != new['versions']['folder_paths_sha256']:
                raise ValueError('Helper tests used another ComfyUI')
    actual = differences(old, new)
    allowed = approval['approved_changes']
    if any(not reason.strip() or change not in actual for change, reason in allowed.items()):
        raise ValueError('Stale or unexplained exception')
    return [diff for diff in actual if diff not in allowed]


def worker_files(ref):
    src = {k:v.decode().replace('\r\n','\n') for k,v in files(ref,'deploy/*.py','utils/*.py')}
    return stage.worker_manifest(src)


def production_files(record, ref, normalized):
    # Only reconstruct line endings, never substitute source or trust recorded hashes.
    if record['ref'] != ref or record['normalized'] != normalized:
        raise ValueError('Production source mismatch')
    expected = normalized.copy()
    for name, lines in record['crlf_lines'].items():
        if name not in normalized or '/' in name:
            raise ValueError('Unknown production module')
        raw = git('show',ref+':deploy/'+name).replace(b'\r\n',b'\n')
        if hashlib.sha256(raw).hexdigest() != normalized[name]:
            raise ValueError('Production module mismatch')
        if lines == 'all':
            raw = raw.replace(b'\n',b'\r\n')
        else:
            parts = raw.split(b'\n')
            if (not isinstance(lines,list) or not lines or
                    any(type(i)!=int or not 1<=i<len(parts) for i in lines) or sorted(set(lines))!=lines):
                raise ValueError('Invalid CRLF line list')
            for i in lines:
                parts[i-1] += b'\r'
            raw = b'\n'.join(parts)
        expected[name] = hashlib.sha256(raw).hexdigest()
    if expected != record['versions']['worker']:
        raise ValueError('Production byte manifest mismatch')
    return expected


def deployment(ref, observed, production=None):
    normalized = worker_files(ref)
    expected = normalized if production is None else production_files(production,ref,normalized)
    workers = observed['workers']
    if set(workers)!={str(i) for i in runtime.PORTS}:
        raise ValueError('Expected all eight workers')
    def mismatches(actual, target):
        return sorted(k for k in set(actual)|set(target) if actual.get(k)!=target.get(k))
    rows = {port:dict(files=mismatches(w['files'],expected),source_differences=mismatches(w['normalized'],normalized),
                      changed_since_start=w['newer']) for port,w in workers.items()}
    shared = observed['shared']
    bootstrap = sorted({w['bootstrap'] for w in workers.values()})
    result = dict(ref=ref,workers=rows,expected_worker=expected,shared=runtime.fingerprint(shared),
                  folder_paths_sha256=shared['folder_paths_sha256'],bootstrap=bootstrap,
                  passed=len(bootstrap)==1 and all(not any(row.values()) for row in rows.values()))
    if production is not None:
        versions = production['versions']
        result['production'] = digest(production)
        result['component_drift'] = [key for key in ('shared','folder_paths_sha256') if result[key]!=versions[key]]
        if bootstrap != [versions['bootstrap']]:
            result['component_drift'].append('bootstrap')
        if {port:w['unit'] for port,w in workers.items()} != production['units']:
            result['component_drift'].append('units')
        result['passed'] = result['passed'] and not result['component_drift']
    return result


def release(ref, comfy):
    if not sys.platform.startswith('linux'):
        raise ValueError('Release checks require isolated Linux tests')
    if ref != commit('refs/heads/main') or ref != commit('HEAD'):
        raise ValueError('Release must run from the exact main commit')
    if ref != commit('refs/remotes/origin/main'):
        raise ValueError('Refresh main before release')
    git('diff','--exit-code','HEAD','--','deploy/stage_114_pool.py','scripts/compatibility.py',
        'scripts/offline_114.py','scripts/evidence_114.py','monitor/canvas_extensions.py','deploy/runtime_114.py')
    review = commit(REVIEW)
    def read(path):
        return json.loads(git('show',review+':'+path))
    production = None
    if git('ls-tree','--name-only',review,'production.json').strip():
        production = read('production.json')
        if not isinstance(production,dict) or commit(production['ref']) != production['ref']:
            raise ValueError('Invalid production ref')
        production_files(production,production['ref'],worker_files(production['ref']))
    if not git('ls-tree','--name-only',review,'baseline.json').strip():
        if production is not None:
            raise ValueError('Production '+production['ref']+' recorded. Independent runtime acceptance pending')
        raise ValueError('Independent stable baseline pending verification')
    old = read('baseline.json')
    if production is not None and (production['ref']!=old['ref'] or old['production']!=digest(production)
            or any(old['versions'][key]!=value for key,value in production['versions'].items())):
        raise ValueError('Stable snapshot differs from production record')
    new = read('snapshots/'+ref+'.json')
    approval = read('approvals/'+ref+'.json')
    if new['ref'] != ref or commit(old['ref']) != old['ref']:
        raise ValueError('Wrong deployed or candidate revision')
    for data in (old,new):
        if any(data[k] != v for k,v in inventory(data['ref']).items()):
            raise ValueError('Snapshot differs from source')
    errors = validate_review(old,new,approval,read)
    if old['versions'] != new['versions'] and not approval.get('dependency_reason','').strip():
        errors.append('Unreviewed environment change')
    if any(old['versions'][k]!=new['versions'][k] for k in ('shared','bootstrap','folder_paths_sha256')):
        errors.append('Shared services require a separate migration')
    for data in (old,new):
        versions = data['versions']
        if not all(evidence_114.valid(versions[k],'hash') for k in ('shared','bootstrap','folder_paths_sha256')):
            errors.append('Missing reviewed component fingerprints')
        expected = worker_files(data['ref'])
        if data is old and production is not None:
            expected = production_files(production,old['ref'],expected)
        if versions['worker']!=expected:
            errors.append('Worker manifest differs from reviewed source')
    plan = dict(ref=ref,baseline=old['ref'],review=review,previous=old['versions']['worker'],
                **{key:new['versions'][key] for key in ('worker','bootstrap','shared','folder_paths_sha256')})
    oracle = commit(approval['oracle'])
    if oracle != approval['oracle']:
        raise ValueError('Expected immutable test revision')
    if (not comfy or hashlib.sha256((comfy/'folder_paths.py').read_bytes()).hexdigest()
            != new['versions']['folder_paths_sha256']):
        errors.append('ComfyUI dependency mismatch')
    report = dict(ref=ref, baseline=old['ref'], review=review, plan=plan, differences=errors,
                  approved_changes=approval['approved_changes'], rollback=approval['rollback'], passed=False)
    if not errors:
        stable = regression(old['ref'],oracle,'full',comfy=comfy)
        candidate = regression(ref,oracle,'full',comfy=comfy)
        current = regression(ref,old['ref'],'candidate',comfy=comfy)
        report.update(stable=stable, candidate=candidate, current=current,
                      passed=current['passed'] and stable['passed'] and candidate['passed'] and stable['passed_cases']==candidate['passed_cases'])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action',required=True)
    for name in ('inventory','baseline','compare','regression','incidents','release-check','collect-evidence','inspect-deployment','collect-runtime'):
        p = sub.add_parser(name)
        p.add_argument('--out',type=Path)
        if name != 'incidents':
            p.add_argument('--ref', default='main' if name=='compare' else 'HEAD',required=name=='baseline')
        if name == 'collect-runtime':
            p.add_argument('--target',choices=['isolated'],required=True)
            p.add_argument('--gateway',type=Path,required=True)
        if name == 'inspect-deployment':
            p.add_argument('--production',type=Path)
            p.add_argument('--observations',type=Path,required=True)
        if name == 'collect-evidence':
            p.add_argument('--stable',required=True)
            p.add_argument('--source',type=Path,required=True)
            p.add_argument('--dest',type=Path,required=True)
        if name == 'inventory':
            p.add_argument('--since',help='Include commit subjects and changed paths since this Git date')
        if name in ('baseline','compare'):
            p.add_argument('--observations',type=Path)
        if name == 'compare':
            p.add_argument('--candidate',default='HEAD')
            p.add_argument('--baseline',type=Path)
        if name == 'regression':
            p.add_argument('--suite',choices=('quick','full','frozen','candidate'),default='quick')
            p.add_argument('--offline',action='store_true',required=True)
            p.add_argument('--oracle',default=ORACLE)
        if name in ('regression','release-check'):
            p.add_argument('--comfy',type=Path,default=os.getenv('AM114_COMFY_ROOT'))
    args = parser.parse_args()
    try:
        if args.action != 'incidents':
            ref = commit(args.ref)
        if args.action == 'incidents':
            report = incidents()
        elif args.action == 'collect-runtime':
            from scripts import trial_114
            raw = asyncio.run(trial_114.collect(ref,json.loads(args.gateway.read_bytes())))
            report = snapshot(ref,raw)
        elif args.action == 'inspect-deployment':
            record = json.loads(args.production.read_bytes()) if args.production else None
            if args.production and not isinstance(record,dict):
                raise ValueError('Missing production record')
            report = deployment(ref,json.loads(args.observations.read_bytes()),record)
        elif args.action == 'collect-evidence':
            report = dict(ref=ref,checks=evidence_114.collect(args.source,args.dest,commit(args.stable),ref))
        elif args.action == 'regression':
            report = regression(ref,commit(args.oracle),args.suite,comfy=args.comfy)
        elif args.action == 'release-check':
            report = release(ref,args.comfy)
        elif args.action == 'compare':
            old = json.loads(args.baseline.read_bytes()) if args.baseline else inventory(ref)
            if args.observations and not old.get('nodes'):
                raise ValueError('Runtime comparison needs a runtime baseline')
            if args.baseline and old['ref'] != ref:
                raise ValueError('Baseline ref mismatch')
            new = snapshot(commit(args.candidate),args.observations)
            errors = differences(old,new)
            report = dict(baseline=ref, ref=new['ref'], differences=errors,
                          runtime='nodes' in old and 'nodes' in new, passed=not errors)
        else:
            report = snapshot(ref,getattr(args,'observations',None))
            if getattr(args,'since',None):
                report['changes'] = changes(ref,args.since)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        report = dict(passed=False, error=str(exc))
    payload = json.dumps(report,indent=2,sort_keys=True)+'\n'
    if args.out:
        try:
            args.out.parent.mkdir(parents=True,exist_ok=True)
            with args.out.open('x',encoding='utf8') as stream:
                stream.write(payload)
            print(args.out, digest(report))
        except OSError as exc:
            print(exc, file=sys.stderr)
            if args.action == 'release-check':
                print('RELEASE BLOCKED')
            return 1
    elif args.action != 'regression' or 'error' in report:
        print(payload)
    if args.action == 'regression' and not report['passed']:
        print('REGRESSION INCOMPLETE OR FAILED', file=sys.stderr)
    if args.action == 'release-check':
        print('RELEASE CHECK PASSED' if report['passed'] else 'RELEASE BLOCKED')
    return 0 if report.get('passed',True) else 1


if __name__ == '__main__':
    sys.exit(main())
