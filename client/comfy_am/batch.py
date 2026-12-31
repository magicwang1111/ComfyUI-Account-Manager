"""A manifest identifies one run. Only the main thread writes it."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import uuid

from . import APIError, Job, workflow


def batch(client, template, folder, output, node, *, maximum=1, resume=False):
    root = Path(output).resolve()
    root.mkdir(parents=True,exist_ok=True)
    manifest = root/'manifest.json'
    if maximum<1:
        raise APIError('invalid_limit')
    if resume:
        rows=json.loads(manifest.read_text('utf8'))
    else:
        rows=[dict(file=str(p.resolve()),request_id=uuid.uuid4().hex,state='new') for p in sorted(Path(folder).iterdir())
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
            paths=job.download_all(root/Path(row['file']).name)
            return dict(files=paths,state='downloaded' if paths else 'no_outputs')
        except APIError as exc:
            return dict(state='failed' if exc.data['error']=='job_failed' else 'accepted',error=exc.data['error'])
        except OSError:
            return dict(state='accepted',error='download_failed')
    maximum=min(maximum,client.capabilities()['inflight'])
    with ThreadPoolExecutor(maximum) as pool:
        active=[]
        for row in sorted(rows,key=lambda r:r['state']=='new'):
            if row['state'] in ('failed','no_outputs'):
                continue
            if row['state']=='downloaded' and all(Path(p).is_file() for p in row['files']):
                continue
            if len(active)>=maximum:
                prior,future=active.pop(0)
                prior.update(future.result())
                save()
                if prior['state']=='accepted':
                    break
            try:
                if row['state']=='new':
                    body=deepcopy(template)
                    image=client.upload(row['file'])
                    workflow(body)[node]['inputs']['image']=image.reference
                    if not client.validate(body).valid:
                        row.update(state='failed',error='workflow_validation_failed')
                        save()
                        continue
                    row.update(state='sending',reference=image.reference)
                    save()
                    job=client.submit(body,row['request_id'])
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
                if row['error']=='workflow_validation_failed':
                    row['state']='failed'
                    save()
                    continue
                save()
                break
        for row,future in active:
            row.update(future.result())
            save()
    return rows
