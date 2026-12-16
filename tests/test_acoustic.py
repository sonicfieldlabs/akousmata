import json
import threading
from types import SimpleNamespace
import numpy as np
import pytest
import soundfile as sf
from akousma.model_ecology import embedding
from akousmata_app.acoustic.index import Index
from akousmata_app.acoustic.service import Service
from akousmata_app.acoustic.catalog import allowed
from akousmata_app.acoustic.runtime import digest

SPACE=dict(model='test',revision='a'*40,preprocessing_sha256='b'*64,dimensions=3,pooling='projected',metric='cosine')

def segment(source,start=0,end=1,space=None,vector=None):
    return dict(embedding=dict(space=space or SPACE,vector=vector or [1.,0.,0.]),receipt=dict(source_sha256=source,start_seconds=start,end_seconds=end),deployment_id='test')

def asset(name='one',source='c'*64,generated=False):
    return dict(id=name,sha256=source,title=name,kind='library',library_key=name,generated=generated,parents=[])

def test_index_reuse_space_isolation_and_deleted_restricted_assets(tmp_path):
    index=Index(tmp_path);space=embedding(segment('c'*64)['embedding'])[0];a=asset();b=asset('copy')
    index.save_asset('one',space,a['sha256'],[segment(a['sha256'])])
    index.save_asset('copy',space,a['sha256'],[segment(a['sha256'])])
    assert index.cached(space,a['sha256'],0,1)
    result=index.search(segment(a['sha256'])['embedding'],{'one':a,'copy':b})
    assert len(result)==1
    other={**SPACE,'revision':'d'*40}
    assert index.search(dict(space=other,vector=[1.,0.,0.]),{'one':a})==[]
    assert index.search(segment(a['sha256'])['embedding'],{})==[]
    # A query with no visible assets must never destroy a binding.
    assert index.cached(space,a['sha256'],0,1)
    assert not index.prune({},space=space,generation=index.generation())
    from akousmata_app.acoustic.catalog import Inventory
    empty=Inventory()
    empty.complete=True
    empty.revision="fresh"
    assert index.prune(empty,space=space,generation=index.generation())
    assert index.cached(space,a['sha256'],0,1) is None


def test_stale_audio_generated_and_nonfinite_do_not_leak(tmp_path):
    index=Index(tmp_path);a=asset(generated=True);s=segment(a['sha256']);space=embedding(s['embedding'])[0]
    index.save_asset('one',space,a['sha256'],[s])
    assert index.search(s['embedding'],{'one':a})==[]
    assert len(index.search(s['embedding'],{'one':a},include_generated=True))==1
    assert index.search(s['embedding'],{'one':{**a,'sha256':'e'*64}},include_generated=True)==[]
    with pytest.raises(ValueError):index.save_asset('bad',space,a['sha256'],[segment(a['sha256'],vector=[float('nan'),1,0])])
    assert not allowed({'listening':{'oida.listen':{'payload':{'privacy_mode':'incognito'}}}})
    assert not allowed({'extensions':{'akousmata.acoustic':{'excluded':True}}})
    assert not allowed({'provenance':{'consent_status':'revoked'}})
    assert not allowed({'annotations':{'acoustic_excluded':True}})
    assert allowed({'privacy_mode':'private'})


def harness(tmp_path):
    path=tmp_path/'audio.wav';sf.write(path,np.zeros(48000),48000)
    a={**asset(source=digest(path)),'path':str(path)};rows={'one':a};calls=[]
    def encode(items,cancel=lambda:None):
        cancel();calls.append(items)
        return [segment(a['sha256'],x.get('start_seconds',0),x.get('seconds',1)) for x in items]
    runtime=SimpleNamespace(error=None,space=SPACE,space_id=embedding(segment(a['sha256'])['embedding'])[0],encode=encode,status=lambda:dict(available=True))
    service=Service(tmp_path,runtime=runtime,catalog=SimpleNamespace(inventory=lambda:rows))
    return service,a,rows,calls


def test_backfill_is_additive_idempotent_and_rechecks_permission(tmp_path):
    service,a,rows,calls=harness(tmp_path);before=(tmp_path/'audio.wav').read_bytes()
    job=dict(new_segments=0,reused_segments=0)
    service.index_asset(a,lambda:None,job);service.index_asset(a,lambda:None,job)
    assert len(calls)==1 and job==dict(new_segments=1,reused_segments=1)
    assert (tmp_path/'audio.wav').read_bytes()==before
    from akousmata_app.acoustic.catalog import Inventory
    empty=Inventory()
    empty.complete=True
    empty.revision="fresh"
    service.index.prune(empty,space=service.runtime.space_id,generation=service.index.generation())
    calls.clear()
    old=service.runtime.encode
    def revoke(items,cancel):
        value=old(items,cancel);rows.clear();return value
    service.runtime.encode=revoke
    with pytest.raises(ValueError,match='restricted'):service.index_asset(a,lambda:None,job)
    assert not service.index.segments('one',service.runtime.space_id,a['sha256'])


def test_query_cache_and_missing_query_audio(tmp_path):
    service,a,rows,calls=harness(tmp_path);job=dict(new_segments=0,reused_segments=0)
    with pytest.raises(ValueError,match='Index this sound'):service.query(asset_id='one')
    service.index_asset(a,lambda:None,job)
    service.query(text='percussive');service.query(text='percussive')
    assert len(calls)==2
    assert service.query(asset_id='one')['results']==[]  # Never return self-content.
    with pytest.raises(ValueError):service.query(text='x',asset_id='one')


def test_cancel_and_restart_do_not_autorun(tmp_path):
    service,a,rows,calls=harness(tmp_path)
    service.index.save_job(dict(id='old',status='running'))
    again=Service(tmp_path,runtime=service.runtime,catalog=service.catalog)
    assert again.index.jobs()[0]['status']=='interrupted'
    entered=threading.Event()
    def waiting(asset,cancel,job):
        import time
        entered.set()
        while True:cancel();time.sleep(.01)
    service.index_asset=waiting
    job=service.start(['one']);assert entered.wait(2)
    service.cancel(job['id'])
    assert service.job_lock.acquire(timeout=2);service.job_lock.release()
    saved=next(j for j in service.index.jobs() if j['id']==job['id'])
    assert saved['status']=='cancelled'


def test_owner_api_bounds_and_origin(monkeypatch,tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from akousmata_app.acoustic import api
    service,a,rows,calls=harness(tmp_path)
    monkeypatch.setattr(api,'service',lambda:service)
    app=FastAPI();app.include_router(api.router);client=TestClient(app)
    assert client.post('/api/acoustic/query',json={'text':'x'},headers={'Origin':'https://foreign.test'}).status_code==403
    assert client.post('/api/acoustic/backfill',json={'limit':100}).status_code==422
    assert client.post('/api/acoustic/query',json={'asset_id':'../../private'}).status_code==422
    assert client.post('/api/acoustic/query',json={'text':'x','path':'/private'}).status_code==422
    assert client.post('/api/acoustic/query',json={'text':'x','asset_id':'record:one'}).status_code==400
    assert calls==[]


def test_real_subprocess_is_stopped_before_admission_released(tmp_path,monkeypatch):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR",str(tmp_path/"resources"))
    import time
    from akousmata_app.acoustic.runtime import Runtime
    import sys
    script=tmp_path/'worker.py';marker=tmp_path/'started'
    script.write_text('import pathlib,time\npathlib.Path('+repr(str(marker))+').touch()\ntime.sleep(30)\n')
    runtime=Runtime();runtime.error=None;runtime.adapter='clap-local';runtime.entry=dict(manifest=dict(id='fake', measured_peak_memory_mib=64),model=str(tmp_path),worker=str(script),python=sys.executable)
    runtime.registry=SimpleNamespace(require=lambda *a:None);runtime.verify=lambda m:[]
    event=threading.Event();errors=[]
    def cancel():
        if event.is_set():raise InterruptedError('cancelled')
    def execute():
        try:runtime.encode([dict(text='test')],cancel)
        except InterruptedError:errors.append('cancelled')
    thread=threading.Thread(target=execute);thread.start()
    deadline=time.monotonic()+3
    while not marker.exists() and time.monotonic()<deadline:time.sleep(.01)
    assert marker.exists();event.set();thread.join(timeout=3)
    assert not thread.is_alive() and errors==['cancelled'] and not runtime.lock.locked()


def test_catalog_exact_aliases_and_restriction_apply_to_duplicate_audio(tmp_path,monkeypatch):
    from akousmata_app.acoustic import catalog as module
    import sqlite3
    audio=tmp_path/'audio.wav';sf.write(audio,np.zeros(48000),48000)
    sha=digest(audio)
    record=dict(akousma_id='memory',audio=dict(content_hash='sha256:'+sha),summary='original',created_at='2026-09-10T00:00:00Z')
    db=sqlite3.connect(':memory:');db.execute('CREATE TABLE akousmata(record TEXT)');db.execute('INSERT INTO akousmata VALUES(?)',(json.dumps(record),))
    store=SimpleNamespace(conn=db,close=lambda:None)
    monkeypatch.setattr(module,'open_store',lambda:store);monkeypatch.setattr(module,'store_root',lambda:tmp_path)
    catalog=module.Catalog();key='a'*64
    catalog.germ=lambda path:dict(items=[dict(key=key,title='copy',kind='recording',sound_id='sound')]) if path=='/workspace/library' else dict(path=str(audio))
    try:
        inventory=catalog.inventory();assert set(inventory)=={'record:memory','library:'+key}
        record['annotations']=dict(acoustic_excluded=True)
        db.execute('UPDATE akousmata SET record=?',(json.dumps(record),))
        assert catalog.inventory()=={}
    finally:db.close()


def test_generated_ancestry_survives_recording_and_exact_memory_alias(tmp_path,monkeypatch):
    from akousmata_app.acoustic import catalog as module
    import sqlite3
    files=[]
    for index in range(3):
        path=tmp_path/f'{index}.wav';sf.write(path,np.full(4800,.1*index),48000);files.append(path)
    record=dict(akousma_id='review',audio=dict(content_hash='sha256:'+digest(files[2])),summary='review',created_at='2026-09-10T00:00:00Z')
    db=sqlite3.connect(':memory:');db.execute('CREATE TABLE akousmata(record TEXT)');db.execute('INSERT INTO akousmata VALUES(?)',(json.dumps(record),))
    monkeypatch.setattr(module,'open_store',lambda:SimpleNamespace(conn=db,close=lambda:None));monkeypatch.setattr(module,'store_root',lambda:tmp_path)
    rows=[dict(key=str(i+1)*64,title='sound',sound_id=f'sound{i}',kind='generated' if i==0 else 'recording',parents=[] if i==0 else [f'sound{i-1}']) for i in range(3)]
    catalog=module.Catalog()
    catalog.germ=lambda path:dict(items=rows) if path=='/workspace/library' else dict(path=str(files[int(path.split('/')[3][0])-1]))
    try:
        inventory=catalog.inventory()
        assert all(row['generated'] for row in inventory.values())
        assert inventory['record:review']['generated']
    finally:db.close()


def test_mock_identity_intervals_filtered_clusters_and_revocation(tmp_path):
    from akousmata_app.acoustic.runtime import MockRuntime
    service, a, rows, _ = harness(tmp_path)
    service.runtime = MockRuntime()
    a["tags"] = ["field"]
    job = dict(new_segments=0, reused_segments=0, interval=[0.25,0.75])
    service.index_asset(a, lambda: None, job)
    service.index_asset(a, lambda: None, job)
    assert (job["new_segments"],job["reused_segments"]) == (1,1)
    response = service.query(text="tone",tags=["field"])
    assert response["results"][0]["segment"]["mock"]
    assert response["space"]["model"] == "mock"
    assert not service.query(text="tone",tags=["excluded"])["results"]
    assert service.query(audio_path=a["path"],start_seconds=0.25,end_seconds=0.75)["query_segments"] == 1
    assert service.cluster(dimensions=3)["points"][0]["coordinates"] == [0.,0.,0.]
    assert not service.cluster(tags=["excluded"])["points"]
    with pytest.raises(ValueError):
        service.query(audio_path=str(tmp_path / "elsewhere.wav"))
    rows.clear()
    assert not service.cluster()["points"]
    assert not service.query(text="tone")["results"]


def test_cached_matrix_invalidates_across_process_connections_and_spaces(tmp_path):
    from akousmata_app.acoustic.index import identity
    first=Index(tmp_path)
    second=Index(tmp_path)
    a,b=asset(),asset("two","e"*64)
    rows={"one":a,"two":b}
    s=segment(a["sha256"])
    first.save_asset("one",identity(SPACE),a["sha256"],[s])
    assert len(first.search(s["embedding"],rows)) == 1
    second.save_asset("two",identity(SPACE),b["sha256"],[segment(b["sha256"])])
    assert len(first.search(s["embedding"],rows)) == 2
    with pytest.raises(ValueError):
        first.search_many([s["embedding"],dict(space={**SPACE,"pooling":"other"},vector=[1,0,0])],rows)


@pytest.mark.parametrize("adapter,width,text", [
    ("clap-local",512,True),("mert-95m",768,False),("muq",1024,False),("muq-mulan",512,True)])
def test_mock_encoders_have_separate_spaces_and_modality_limits(adapter,width,text,tmp_path):
    from akousmata_app.acoustic.runtime import MockRuntime
    runtime = MockRuntime("mock:"+adapter)
    path = tmp_path/"source.wav"
    sf.write(path,np.zeros(1000),1000)
    inputs = [dict(path=path, seconds=1)]
    a, = runtime.encode(inputs)
    assert a == runtime.encode(inputs)[0] and a["receipt"]["mock"]
    assert len(a["embedding"]["vector"]) == width
    assert a["deployment_id"] == "mock:"+adapter
    if text:
        assert runtime.encode([dict(text="fixture")])[0]["receipt"]["mock"]
    else:
        with pytest.raises(ValueError):
            runtime.encode([dict(text="fixture")])


def test_capabilities_do_not_initialize_the_index_or_recover_jobs(tmp_path, monkeypatch):
    from akousmata_app.server import model_ecology_capabilities
    from akousmata_app.acoustic import service

    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    monkeypatch.setattr(service, "Index", lambda *args: pytest.fail("opened the acoustic index"))
    monkeypatch.delenv("AKOUSMATA_CLAP_CONFIG", raising=False)
    response = model_ecology_capabilities()
    assert response["deployments"] == [] and not response["simulated"]
    rows = response["default_encoder_options"]
    assert len(rows) == 4 and not any(row["state"]["available"] for row in rows)
    assert rows[0]["controls"]["operations"] == ["embed_audio", "embed_text"]
    assert rows[1]["controls"]["operations"] == ["embed_audio"]
    monkeypatch.setenv("AKOUSMATA_CLAP_CONFIG", "mock")
    assert model_ecology_capabilities()["simulated"]
    assert not (tmp_path / "leases").exists()


def test_mock_selection_never_reads_deployment_paths(monkeypatch):
    from akousmata_app.acoustic import api, capabilities

    monkeypatch.setattr(capabilities, "signature", lambda path: pytest.fail("path lookup"))
    monkeypatch.setattr(api, "instance", lambda root, runtime: runtime)
    adapter = next(iter(capabilities.ENCODERS))
    for name in ("mock", f"mock:{adapter}"):
        assert api.service(name) is api.service(name)
        assert api.service(name).name == name
    with pytest.raises(ValueError):
        api.service("mock:../invalid")
