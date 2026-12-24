from types import SimpleNamespace

from monitor.storage_rates import StorageRates, pressure


def test_owner_change_pid_reuse_and_sampling_gap():
    sampler = StorageRates()
    workers = [dict(identity_verified=True, pid=2, process_created_at=1, port=8180, prompt_id='a', owner_id='u')]
    def sample(t, start=2):
        processes = {i:dict(ppid=i-1, name='test', create_time=1 if i==2 else start,
                            io_counters=SimpleNamespace(read_bytes=t*12,write_bytes=t*7)) for i in [2,3,5]}
        return {r['pid']:r for r in sampler.rates(t, workers, processes, 5)}
    assert not sample(0)
    data = sample(5)
    assert data[2]['read_bps']==12 and data[3]['write_bps']==7
    assert data[3]['prompt_id']=='a' and data[5]['port'] is None
    workers[0].update(prompt_id='b',owner_id='other')
    assert sample(10)[3]['prompt_id'] is None
    assert 3 not in sample(15, 5)
    assert not sample(39)


def test_psi(tmp_path):
    path = tmp_path/'io'
    assert pressure(path)=={}
    path.write_text('some avg10=41.21 avg60=22.31 avg300=12.55 total=123\n')
    assert pressure(path)['some']==[41.21,22.31,12.55]
