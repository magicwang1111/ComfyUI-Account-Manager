import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from .resource_test_support import module

diagnostics = module('http_diagnostics', 'tools/http_connection_diagnostics.py')


class DiagnosticsTests(unittest.TestCase):
    def test_redaction_and_restart_boundary(self):
        with tempfile.TemporaryDirectory() as root:
            store=diagnostics.MonitorStorage(root,8180)
            now=time.time()
            state={'at':now,'instance_port':8180,'pid':123,'lifecycle':'123:1', 'counts':{},
                'resource_summary':{'fd_total':500},'http_summary':{'totals':{'opened':450,'closed':0}},
                'http':{'connections':[{'authenticated_user_ids':['private-id'], 'authenticated_usernames':['private-user'],
                    'remote_address':'203.0.113.20','identity_confidence':'observed_single','connection_state':'idle_http'}],
                    'summary':{'idle_http':450,'observed_connections':450,'totals':{'opened':450,'closed':0}},'routes':{},'user_routes':{}}}
            store.write(state,[])
            before=diagnostics.record(root,[8180],user='private-user')
            serialized=json.dumps(before)
            for secret in ('private-user','private-id','203.0.113.20'):
                self.assertNotIn(secret,serialized)
            self.assertEqual(before['instances'][0]['selected_associations'],1)
            after=json.loads(json.dumps(before))
            after['instances'][0]['resource_summary']['fd_total']=600
            self.assertEqual(diagnostics.compare(before,after)['comparison'][0]['fd_delta'],100)
            after['instances'][0]['lifecycle']='124:2'
            self.assertIsNone(diagnostics.compare(before,after)['comparison'][0]['fd_delta'])

    def test_legacy_missing_http_is_unknown(self):
        with tempfile.TemporaryDirectory() as root:
            diagnostics.MonitorStorage(root,8180).write({'at':time.time(),'instance_port':8180,'lifecycle':'1:1'},[])
            data=diagnostics.record(root,[8180])
            self.assertIsNone(data['instances'][0]['selected_associations'])
            self.assertIsNone(diagnostics.compare(data,data)['comparison'][0]['observed_http_opened'])

    def test_regular_snapshot_prunes_old_diagnostics_without_new_incident(self):
        with tempfile.TemporaryDirectory() as root:
            store=diagnostics.MonitorStorage(root,8180)
            old=time.time()-8*86400
            path=Path(root)/'http-diagnostic-8180-old.json'
            path.write_text('{}');os.utime(path,(old,old))
            index=Path(root)/'http-incidents-8180.json'
            index.write_text(json.dumps([{'at':old}]))
            store.write({'at':time.time(),'instance_port':8180,'lifecycle':'1:1'},[])
            self.assertFalse(path.exists())
            self.assertEqual(json.loads(index.read_text()),[])

    def test_diagnostic_writes_and_periodic_pruning_can_overlap(self):
        with tempfile.TemporaryDirectory() as root:
            store=diagnostics.MonitorStorage(root,8180)
            now=time.time()
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures=[]
                for number in range(30):
                    futures.append(workers.submit(store.diagnostic,{'at':now+number,'diagnostic_only':True}))
                    futures.append(workers.submit(store.prune_diagnostics))
                for future in futures:future.result(timeout=10)
            records=json.loads((Path(root)/'http-incidents-8180.json').read_text())
            self.assertEqual(len(records),8)
            self.assertEqual(len(list(Path(root).glob('http-diagnostic-*.json'))),8)
            self.assertEqual(list(Path(root).glob('*.tmp')),[])


if __name__=='__main__':unittest.main()
