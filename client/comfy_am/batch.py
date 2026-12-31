"""A manifest identifies one run. Only the main thread writes it."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import uuid

from . import APIError, Job, workflow, PRE_ADMISSION


def file_hash(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1<<20),b''):
            digest.update(block)
    return digest.hexdigest()


def batch(client, template, folder, output, node, *, maximum=1, resume=False):
    root = Path(output).resolve()
    root.mkdir(parents=True,exist_ok=True)
    manifest = root/'manifest.json'
    if maximum<1:
        raise APIError('invalid_limit')
    version=hashlib.sha256(json.dumps([template,node],sort_keys=True).encode()).hexdigest()
    if resume:
        rows=json.loads(manifest.read_text('utf8'))
        if any(row.get('version')!=version or Path(row['file']).resolve().parent!=Path(folder).resolve() for row in rows):
            raise APIError('batch_changed',message='批次模板、节点或素材目录已变化，请使用原清单和输入。')
    else:
        rows=[dict(file=str(p.resolve()),request_id=uuid.uuid4().hex,state='new',version=version,sha256=file_hash(p)) for p in sorted(Path(folder).iterdir())
              if p.is_file() and p.suffix.lower() in ('.jpg','.jpeg','.png','.webp','.bmp')]
        with manifest.open('x',encoding='utf8') as stream:
            json.dump(rows,stream,ensure_ascii=False)
    def save():
        temp=manifest.with_suffix('.tmp')
        temp.write_text(json.dumps(rows,ensure_ascii=False,indent=2),'utf8')
        temp.replace(manifest)
    def finish(row):
        try:
            job=Job(client,row['prompt_id'],row['request_id']).wait()
            paths=job.download_all(root/Path(row['file']).name,stem=Path(row['file']).stem)
            return dict(files=paths,state='downloaded' if paths else 'no_outputs')
        except APIError as exc:
            if exc.data['error']=='reconciliation_required':
                return dict(state='reconciliation_required',error=exc.data['error'])
            return dict(state='failed' if exc.data['error']=='job_failed' else 'accepted',error=exc.data['error'])
        except OSError:
            return dict(state='accepted',error='download_failed')
    maximum=min(maximum,client.capabilities()['inflight'])
    with ThreadPoolExecutor(maximum) as pool:
        active=[]
        for row in sorted(rows,key=lambda r:r['state'] in ('new','deferred')):
            if row['state'] in ('failed','no_outputs'):
                continue
            if row['state']=='downloaded' and all(Path(p).is_file() for p in row['files']):
                continue
            if len(active)>=maximum:
                prior,future=active.pop(0)
                prior.update(future.result())
                save()
                if prior['state'] in ('accepted','reconciliation_required'):
                    break
            try:
                if row['state'] in ('new','deferred'):
                    body=deepcopy(template)
                    if row['state']=='new':
                        if file_hash(row['file'])!=row['sha256']:
                            raise APIError('batch_changed')
                        row.update(state='uploading')
                        save()
                        row.update(reference=client.upload(row['file']).reference,state='deferred')
                        save()
                    workflow(body)[node]['inputs']['image']=row['reference']
                    if not client.validate(body).valid:
                        row.update(state='failed',error='workflow_validation_failed')
                        save()
                        continue
                    row.update(state='sending')
                    save()
                    job=client.submit(body,row['request_id'])
                elif row['state']=='uploading':
                    raise APIError('upload_unconfirmed')
                elif 'prompt_id' not in row:
                    job=client.recover(row['request_id'])
                else:
                    job=Job(client,row['prompt_id'],row['request_id'])
                row.update(state='accepted',prompt_id=job.prompt_id)
                row.pop('error',None)
                save()
                active.append((row,pool.submit(finish,dict(row))))
            except APIError as exc:
                row['error']=exc.data['error']
                if row['state']=='sending' and exc.data.get('pre_admission'):
                    row.update(state='deferred')
                if row['state']=='uploading' and row['error'] in PRE_ADMISSION | {'uploads_limit','api_user_rate_limited',
                        'api_global_rate_limited','api_user_upload_busy','api_global_upload_busy','api_processing_busy'}:
                    row.update(state='new')
                if row['state']=='uploading' and row['error']=='upload_unconfirmed':
                    save()
                    continue
                if row['error'] in ('workflow_validation_failed','queue_full','image_dimensions','too_large','invalid_media'):
                    row['state']='failed'
                    save()
                    continue
                save()
                break
        for row,future in active:
            row.update(future.result())
            save()
    return rows
