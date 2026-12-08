import json
from pathlib import Path
import tempfile
import time
import unittest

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


if __name__=='__main__':unittest.main()
