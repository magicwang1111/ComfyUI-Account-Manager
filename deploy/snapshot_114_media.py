"""Read the authenticated worker socket as am114mon, write only to the parent pipe."""
import http.client
import json
import socket
import sqlite3
import sys


def snapshot():
    db = sqlite3.connect('file:/var/lib/am114-slots/assignments.sqlite3?mode=ro', uri=True)
    result = {}
    for slot,token in db.execute('SELECT slot,token FROM workspaces'):
        conn = http.client.HTTPConnection('localhost',timeout=30)
        conn.sock = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        conn.sock.settimeout(30)
        conn.sock.connect(f'/run/am114-canvas-{slot}/editor.sock')
        conn.request('GET','/api/history',headers={'X-AM-Workspace':token})
        response = conn.getresponse()
        if response.status!=200:
            raise RuntimeError('History unavailable')
        records = json.load(response)
        conn.close()
        for job,item in records.items():
            if job in result or item['prompt'][1]!=job or len(item['prompt'])!=5:
                raise RuntimeError('Invalid history owner')
            result[job] = [token,item]
    return result


if __name__=='__main__':
    if sys.stdout.isatty():
        raise RuntimeError('Use private backup pipe')
    json.dump(snapshot(),sys.stdout)
