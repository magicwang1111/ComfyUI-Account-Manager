"""Run selected offline regressions in separate interpreters; never invokes live tests."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
SUITES=['test_port_upload','test_users_db','test_task_sessions','test_internal_api','test_agent_tasks',
        'test_agent_workflow','test_scheduler_store','test_asset_access','test_asset_api_isolation',
        'test_asset_routing','test_history_assets','test_frontend_reload','test_frontend',
        'test_connection_resources','test_http_connections','test_monitor_data_review','test_http_diagnostics']


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--release-preflight',action='store_true',help='Also run existing isolated release gate suites')
    args=parser.parse_args();results=[]
    from rolling_restart_idle import PREFLIGHT_MODULES
    suites=list(dict.fromkeys(SUITES+(list(PREFLIGHT_MODULES) if args.release_preflight else [])))+['monitor_pytest']
    for suite in suites:
        start=time.perf_counter()
        command=[sys.executable,'-m','unittest','discover','-s','tests','-p',suite+'.py','-q']
        if suite in PREFLIGHT_MODULES or suite in ('test_connection_resources','test_http_connections','test_http_diagnostics'):
            command=[sys.executable,'-m','unittest','tests.'+suite,'-q']
        if suite=='monitor_pytest':
            command=[sys.executable,str(ROOT/'tools/validate_monitor.py'),'--out',str(args.out.resolve().with_suffix('.monitor.txt'))]
        result=subprocess.run(command,cwd=ROOT,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=300)
        row={'suite':suite,'exit_code':result.returncode,'seconds':time.perf_counter()-start,'output':(result.stdout+result.stderr)[-16000:]}
        if 'Ran 0 tests' in row['output'] or (args.release_preflight and suite in PREFLIGHT_MODULES and 'skipped' in row['output'].strip().split('\n')[-1]):
            row['exit_code']=1
        results.append(row);print(f'{suite}: {result.returncode} ({row["seconds"]:.1f}s)',flush=True)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
    return int(any(r['exit_code'] for r in results))


if __name__=='__main__': raise SystemExit(main())
