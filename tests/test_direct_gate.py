import importlib.util
import sys
import types
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def load(name):
    pkg = sys.modules.setdefault('gate_tests', types.ModuleType('gate_tests'))
    pkg.__path__ = [str(Path(__file__).parents[1]/'utils')]
    spec = importlib.util.spec_from_file_location('gate_tests.'+name, Path(__file__).parents[1]/'utils'/f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate, leases = load('direct_gate'), load('port_leases')


class SharedGate(unittest.TestCase):
    def test_recent_writer_and_wal(self):
        import json
        import struct
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root/'lease.db'
            db.touch()
            (root/'lease.db-wal').write_bytes(b'x')
            head = bytearray(48)
            struct.pack_into('=I', head, 0, 3007000)
            head[12] = 1
            struct.pack_into('=I', head, 16, 12)
            (root/'lease.db-shm').write_bytes(head*2 + struct.pack('=I', 8))
            for port, at in [(8182, 80), (8195, 99)]:
                name = 'agent-sqlite' if port == 8195 else 'worker-8182'
                (root/(name+'.json')).write_text(json.dumps(dict(port=port, at=at, sqlite={},
                    sqlite_active=[dict(operation='agent_tasks.claim', phase='waiting', elapsed_ms=1111)])))
            report = gate.diag.writer_report(root, 100, dict(leases=db, agent=root/'missing'))
            self.assertEqual(report['ports'], [8195])
            self.assertEqual(report['active'][0]['ms'], 1111)
            self.assertEqual(report['files'][0]['pending'], 4)
            self.assertIsNone(report['files'][1]['size'])

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.now = 10000
        self.store = leases.PortLeases(Path(root.name)/'lease.db', clock=lambda: self.now)
        self.store.initialize()
        self.gates = [gate.ResourceGate(self.store, None, root.name) for _ in range(8)]
        self.g = self.gates[0]
        self.g.initialize()
        for g in self.gates:
            g.metrics = dict(cpu=1, memory=20, free=300, reserved=10, load=1, busy=5, psi=1, queued=0, running=0, idle=8, at=self.now)
            g.queue = lambda: dict(queued=0, idle=8, running=0, reserved=0)
        from unittest.mock import patch
        disk = patch.object(gate.shutil, 'disk_usage', return_value=type('Disk', (), {'free':300*gate.GIB}))
        disk.start()
        self.addCleanup(disk.stop)

    def test_direct_permissions_and_shared_queue(self):
        from test_scheduler_store import SchedulerStore, queue_item
        scheduler = SchedulerStore(str(self.g.root/'jobs.db'))
        scheduler.resource_gate = self.g
        self.g.scheduler = scheduler
        self.g.configure('admin','a',dict(upload=0,download=0,query=0,prompt=0))
        for kind in ('upload','download','history','poll','prompt'):
            self.assertEqual(self.g.admit('a',kind)['error'],'api_permission_denied')
        for owner in 'abc':
            self.g.configure('admin',owner,dict(prompt=1))
        self.assertIn('key',self.g.admit('a','prompt'))
        self.assertEqual(self.g.admit('a','task')['error'],'api_task_rate_limited')
        def enqueue(owner, pid):
            try:
                scheduler.enqueue(queue_item(1,pid),owner,8180,request_source='api',direct_owner=owner)
            except gate.PromptDenied as e:
                return str(e)
            return 'ok'
        self.assertEqual(enqueue('a','first'),'ok')
        self.assertEqual(enqueue('a','extra'),'api_user_queue_full')
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda o: enqueue(o,o), 'bc'))
        self.assertCountEqual(results,['ok','api_global_queue_full'])
        self.assertIsNone(scheduler.get_job('extra'))
        self.g.configure('admin','a',dict(prompt=0))
        self.assertEqual(enqueue('a','revoked'),'api_permission_denied')
        self.g.metrics['busy']=30
        self.assertEqual(enqueue('c','busy'),'api_disk_io_busy')
        self.g.metrics['busy']=1
        scheduler.enqueue(queue_item(3,'web'),'web',8180,request_source='web')
        self.assertEqual(scheduler.claim(8180,1)[1],'web')

    def test_race(self):
        self.g.configure('admin','',{'isolate':1, 'ram':4})
        with ThreadPoolExecutor(8) as threads:
            result = list(threads.map(lambda i: self.gates[i].admit(str(i), 'upload'), range(8)))
        self.assertEqual(sum('key' in r for r in result), 1)
        self.assertEqual(sum(r.get('error') == 'api_global_upload_busy' for r in result), 7)
        self.g.finish(next(r['key'] for r in result if 'key' in r), 100)
        for user in ('a','b'):
            self.g.finish(self.g.admit(user, 'upload')['key'], 0)
        self.assertEqual(self.g.admit('c','upload')['error'], 'api_global_rate_limited')
        self.assertEqual(self.g.admit('a','upload')['delay'], 60)

    def test_web_pressure_and_fail_closed(self):
        self.g.configure('admin','',dict(web_uploads=1))
        key = self.g.web('web')
        self.assertEqual(self.g.admit('a','upload')['error'], 'api_web_priority')
        self.g.finish(key, 0)
        for field, value, expected in [('queued',3,'web_queue_active'),('running',6,'web_priority'),('idle',3,'web_capacity_reserved'),('reserved',201,'disk_space_low')]:
            self.g.queue = lambda: {**self.gates[1].queue(), field:value}
            self.assertEqual(self.g.admit('a','upload')['error'], 'api_'+expected)
        self.g.metrics = {}
        self.assertEqual(self.g.admit('a','download')['error'], gate.UNAVAILABLE)
        self.assertIn('key', self.g.admit('a','poll'))
        for field, value, code in [('cpu',50,'cpu_busy'),('memory',12,'memory_low'),('busy',50,'disk_io_busy'),('psi',12,'disk_io_busy'),('load',8,'system_overloaded')]:
            self.assertEqual(gate.pressure({**self.gates[1].metrics,field:value},gate.DEFAULT), 'api_'+code)

    def test_admin_and_cooldown(self):
        self.g.configure('admin','a',{'enabled':0})
        self.assertEqual(self.g.admit('a','upload')['error'], 'api_user_disabled')
        self.g.configure('admin','a',{'enabled':1})
        self.g.admit('a','poll')
        for _ in range(5):
            r = self.g.admit('a','poll')
        self.assertEqual(r['error'],'api_user_cooldown')
        self.g.configure('admin','a',{},True)
        self.assertIn('key', self.g.admit('a','download'))
        self.assertEqual(self.g.admit('a','download')['error'],'api_user_download_limited')
        self.assertIn('key', self.g.admit('b','download'))
        self.assertEqual(self.g.admit('c','download')['error'],'api_global_download_busy')
        with self.assertRaises(ValueError):
            self.g.configure('admin','',{'daily_bytes':1})

    def test_web_arrives_during_upload(self):
        request = self.g.admit('alice','upload')
        self.assertIsNone(self.g.recheck('alice'))
        for i in range(4):
            self.gates[i].port = 8180+i
            self.gates[i].web('bob')
        self.assertIsNone(self.g.recheck('alice'))
        self.assertFalse(self.g.overview()['warning'])
        key = self.gates[1].web('bob')
        view = self.g.overview()
        self.assertIn('5 个 ≥ 5 个',view['warning'])
        self.assertIn(['web_uploads',5,5],view['hits'])
        self.assertEqual(self.g.recheck('alice'),'api_web_priority')
        self.gates[1].finish(key,0)
        self.g.finish(request['key'],100)
        self.assertEqual(self.g.overview()['stats'][0]['bytes'],100)
        self.g.metrics['at'] -= 8
        self.assertEqual(self.g.recheck('alice'),gate.UNAVAILABLE)

    def test_long_download_renewal(self):
        key = self.g.admit('alice','download')['key']
        self.now += 100
        self.assertEqual(self.gates[1].renew(key),1)
        self.now += 100
        self.g.metrics['at'] = self.now
        self.assertEqual(self.g.admit('alice','download')['error'],'api_user_download_limited')
        self.g.finish(key,100)
        self.assertFalse(self.g.renew(key))

    def test_io_ceiling_and_legacy_settings(self):
        with self.store.connect(True) as db:
            db.execute('INSERT INTO direct_settings VALUES(?,?)', ('', '{"busy":85}'))
            self.assertEqual(self.g.settings(db)['busy'],30)
        self.assertEqual(self.g.overview()['fields']['busy'][:3],(30,5,30))
        with self.assertRaises(ValueError):
            self.g.configure('admin','',{'busy':31})
        for busy,expected in [(29.99,None),(30,gate.IO_BUSY),(30.01,gate.IO_BUSY)]:
            self.assertEqual(gate.pressure({**self.g.metrics,'busy':busy},{**gate.DEFAULT,'busy':85}),expected)
        self.g.configure('admin','',{'busy':15})
        self.g.metrics['busy']=15
        self.assertEqual(self.g.admit('alice','download')['error'],gate.IO_BUSY)

    def test_shared_io_stop_and_continuous_recovery(self):
        c = {**gate.DEFAULT,'recover':60}
        self.assertEqual(self.g.observe_io(60,c,self.now),gate.IO_BUSY)
        for other in self.gates:
            for kind in ('upload','download','history','task'):
                self.assertEqual(other.admit('alice',kind)['error'],gate.IO_BUSY)
        self.assertIn('key', self.g.admit('alice','poll'))
        for second in range(1,62):
            busy = 20 if second == 58 else 19
            self.assertIsNotNone(self.g.observe_io(busy,c,self.now+second))
        # A monitoring gap resets the timer even after a long wall-clock wait.
        for second in range(100,160):
            self.assertEqual(self.gates[1].observe_io(19,c,self.now+second),gate.RECOVERING)
        self.assertIsNone(self.g.observe_io(19,c,self.now+160))
        self.assertIn('key',self.gates[2].admit('bob','upload'))

    def test_configurable_io_recovery(self):
        for seconds in (1,20,35):
            self.g.configure('admin','',{'recover':seconds})
            with self.store.connect() as db:
                c=self.g.settings(db)
            self.assertEqual(self.g.observe_io(60,c,self.now),gate.IO_BUSY)
            for t in range(1,seconds+1):
                self.assertEqual(self.g.observe_io(19,c,self.now+t),gate.RECOVERING)
            self.assertIsNone(self.g.observe_io(19,c,self.now+seconds+1))
            self.now+=100

    def test_shared_queue_and_sample_thresholds(self):
        other = self.gates[1]
        self.g.configure('admin', '', {'queued':1})
        other.queue = lambda: dict(queued=1, idle=8, running=0, reserved=0)
        other.metrics['queued'] = 1
        self.assertEqual(other.recheck('a'), 'api_web_queue_active')
        self.g.configure('admin', '', {'queued': 2, 'sample_ttl': 6})
        self.now += 5
        self.assertIsNone(other.recheck('a'))
        self.assertFalse(other.overview()['warning'])
        self.now += 1
        self.assertEqual(other.admit('a','download')['error'], gate.UNAVAILABLE)
        self.assertEqual(other.overview()['warning'],gate.ERRORS[gate.UNAVAILABLE][1])
        for k,v in [('queued',0),('queued',129),('sample_ttl',1),('sample_ttl',31),('sample_ttl',True)]:
            with self.assertRaises(ValueError):
                self.g.configure('admin','',{k:v})

    def elected_io(self, instance, busy, config, now):
        with instance.store.connect() as db:
            row = instance.io_row(db)
        return instance.sampled_io(busy, config, now, row)

    def test_cpu_delay_live_admission_and_evidence(self):
        c = gate.DEFAULT
        for t,v,expected in [(1,40,None),(2,54,None),(3,25,None),(4,40,None),(5,40,None),
                             (6,40,'api_cpu_busy'),(7,20,None),(8,65,'api_cpu_busy')]:
            m = dict(self.g.metrics,at=10000+t,cpu=v)
            self.g.cpu_window(m,c)
            self.g.metrics=m
            self.now=m['at']
            self.assertEqual(gate.pressure(m,c),expected)
            self.assertEqual(self.g.check(c,'probe',[]),expected)
            self.assertEqual(bool(self.g.overview()['warning']),bool(expected))
            self.assertEqual(bool(gate.diag.conditions(m,c,self.now)),bool(expected))
        m = dict(m,at=self.now+4,cpu=44)
        self.g.cpu_window(m,c)
        self.assertEqual(m['cpu_elapsed'],0)
        self.assertEqual(gate.pressure(dict(m,psi=12),c),gate.IO_BUSY)
        self.assertEqual(gate.pressure(dict(m,memory=12),c),'api_memory_low')
        self.assertEqual(gate.pressure(dict(m,free=110),c),'api_disk_space_low')
        self.assertEqual(gate.pressure(dict(m,load=8),c),'api_system_overloaded')

    def test_io_trigger_windows(self):
        c = gate.DEFAULT
        for samples, expected in [([30, 30, 30], [False, False, True]),
                                  ([60, 84.99], [False, True]),
                                  ([85], [True]),
                                  ([60, 5, 60], [False, False, False]),
                                  ([60, 35, 60], [False, False, True]),
                                  ([29, 31, 29, 31], [False] * 4)]:
            window = None
            for busy, trip in zip(samples, expected):
                window = gate.io_window(window, busy, 1, c)
                self.assertEqual(gate.io_triggered(dict(busy=busy, io_window=window), c), trip)

    def test_io_trigger_uses_measured_time_and_fails_closed(self):
        c = gate.DEFAULT
        window = gate.io_window(None, 40, 2.9, c)
        m = dict(busy=40, io_window=window)
        self.assertFalse(gate.io_triggered(m, c))
        self.assertTrue(gate.io_triggered(m, dict(c, busy=25)))
        self.assertTrue(gate.io_triggered(m, dict(c, io_seconds=2)))
        self.assertTrue(gate.io_triggered(dict(busy=40), c))
        for gap in (0, -1, c['sample_ttl']):
            self.assertIsNone(gate.io_window(window, 40, gap, c))
        m['io_window'] = gate.io_window(window, 40, .11, c)
        self.assertTrue(gate.io_triggered(m, c))

    def test_filtered_samples_reach_admission_and_shared_stop(self):
        c = dict(gate.DEFAULT, recover=2)
        g = self.g
        window = None
        for busy, expected in [(35, None), (5, None), (30, None), (30, None), (30, gate.IO_BUSY),
                               (24, gate.IO_BUSY), (10, gate.RECOVERING), (10, gate.RECOVERING), (10, None),
                               (60, None), (60, gate.IO_BUSY)]:
            self.now += 1
            window = gate.io_window(window, busy, 1, c)
            g.metrics.update(at=self.now, busy=busy, io_window=window)
            with g.store.connect() as db:
                row = g.io_row(db)
            g.io_blocked = g.sampled_io(busy, c, self.now, row, window)
            self.assertEqual(g.io_blocked, expected)
            self.assertEqual(g.transfer_stop(c), expected)
            self.assertEqual(g.check(c, 'prompt', []), expected)
            with g.store.connect() as db:
                self.assertEqual(bool(self.gates[1].shared_io(db)), bool(expected))
            if busy == 30 and expected:
                self.assertEqual(g.io_tier, 'sustained')
        self.assertEqual(g.io_tier, 'critical')

    def test_psi_immediate_during_io_window_and_poll_available(self):
        c = gate.DEFAULT
        g = self.g
        w = gate.io_window(None, 65, 1, c)
        g.metrics.update(busy=65, io_window=w)
        self.assertIsNone(g.transfer_stop())
        self.assertIsNone(gate.pressure(g.metrics, c))
        self.assertIn('key', g.admit('a', 'upload'))
        g.metrics['psi'] = c['psi']
        self.assertEqual(g.transfer_stop(), gate.IO_BUSY)
        self.assertEqual(g.admit('b', 'upload')['error'], gate.IO_BUSY)
        self.assertIn('key', g.admit('b', 'poll'))

    def test_io_observation_in_live_snapshot(self):
        from unittest.mock import patch, Mock
        g = self.g
        g.warmed = True
        g.sampler_pid = 123
        g.queue = lambda sample: dict(queued=0, idle=8, running=0, reserved=0)
        g.previous = (10, 0)
        g.telemetry = Mock()
        g.telemetry.report.return_value = dict(process_at=self.now, top=[])
        with (patch.object(gate.sys, 'platform', 'linux'), patch.object(gate, 'device', return_value='sda'),
              patch.object(gate.Path, 'read_text', return_value='some avg10=1.00'),
              patch.object(gate.psutil, 'disk_io_counters') as counters,
              patch.object(gate.time, 'monotonic') as clock):
            for i in (1, 2, 3):
                self.now += 1
                clock.return_value = 10 + i
                counters.return_value = {'sda': Mock(busy_time=i * 400)}
                g.sample()
                hits = gate.diag.conditions(g.metrics, g.config, self.now)
                self.assertEqual(g.metrics['io_window']['observing'], i < 3)
                self.assertEqual(any(k == 'busy' for k, *_ in hits), i == 3)
                self.assertEqual(g.transfer_stop(), gate.IO_BUSY if i == 3 else None)

    def test_io_short_sustained_critical_and_gap(self):
        c=gate.DEFAULT
        for hot,tier,duration in [([30],'short',2),([30,31],'short',2),([30]*3,'sustained',20),([60],'critical',20)]:
            def step(value,seconds=1):
                self.now+=seconds
                return self.elected_io(self.g,value,c,self.now)
            self.assertIsNone(step(1))
            for value in hot:
                self.assertEqual(step(value),gate.IO_BUSY)
                self.assertEqual(self.gates[2].admit('bob','upload')['error'],gate.IO_BUSY)
            self.assertEqual(self.g.io_tier,tier)
            line = 25 if tier == 'short' else 20
            self.assertEqual(step(line-.01),gate.RECOVERING)
            self.assertEqual(step(line),gate.IO_BUSY)
            snapshot = self.g.trips.capture(dict(at=self.now,busy=line,io_tier=tier),c,gate.IO_BUSY,None,{})['disk']
            self.assertEqual((snapshot['target'],snapshot['required']), (line,duration))
            for _ in range(duration):
                self.assertEqual(step(line-.01),gate.RECOVERING)
                self.assertEqual(self.g.io_tier,tier)
            self.assertIsNone(step(line-.01))
        self.assertEqual(step(31),gate.IO_BUSY)
        self.assertEqual(step(4,4),gate.RECOVERING)
        self.assertEqual(self.g.io_tier,'uncertain')

    def test_production_io_recovery(self):
        c = dict(gate.DEFAULT, recover=5)
        self.assertEqual(gate.diag.io_line(dict(c,busy=15),'short'),14)
        for t, value in enumerate([30, 24, 30, 24, 24, 24, 60, 24, 20, 19, 19, 19, 19, 19, 19]):
            expected = None if t in (5,14) else gate.IO_BUSY if t in (0,2,6,7,8) else gate.RECOVERING
            self.assertEqual(self.elected_io(self.g,value,c,self.now+t),expected,t)

    def test_configurable_tiers(self):
        self.g.configure('admin','',dict(cpu_seconds=2,cpu_critical=55,io_seconds=2,
                                         io_critical=45,io_resume=11,short_resume=12,short_recover=2))
        with self.store.connect() as db:
            c=self.g.settings(db)
        m=dict(self.g.metrics,cpu=55,cpu_limit=c['cpu'],cpu_elapsed=1)
        self.assertEqual(gate.pressure(m,c),'api_cpu_busy')
        self.assertIsNone(gate.pressure(dict(m,cpu=40),c))
        self.assertEqual(gate.pressure(dict(m,cpu=40,cpu_elapsed=2),c),'api_cpu_busy')
        for t,(v,want) in enumerate([(31,gate.IO_BUSY),(12,gate.IO_BUSY),(11,gate.RECOVERING),
                                     (11,gate.RECOVERING),(11,None),(45,gate.IO_BUSY)]):
            self.assertEqual(self.g.observe_io(v,c,self.now+t),want)
        self.assertEqual(self.g.io_tier,'critical')
        self.assertEqual(gate.diag.io_line(dict(c,busy=10)),7)
        for key in ('cpu_seconds','cpu_critical','io_seconds','io_critical','io_resume','short_resume','short_recover'):
            with self.assertRaises(ValueError):
                self.g.configure('admin','',{key:gate.FIELDS[key][2]+1})

    def test_elected_sampler_only_writes_trip_and_release(self):
        from unittest.mock import patch
        self.g.sampler_pid = 123
        c = gate.DEFAULT
        self.assertEqual(c['recover'],20)
        with patch.object(self.store, 'connect', wraps=self.store.connect) as connect:
            for t in range(10):
                self.assertEqual(self.elected_io(self.g, 30, c, self.now+t), gate.IO_BUSY)
            for t in range(10,30):
                self.assertEqual(self.elected_io(self.g, 19, c, self.now+t), gate.RECOVERING)
            self.assertIsNone(self.elected_io(self.g, 19, c, self.now+30))
            self.assertEqual(sum(call.args == (True,) for call in connect.call_args_list), 2)

    def test_elected_recovery_gap_and_handover(self):
        c = {**gate.DEFAULT,'recover':60}
        old, new = self.gates[:2]
        old.sampler_pid, new.sampler_pid = 12, 13
        self.elected_io(old, 60, c, self.now)
        for t in range(1,61):
            self.assertEqual(self.elected_io(old, 5, c, self.now+t), gate.RECOVERING)
        for t in range(61,121):
            self.assertEqual(self.elected_io(new, 5, c, self.now+t), gate.RECOVERING)
        self.assertEqual(self.elected_io(new, 5, c, self.now+124), gate.RECOVERING)
        self.assertEqual(self.elected_io(new, 20, c, self.now+125), gate.IO_BUSY)
        self.assertEqual(self.gates[2].admit('a','upload')['error'], gate.IO_BUSY)
        for t in range(126,186):
            self.assertEqual(self.elected_io(new, 5, c, self.now+t), gate.RECOVERING)
        self.assertIsNone(self.elected_io(new, 5, c, self.now+186))

    def test_busy_writer_cannot_hide_trip(self):
        import sqlite3
        from unittest.mock import patch
        self.g.sampler_pid = 123
        connect = self.store.connect
        def contested(write=False):
            if write:
                raise sqlite3.OperationalError('database is locked')
            return connect()
        with patch.object(self.store, 'connect', contested), self.assertRaises(sqlite3.OperationalError):
            self.elected_io(self.g, 31, gate.DEFAULT, self.now)
        self.assertEqual(self.elected_io(self.g, 1, gate.DEFAULT, self.now+1), gate.RECOVERING)
        self.assertEqual(self.gates[1].admit('a','download')['error'], gate.IO_BUSY)

    @unittest.skipUnless(gate.sys.platform == 'linux', 'Linux flock')
    def test_election_snapshot_stale_and_failover(self):
        from unittest.mock import Mock
        monitors = [gate.SharedSampler(g, self.store.path.parent) for g in self.gates]
        metrics = self.g.metrics.copy()
        def sample():
            self.g.metrics = metrics.copy()
        for m in monitors:
            self.addCleanup(m.close)
            m.gate.sample = Mock(side_effect=sample)
        for m in monitors:
            m.tick()
        self.assertEqual(sum(m.gate.sample.call_count for m in monitors), 1)
        for m in monitors:
            self.assertEqual(m.gate.metrics, metrics)
        self.now += 4
        monitors[1].tick()
        self.assertEqual(self.gates[1].transfer_stop(), gate.UNAVAILABLE)
        self.g.sample.side_effect = OSError('sample failed')
        with self.assertRaises(OSError):
            monitors[0].tick()
        monitors[2].tick()
        self.assertFalse(self.gates[2].metrics)
        monitors[0].close()
        monitors[1].tick()
        self.assertTrue(monitors[1].leader)
        self.assertEqual(monitors[1].gate.sample.call_count, 1)

    @unittest.skipUnless(gate.sys.platform == 'linux', 'Linux flock')
    def test_process_exit_releases_sampler_lock(self):
        import multiprocessing
        ctx = multiprocessing.get_context('fork')
        ready, finish = ctx.Event(), ctx.Event()
        def leader():
            sampler = gate.SharedSampler(self.g, self.store.path.parent)
            if sampler.elect():
                ready.set()
            finish.wait(5)
            gate.os._exit(0)  # Crash without explicit sampler cleanup.
        child = ctx.Process(target=leader)
        child.start()
        follower = gate.SharedSampler(self.gates[1], self.store.path.parent)
        self.addCleanup(follower.close)
        try:
            self.assertTrue(ready.wait(3))
            self.assertFalse(follower.elect())
        finally:
            finish.set()
            child.join(6)
        self.assertEqual(child.exitcode, 0)
        self.assertTrue(follower.elect())

    def test_minute_keeps_first_latest_and_peaks(self):
        for busy,psi in [(80,4),(90,9),(31,13)]:
            self.g.metrics.update(busy=busy, psi=psi, at=self.now)
            self.g.admit('u','download',{'port':8180,'route':'GET /view'})
            self.now+=1
        row=self.g.overview()['denials'][0]
        info=row['metrics']['diagnosis']
        self.assertEqual((row['count'],row['metrics']['busy'],info['first']['metrics']['busy'],info['peak']['busy']),(3,31,80,90))
        self.assertEqual(info['hits'],[['busy',31,30],['psi',13,12]])
        self.assertEqual(info['port'],8180)
        self.assertNotIn('diagnosis',info['first']['metrics'])
        self.g.metrics={}
        self.g.admit('u','download')
        self.assertTrue(self.g.overview()['denials'][0]['metrics']['diagnosis']['missing'])

    def test_recovery_explains_reset_without_mutating_old_sample(self):
        m={**self.g.metrics,'busy':97,'psi':12}
        self.g.resource_recovery(m,gate.DEFAULT)
        one=self.g.trips.capture(m,gate.DEFAULT,gate.IO_BUSY,None,self.g.recovery)
        m.update(at=self.now+1,busy=23,psi=1)
        self.g.resource_recovery(m,gate.DEFAULT)
        two=self.g.trips.capture(m,gate.DEFAULT,gate.IO_BUSY,None,self.g.recovery)
        self.assertEqual(one['disk']['reset'],self.now)
        self.assertEqual(two['disk']['reset'],self.now+1)
        self.assertEqual(two['disk']['trigger'],97)
        self.assertEqual(two['disk']['target'],20)
        self.assertEqual(two['disk']['required'],20)
        self.assertEqual(two['resources']['psi']['hits'][0][0],'psi')

    def test_psi_pause_and_strict_resume(self):
        g = self.g
        c = dict(gate.DEFAULT, recover=5)
        def sample(t, psi):
            m = dict(g.metrics, at=self.now+t, psi=psi)
            result = g.resource_recovery(m, c)
            g.metrics = m
            return result
        self.assertIsNone(sample(0, 11.99))
        self.assertEqual(sample(1, 12), gate.IO_BUSY)
        self.assertEqual(g.recovery['psi']['target'], 9)
        self.assertEqual(sample(2, 8.99), gate.RECOVERING)
        self.assertEqual(sample(3, 9), gate.RECOVERING)
        self.assertIsNone(g.recovery['psi']['since'])
        for t in range(4, 9):
            self.assertEqual(sample(t, 8.99), gate.RECOVERING)
        self.assertIsNone(sample(9, 8.99))

    def test_resource_timers_are_independent(self):
        g = self.g
        c = dict(gate.DEFAULT, cpu=50, recover=10)
        def sample(t, **values):
            m = dict(g.metrics, **values)
            m['at'] = self.now+t
            result = g.resource_recovery(m, c)
            g.metrics = m
            return result
        self.assertEqual(sample(0, cpu=52), 'api_cpu_busy')
        for t in range(1, 12):
            sample(t, cpu=35, busy=88, psi=12 if t==5 else 9)
        self.assertEqual(set(g.recovery), {'psi'})
        for t in range(12, 22):
            self.assertEqual(sample(t, cpu=45, psi=2, busy=25), gate.RECOVERING)
        self.assertIsNone(sample(22))
        self.assertEqual(sample(23, load=10), 'api_system_overloaded')
        sample(24, load=1)
        self.assertEqual(sample(35), gate.RECOVERING)
        self.assertEqual(g.recovery['load']['since'], self.now+35)

    def test_disk_statistics_reset_and_rollover(self):
        def disk(count):
            return types.SimpleNamespace(read_count=count,write_count=0,read_time=count*3,
                write_time=0,read_bytes=count*2**20,write_bytes=0)
        stats=gate.diag.disk_rates(disk(1),disk(5),2)
        self.assertEqual((stats['read_rate'],stats['read_iops'],stats['read_ms']),(2,2,3))
        self.assertIsNone(stats['write_ms'])
        self.assertEqual(gate.diag.disk_rates(disk(5),disk(0),1)['read_rate'],0)
        for second in range(951):
            m=dict(at=second,busy=30 if second%2 else 10,psi=4,cpu=10)
            self.g.telemetry.history(m,gate.DEFAULT)
        self.assertEqual((m['hot60'],m['avg10'],m['peak60']),(30,20,30))
        self.assertEqual(len(self.g.telemetry.trend),90)

    def test_lock_health_is_accounted_without_another_transaction(self):
        import sqlite3
        with self.store.connect(True):
            with self.assertRaises(sqlite3.OperationalError):
                with self.store.connect(True):
                    pass
        self.assertEqual(self.store.lock_stats['locked'],1)
        self.assertGreater(self.store.lock_stats['max_ms'],100)

    def test_worker_write_attribution(self):
        import sqlite3
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE scheduler_workers(pid,port,active_prompt_id,last_heartbeat);
          CREATE TABLE scheduler_disk_reservations(prompt_id,inflight,write_kind);
          CREATE TABLE scheduler_jobs(prompt_id,owner_id);
          CREATE TABLE scheduler_direct(prompt_id);
          INSERT INTO scheduler_workers VALUES(45,8184,'job',10000);
          INSERT INTO scheduler_jobs VALUES('job','alice');
          INSERT INTO scheduler_disk_reservations VALUES('job',123,'检查点');""")
        task=gate.diag.workers(db,10000)[0]
        self.assertEqual((task['stage'],task['owner'],task['inflight']),('检查点','alice',123))
        self.assertEqual(gate.diag.workers(db,10070),[])

    def test_optional_web_policy_is_independent_and_shared(self):
        self.g.configure('admin','',{'enabled':0})
        self.g.observe_io(98,gate.DEFAULT,self.now)
        for g in self.gates:
            key=g.web('normal')
            self.assertIsInstance(key,str)
            g.finish(key,0)
        self.g.configure('admin','limited',{'web_max':2})
        with ThreadPoolExecutor(8) as pool:
            result=list(pool.map(lambda g:g.web('limited'),self.gates))
        self.assertEqual(result.count(60),6)
        usage={row['owner']:row for row in self.g.overview()['web_usage']}
        self.assertEqual(usage['limited']['active'],2)
        self.assertEqual(usage['normal']['recent'],8)
        self.assertEqual(usage['normal']['active'],0)
        self.now+=60
        self.assertIsInstance(self.g.web('limited'),str)
        self.assertEqual(self.g.overview()['denials'],[])

    def test_port_sources_and_worker_origin_are_separate(self):
        import json
        port=self.g.sources
        port.observe(self.now,'a','web','prompt','p')
        port.observe(self.now,'b','api','upload')
        workers=[dict(port=8186,owner='a',task='p'),dict(port=8187,owner='z',task='q',direct=True)]
        report={'workers':workers}
        folder=self.store.path.parent
        (folder/'health-8180.json').write_text(json.dumps(dict(port=8180,pid=12,at=self.now,sources=port.snapshot(self.now,workers))))
        view=gate.diag.instance_sources(folder,report,self.now)
        self.assertEqual(view['ports'][8180]['counts'],{'web':1,'api':1})
        self.assertEqual(view['tasks'],{'p':{'channel':'web','port':8180},'q':{'channel':'api'}})
        self.assertFalse(gate.diag.instance_sources(folder,report,self.now+15)['ports'])
        self.assertFalse(port.snapshot(self.now+60,workers)['recent'])
