"""Pinned embedding deployments and bounded cancellable subprocess admission."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from akousma.deployments import DeploymentRegistry
from akousma.model_ecology import embedding
from akousma.resource_admission import heavy_lease
from akousma.residency import ResidentPool
from .index import identity


def digest(path):
    with open(path,'rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


# Only reviewed adapters have executable slots. Each revision and preprocessing
# recipe still has its own space identity.
ENCODERS = {
    'clap-local': ('laion/larger_clap_general', 512, 'pytorch_model.bin', True),
    'mert-95m': ('m-a-p/MERT-v1-95M', 768, 'pytorch_model.bin', False),
    'muq': ('OpenMuQ/MuQ-large-msd-iter', 1024, 'model.safetensors', False),
    'muq-mulan': ('OpenMuQ/MuQ-MuLan-large', 512, 'pytorch_model.bin', True),
}


class Runtime:
    def __init__(self, config=None):
        self.config_path = config or os.getenv('AKOUSMATA_CLAP_CONFIG')
        self.entry = None
        self.error = 'CLAP has not been provisioned'
        self.lock = threading.Lock()
        self.residents = ResidentPool("akousmata")
        self.registry = DeploymentRegistry('akousmata')
        for adapter, (_, _, _, text) in ENCODERS.items():
            self.registry.register_adapter(adapter, ['embed_audio', 'embed_text'] if text else ['embed_audio'], verify=self.verify)
        try:
            if self.config_path:
                self.entry=json.loads(Path(self.config_path).read_text())
                manifest = self.entry['manifest']
                self.adapter = manifest['adapter']
                name, dims, self.weights, _ = ENCODERS[self.adapter]
                if manifest['contract'].endswith('/v2') and (
                        manifest['profile']['repo_or_package'] != name or
                        self.entry['space']['model'] != name or
                        manifest['profile']['category'] != 'embedding'):
                    raise ValueError('Incorrect encoder identity')
                self.registry.admit(manifest)
                self.space=self.entry['space']
                parsed=embedding(dict(space=self.space,vector=[1.0]*dims))
                if parsed is None:raise ValueError('Invalid encoder space')
                if self.space['dimensions']!=dims or self.space['model']!=name:
                    raise ValueError('Encoder space does not match adapter')
                if 'profile' in manifest and set(manifest['profile']['modalities'])!={op.removeprefix('embed_') for op in manifest['capabilities']}:
                    raise ValueError('Encoder modalities do not match operations')
                self.space_id=parsed[0]
                self.error=None
        except (OSError,ValueError,KeyError,TypeError,IndexError,AttributeError):
            self.error='Embedding deployment unavailable or unverified'

    def verify(self, manifest):
        try:
            e=self.entry
            if not e or manifest!=e['manifest']:return ['Deployment mismatch']
            for path,sha in e['artifacts'].items():
                if digest(path)!=sha:return ['Artifact changed: '+Path(path).name]
            for path in [e['worker'],str(Path(e['python']).resolve()),e['receipt'],e['lock']]:
                if path not in e['artifacts']:return ['Unverified runtime component']
            versions=json.loads(subprocess.check_output([e['python'],'-IB','-c',
                'import importlib.metadata,json;print(json.dumps({d.metadata["Name"].lower().replace("_","-"):d.version for d in importlib.metadata.distributions()}))'],timeout=10,text=True))
            for line in Path(e['lock']).read_text().splitlines():
                if '==' in line:
                    name,version=line.split('==',1)
                    if versions.get(name.lower().replace('_','-'))!=version:return ['Runtime package changed: '+name]
            model=Path(e['model'])
            companions = e.get('companions', {})
            if self.adapter == 'muq-mulan' and set(companions) != {'muq', 'xlm-roberta-base'}:
                return ['Missing companion encoders']
            for directory in [model, *map(Path, companions.values())]:
                for path in directory.iterdir():
                    if path.is_file() and str(path) not in e['artifacts']:
                        return ['Unverified model file']
            receipt=json.loads(Path(e['receipt']).read_text())
            if receipt['status']!='passed' or receipt['worker_sha256']!=digest(e['worker']):return ['Validation receipt mismatch']
            if receipt['model_sha256']!=digest(model/self.weights):return ['Weights receipt mismatch']
            if 'profile' in manifest and (
                receipt.get('components') != manifest['components'] or
                receipt.get('environment_sha256') != digest(e['lock']) or
                receipt.get('dimensions') != e['space']['dimensions'] or
                receipt.get('max_input_seconds',0) < manifest['max_input_seconds']):
                return ['Validation bounds mismatch']
            if manifest['validation_receipt']!=digest(e['receipt']):return ['Receipt not pinned']
            if manifest['runtime_revision']!=digest(e['worker']):return ['Worker not pinned']
            if manifest['components'][0]['sha256']!=digest(model/self.weights):return ['Manifest weights mismatch']
            if manifest['license_review']!=digest(model/'README.md'):return ['License review mismatch']
            if manifest['measured_peak_memory_mib']<receipt['peak_memory_mib']:return ['Insufficient measured reservation']
            if e['space']['revision']!=manifest['components'][0]['revision']:return ['Encoder revision mismatch']
            recipe = {Path(k).name:v for k,v in e['artifacts'].items() if k.endswith('.json') and Path(k).parent==model}
            recipe.update(worker=digest(e['worker']), environment=digest(e['lock']))
            if 'profile' in manifest:
                recipe['components'] = manifest['components']
            if e['space']['preprocessing_sha256'] != identity(recipe):
                return ['Preprocessing identity mismatch']
        except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):return ['Incomplete deployment']
        return []

    def status(self):
        return dict(available=self.error is None, reason=self.error, model=getattr(self,'space',{}).get('model','laion/larger_clap_general'),
                    profile=self.entry['manifest'].get('profile') if not self.error else None,
                    space=getattr(self,'space',None), experimental=True)

    def encode(self, items, cancel=lambda:None):
        if self.error:raise ValueError(self.error)
        if not 1<=len(items)<=12:raise ValueError('Choose 1–12 segments per worker request')
        for item in items:
            capability='embed_text' if 'text' in item else 'embed_audio'
            self.registry.require(self.entry['manifest']['id'],capability,item.get('seconds',1))
            if 'text' in item and not 1<=len(item['text'])<=500:raise ValueError('Text query must contain 1–500 characters')
        if not self.lock.acquire(blocking=False):raise RuntimeError('Embedding worker is busy; retry after the current job')
        try:
            cancel()
            problems=self.verify(self.entry['manifest'])
            if problems:raise ValueError('; '.join(problems))
            with (heavy_lease('akousmata','embed_audio',timeout=120,checkpoint=cancel),
                  self.residents.use(self.entry['manifest']['id'], max(self.entry['manifest']['measured_peak_memory_mib'], 1024*self.entry['manifest'].get('profile', {}).get('est_ram_gb',0)), checkpoint=cancel)):
                with tempfile.TemporaryDirectory(prefix='encode-') as folder:
                    root=Path(folder);request=root/'request.json';output=root/'output.json'
                    request.write_text(json.dumps(dict(model=self.entry['model'], items=items, adapter=self.adapter, companions=self.entry.get('companions', {}))))
                    env={k:v for k,v in os.environ.items() if k in {'PATH','HOME','TMPDIR'}}
                    env.update(HF_HOME=folder, PYTHONDONTWRITEBYTECODE='1', HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',OMP_NUM_THREADS='2',TOKENIZERS_PARALLELISM='false')
                    started=time.monotonic()
                    with (root/'stderr').open('w') as log:
                        process=subprocess.Popen([self.entry['python'],self.entry['worker'],str(request),str(output)],env=env,stdout=log,stderr=log)
                        try:
                            while process.poll() is None:
                                cancel()
                                if time.monotonic()-started>180:raise TimeoutError('Embedding worker deadline exceeded')
                                time.sleep(.1)
                            if process.returncode or not output.exists():raise RuntimeError('Embedding worker failed; no vectors committed')
                            if output.stat().st_size>2*1024*1024:raise ValueError('Worker output exceeds bounds')
                            value=json.loads(output.read_text())
                        finally:
                            if process.poll() is None:
                                process.terminate()
                                try:process.wait(timeout=2)
                                except subprocess.TimeoutExpired:process.kill();process.wait()
            cancel()
            self.residents.observe(self.entry['manifest']['id'],value['peak_memory_mib'])
            if len(value['items'])!=len(items):raise ValueError('Worker result count mismatch')
            results=[]
            for requested,item in zip(items,value['items']):
                v=dict(space=self.space,vector=item['vector'])
                if embedding(v) is None:raise ValueError('Invalid worker vector')
                if 'path' in requested and item['receipt']['source_sha256']!=digest(requested['path']):raise ValueError('Source changed during embedding')
                results.append(dict(embedding=v,receipt=item['receipt'],deployment_id=self.entry['manifest']['id']))
            return results
        finally:
            self.lock.release()

class MockRuntime:
    """Explicit deterministic test vectors. No semantic model or real-space cache."""
    error = None
    def __init__(self, name='mock'):
        self.name = name
        self.text = True
        dims = 32
        if name != 'mock':
            _, dims, _, self.text = ENCODERS[name.removeprefix('mock:')]
        self.space = dict(model=name, revision=identity('mock-v1'), dimensions=dims,
                          preprocessing_sha256=identity('sha256-v1'), pooling='digest', metric='cosine')
        self.space_id = identity(self.space)

    def status(self):
        return dict(available=True, model=self.name, space=self.space, mock=True)

    def encode(self, items, cancel=lambda: None):
        results = []
        for item in items:
            cancel()
            if 'text' in item:
                if not self.text:
                    raise ValueError('Audio-only embedding space')
                receipt = dict(kind='text', mock=True)
                key = item['text']
            else:
                start = item.get('start_seconds', 0)
                receipt = dict(kind='audio', mock=True, source_sha256=digest(item['path']),
                               start_seconds=start, end_seconds=start+item['seconds'])
                key = receipt
            data = hashlib.shake_256(identity([self.name, key]).encode()).digest(self.space['dimensions'])
            vector = [x/127.5-1 for x in data]
            results.append(dict(embedding=dict(space=self.space, vector=vector),
                                receipt=receipt, deployment_id=self.name))
        return results
