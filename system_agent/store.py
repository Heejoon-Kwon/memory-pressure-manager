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
            db.executescript('''CREATE TABLE IF NOT EXISTS agent_metadata (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS context (key TEXT PRIMARY KEY, value TEXT, observed REAL, expires REAL, boot TEXT);
CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL, created REAL, expires REAL, state TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, created REAL, body TEXT);
CREATE TABLE IF NOT EXISTS report_traces (report_id TEXT PRIMARY KEY, trace TEXT);
CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, boot TEXT, state TEXT, created REAL, updated REAL, data TEXT);
CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, incident_id TEXT, change_id TEXT UNIQUE, skill_id TEXT, source TEXT, state TEXT, created REAL, data TEXT);
CREATE TABLE IF NOT EXISTS executions (change_id TEXT PRIMARY KEY, started REAL, finished REAL, baseline TEXT);
CREATE TABLE IF NOT EXISTS learned_skills (id TEXT PRIMARY KEY, signature TEXT UNIQUE, title TEXT, template TEXT, context TEXT, state TEXT, successes INTEGER, failures INTEGER, created REAL, updated REAL, last_used REAL);
CREATE TABLE IF NOT EXISTS agent_events (id TEXT PRIMARY KEY, created REAL, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS paid_sessions (id TEXT PRIMARY KEY, mode TEXT, incident_id TEXT, day TEXT, started REAL, finished REAL, state TEXT, calls INTEGER, used_micro INTEGER, reason TEXT, request_id TEXT);
CREATE TABLE IF NOT EXISTS negative_cache (signature TEXT PRIMARY KEY, expires REAL, observation TEXT);''')
            version='2026.12.01.2'
            row=db.execute("SELECT value FROM agent_metadata WHERE key='context_version'").fetchone()
            if not row or row[0]!=version:
                db.execute('DELETE FROM context')
                db.execute("INSERT OR REPLACE INTO agent_metadata VALUES ('context_version',?)",(version,))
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
        if row and not force and min(row[2],row[1]+ttl)>now and row[3]==boot:
            return {'value':json.loads(row[0]),'observed_at':row[1],'expires_at':min(row[2],row[1]+ttl),'cached':True,'boot_id':boot}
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
            db.execute('UPDATE executions SET finished=? WHERE change_id=?',(time.time(),ident))
            db.execute('DELETE FROM context')
    def report(self,body,trace=None):
        ident=str(uuid.uuid4())
        with self.connect() as db:
            db.execute('INSERT INTO reports VALUES (?,?,?)',(ident,time.time(),body[:20000]))
            if trace is not None:
                trace=list(trace)
                while trace and len(canonical(trace))>190000:trace.pop()
                db.execute('INSERT INTO report_traces VALUES (?,?)',(ident,canonical(trace)))
            db.execute('DELETE FROM reports WHERE id NOT IN (SELECT id FROM reports ORDER BY created DESC LIMIT 100)')
            db.execute('DELETE FROM report_traces WHERE report_id NOT IN (SELECT id FROM reports)')
    def latest_report(self):
        with self.connect() as db:row=db.execute('SELECT created,body FROM reports ORDER BY created DESC LIMIT 1').fetchone()
        return {'created':row[0],'body':row[1]} if row else None

    def activities(self):
        with self.connect() as db:
            reports=db.execute('SELECT created,body FROM reports ORDER BY created DESC LIMIT 10').fetchall()
            changes=db.execute('SELECT created,payload,state,result FROM changes ORDER BY created DESC LIMIT 30').fetchall()
        items=[{'time':when,'title':'시스템 조사 보고서','body':body.split('\n[{"tool":',1)[0].rstrip()} for when,body in reports]
        with self.connect() as db:
            events=db.execute('SELECT created,title,body FROM agent_events ORDER BY created DESC LIMIT 40').fetchall()
        items.extend({'time':when,'title':title,'body':body} for when,title,body in events)
        for when,payload,state,result in changes:
            p=json.loads(payload)
            outcome=json.loads(result) if result else {}
            detail=outcome.get('message') or outcome.get('stderr') or outcome.get('stdout') or outcome.get('error') or ''
            state_label={'complete':'실행 완료','failed':'실행 실패','pending':'승인 대기','approved':'승인됨','running':'실행 중','rejected':'거부됨','expired':'만료됨','cancelled':'취소됨'}.get(state,state)
            items.append({'time':when,'title':'시스템 변경 · '+state_label,'body':p['reason']+'\n'+__import__('shlex').join(p['argv'])+'\n'+str(detail)[:1500]})
        return sorted(items,key=lambda x:-x['time'])

    def change_revision(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM changes WHERE state IN ('complete','failed')").fetchone()[0]

    def event(self,title,body,now=None):
        with self.connect() as db:
            db.execute('INSERT INTO agent_events VALUES (?,?,?,?)',(str(uuid.uuid4()),time.time() if now is None else now,title,body[:8000]))
            db.execute('DELETE FROM agent_events WHERE id NOT IN (SELECT id FROM agent_events ORDER BY created DESC LIMIT 1000)')

    def new_incident(self,boot,data,now):
        ident=str(uuid.uuid4())
        with self.connect() as db:
            db.execute('INSERT INTO incidents VALUES (?,?,?,?,?,?)',(ident,boot,'selecting',now,now,canonical(data)))
        return {'id':ident,'boot':boot,'state':'selecting','created':now,'updated':now,'data':data}

    def active_incident(self,boot):
        with self.connect() as db:
            db.execute("UPDATE incidents SET state='interrupted' WHERE boot<>? AND state NOT IN ('resolved','interrupted')",(boot,))
            row=db.execute("SELECT id,boot,state,created,updated,data FROM incidents WHERE boot=? AND state NOT IN ('resolved','interrupted') ORDER BY created DESC LIMIT 1",(boot,)).fetchone()
        return dict(zip(('id','boot','state','created','updated','data'),(*row[:5],json.loads(row[5])))) if row else None

    def update_incident(self,incident,state,now):
        incident['state']=state;incident['updated']=now
        with self.connect() as db:
            db.execute('UPDATE incidents SET state=?,updated=?,data=? WHERE id=? AND (state<>? OR data<>?)',(state,now,canonical(incident['data']),incident['id'],state,canonical(incident['data'])))

    def new_attempt(self,incident_id,change_id,skill_id=None,source='ai',now=None):
        ident=str(uuid.uuid4())
        with self.connect() as db:
            db.execute('INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?)',(ident,incident_id,change_id,skill_id,source,'awaiting_approval',time.time() if now is None else now,'{}'))
        return self.attempt(ident)

    def attempt(self,ident):
        with self.connect() as db:
            row=db.execute('SELECT id,incident_id,change_id,skill_id,source,state,created,data FROM attempts WHERE id=?',(ident,)).fetchone()
        if not row:return None
        return dict(zip(('id','incident_id','change_id','skill_id','source','state','created','data'),(*row[:7],json.loads(row[7]))))

    def update_attempt(self,attempt,state):
        attempt['state']=state
        with self.connect() as db:db.execute('UPDATE attempts SET state=?,data=? WHERE id=?',(state,canonical(attempt['data']),attempt['id']))

    def change(self,ident):
        self.pending()  # Apply expiration consistently for CLI, GUI and coordinator.
        with self.connect() as db:
            row=db.execute('SELECT payload,state,result,created FROM changes WHERE id=?',(ident,)).fetchone()
        return {'payload':json.loads(row[0]),'state':row[1],'result':json.loads(row[2]) if row[2] else None,'created':row[3]} if row else None

    def execution_start(self,ident,baseline,now=None):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO executions VALUES (?,?,NULL,?)',(ident,time.time() if now is None else now,canonical(baseline)))

    def execution(self,ident):
        with self.connect() as db:row=db.execute('SELECT started,finished,baseline FROM executions WHERE change_id=?',(ident,)).fetchone()
        return {'started':row[0],'finished':row[1],'baseline':json.loads(row[2])} if row else None

    def cancel_pending(self,ident):
        with self.connect() as db:
            return db.execute("UPDATE changes SET state='cancelled' WHERE id=? AND state='pending'",(ident,)).rowcount==1

    def skills(self,active_only=False):
        with self.connect() as db:
            rows=db.execute('SELECT id,signature,title,template,context,state,successes,failures,created,updated,last_used FROM learned_skills '+("WHERE state='active' " if active_only else '')+'ORDER BY successes DESC,updated DESC').fetchall()
        names=('id','signature','title','template','context','state','successes','failures','created','updated','last_used')
        return [dict(zip(names,(*r[:3],json.loads(r[3]),json.loads(r[4]),*r[5:]))) for r in rows]

    def learn(self,title,template,context,now):
        signature=hashlib.sha256(canonical({'action':template['action'],'parameters':template['parameters'],'precondition':template.get('precondition'),'context':context}).encode()).hexdigest()
        ident=str(uuid.uuid4())
        with self.connect() as db:
            row=db.execute('SELECT id,state FROM learned_skills WHERE signature=?',(signature,)).fetchone()
            if row:
                ident=row[0]
                db.execute("UPDATE learned_skills SET state='active',successes=successes+1,updated=?,last_used=? WHERE id=?",(now,now,ident))
            else:
                db.execute('INSERT INTO learned_skills VALUES (?,?,?,?,?,?,?,?,?,?,?)',(ident,signature,title,canonical(template),canonical(context),'active',1,0,now,now,now))
        return ident

    def skill_result(self,ident,success,now):
        with self.connect() as db:
            if success:db.execute('UPDATE learned_skills SET successes=successes+1,updated=?,last_used=? WHERE id=?',(now,now,ident))
            else:db.execute("UPDATE learned_skills SET failures=failures+1,state='disabled',updated=?,last_used=? WHERE id=?",(now,now,ident))

    def negative(self,signature,now):
        with self.connect() as db:row=db.execute('SELECT observation FROM negative_cache WHERE signature=? AND expires>?',(signature,now)).fetchone()
        return json.loads(row[0]) if row else None

    def set_negative(self,signature,observation,expires):
        with self.connect() as db:db.execute('INSERT OR REPLACE INTO negative_cache VALUES (?,?,?)',(signature,expires,canonical(observation)))

    def latest_trace(self):
        with self.connect() as db:
            row=db.execute('SELECT t.trace FROM report_traces t JOIN reports r ON r.id=t.report_id ORDER BY r.created DESC LIMIT 1').fetchone()
        return json.loads(row[0]) if row else []

    def expire_skill(self,ident,now):
        with self.connect() as db:
            db.execute("UPDATE learned_skills SET state='expired' WHERE id=? AND state='active'",(ident,))
        self.event('스킬 유효기간 만료','최근 검증 시점이 오래되어 재사용하지 않습니다. 새 근거로 다시 검증해야 합니다.',now)
