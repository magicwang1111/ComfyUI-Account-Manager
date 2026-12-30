"""Check original ComfyUI job previews and input lists over each private canvas socket."""
import http.client
import json
import socket
import sqlite3
from urllib.parse import urlencode
from uuid import UUID


def get(slot, token, path, binary=False):
    c=http.client.HTTPConnection('localhost')
    c.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    c.sock.settimeout(20)
    c.sock.connect(f'/run/am114-canvas-{slot}/editor.sock')
    headers={'X-AM-Workspace':token}
    if binary:
        headers['Range']='bytes=0-31'
    c.request('GET',path,headers=headers)
    r=c.getresponse()
    try:
        if binary:
            return r.status,r.getheader('Content-Range'),len(r.read(32))
        if r.status!=200:
            raise RuntimeError('Canvas status '+str(r.status))
        return json.load(r)
    finally:
        c.close()


def check(ok):
    if not ok:
        raise RuntimeError('Media verification failed')


def verify():
    a=sqlite3.connect('file:/var/lib/am114-slots/assignments.sqlite3?mode=ro',uri=True)
    s=sqlite3.connect('file:/var/lib/am114-jobs/scheduler.sqlite3?mode=ro',uri=True)
    seen=set()
    videos=images=inputs=denied=0
    accounts=a.execute('select uid,slot,token from workspaces').fetchall()
    for uid,slot,t in accounts:
        listing=get(slot,t,'/internal/files/input')
        inputs+=len(listing)
        if listing:
            check(get(slot,t,'/api/view?'+urlencode(dict(type='input',filename=listing[0])),True)[0]==206)
        for item in get(slot,t,'/api/jobs?limit=1000')['jobs']:
            if item['status']!='completed':continue
            j=item['id']
            row=s.execute('select sequence from scheduler_jobs where owner_id=? and prompt_id=?',(uid,j)).fetchone()
            check(row and row[0] not in seen)
            p=item.get('preview_output') or {}
            if not p and row[0]==47:continue
            check(p.get('type')=='output' and p['subfolder'].split('/')[2]==UUID(j).hex)
            url='/api/view?'+urlencode({k:p[k] for k in ('type','filename','subfolder')})
            status,span,size=get(slot,t,url,True)
            check(status==206 and size==32)
            if row[0] in (88,89,93,94):
                print(row[0],p['mediaType'],p['nodeId'],span,flush=True)
                check(get(slot,t,'/api/jobs/'+j)['preview_output']==p)
            if p['mediaType']=='video':videos+=1
            else:images+=1
            if row[0] in (88,93):
                for other,k,key in accounts:
                    if slot==k and t!=key:
                        check(get(slot,key,url,True)[0] in (403,404))
                        check(not get(slot,key,'/api/history/'+j))
                        denied+=1
            seen.add(row[0])
    print('Verified',len(seen),'images',images,'videos',videos,'inputs',inputs,'denied',denied,flush=True)
    check({88,89,93,94}<=seen and denied and inputs>=190)
    expected={n for n, in s.execute("select sequence from scheduler_jobs where status='completed'")}
    check(expected-seen<={47})


if __name__=='__main__':verify()
