import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid


def canonical(value): return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False)


class Store:
    def __init__(self,path):
        self.path=Path(path); self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS context (key TEXT PRIMARY KEY, value TEXT, observed REAL, expires REAL, boot TEXT);
CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL, created REAL, expires REAL, state TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, created REAL, body TEXT);''')
        __import__('os').chmod(self.path,0o600)
    def connect(self): return sqlite3.connect(self.path,timeout=5)
    @staticmethod
    def boot():
        try:return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        except OSError:return 'unknown'
    def context(self,key,ttl,fetch,force=False):
        now=time.time(); boot=self.boot()
        with self.connect() as db:
            row=db.execute('SELECT value,observed,expires,boot FROM context WHERE key=?',(key,)).fetchone()
        if row and not force and row[2]>now and row[3]==boot:
            return {'value':json.loads(row[0]),'observed_at':row[1],'expires_at':row[2],'cached':True,'boot_id':boot}
        value=fetch()
        with self.connect() as db:db.execute('INSERT OR REPLACE INTO context VALUES (?,?,?,?,?)',(key,canonical(value),now,now+ttl,boot))
        return {'value':value,'observed_at':now,'expires_at':now+ttl,'cached':False,'boot_id':boot}
    def propose(self,payload,ttl=600):
        ident=str(uuid.uuid4()); raw=canonical(payload); digest=hashlib.sha256(raw.encode()).hexdigest(); now=time.time()
        with self.connect() as db:db.execute('INSERT INTO changes VALUES (?,?,?,?,?,?,?)',(ident,raw,digest,now,now+ttl,'pending',None))
        return {'request_id':ident,'digest':digest,'state':'pending','expires_at':now+ttl,'proposal':payload}
    def pending(self):
        with self.connect() as db:
            db.execute("UPDATE changes SET state='expired' WHERE state IN ('pending','approved') AND expires<=?",(time.time(),))
            rows=db.execute("SELECT id,payload,digest,expires FROM changes WHERE state='pending' ORDER BY created").fetchall()
        return [{'id':i,'payload':json.loads(p),'digest':d,'expires':e} for i,p,d,e in rows]
    def decide(self,ident,digest,approved):
        # Called by local GUI/CLI only; never registered as an AI/MCP tool.
        with self.connect() as db:
            n=db.execute("UPDATE changes SET state=? WHERE id=? AND digest=? AND state='pending' AND expires>?",('approved' if approved else 'rejected',ident,digest,time.time())).rowcount
        if n!=1: raise ValueError('expired or changed proposal')
    def claim(self,ident):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT payload,digest,expires FROM changes WHERE id=? AND state='approved'",(ident,)).fetchone()
            if not row or row[2]<=time.time():raise ValueError('approval missing or expired')
            if hashlib.sha256(row[0].encode()).hexdigest()!=row[1]:raise ValueError('proposal changed')
            db.execute("UPDATE changes SET state='running' WHERE id=?",(ident,))
        return json.loads(row[0])
    def finish(self,ident,result):
        with self.connect() as db:
            db.execute("UPDATE changes SET state=?,result=? WHERE id=? AND state='running'",('complete' if result.get('ok') else 'failed',canonical(result),ident))
            db.execute('DELETE FROM context')
    def report(self,body):
        with self.connect() as db:
            db.execute('INSERT INTO reports VALUES (?,?,?)',(str(uuid.uuid4()),time.time(),body[:20000]))
            db.execute('DELETE FROM reports WHERE id NOT IN (SELECT id FROM reports ORDER BY created DESC LIMIT 100)')
    def latest_report(self):
        with self.connect() as db:row=db.execute('SELECT created,body FROM reports ORDER BY created DESC LIMIT 1').fetchone()
        return {'created':row[0],'body':row[1]} if row else None

    def activities(self):
        with self.connect() as db:
            reports=db.execute('SELECT created,body FROM reports ORDER BY created DESC LIMIT 10').fetchall()
            changes=db.execute('SELECT created,payload,state,result FROM changes ORDER BY created DESC LIMIT 30').fetchall()
        items=[{'time':when,'title':'시스템 조사 보고서','body':body} for when,body in reports]
        for when,payload,state,result in changes:
            p=json.loads(payload)
            items.append({'time':when,'title':'시스템 변경 · '+state,'body':p['reason']+'\n'+__import__('shlex').join(p['argv'])+'\n'+(result or '')})
        return sorted(items,key=lambda x:-x['time'])

    def change_revision(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM changes WHERE state IN ('complete','failed')").fetchone()[0]
