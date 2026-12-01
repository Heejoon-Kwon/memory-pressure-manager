"""Persistent cost stop: automatic AI is opt-in and stops after unverified spending."""
from datetime import datetime, timezone
import sqlite3
import time
import uuid
from .store import canonical


class SpendingBlocked(RuntimeError):
    pass


class SpendingGuard:
    def __init__(self, store, config):
        self.store = store
        self.config = config
        self.ai = config.get('openai', {})
        self.enabled = self.ai.get('automatic_analysis') is True
        self.daily_limit = int(self.ai.get('max_automatic_analyses_per_day', 1))
        self.request_limit = int(self.ai.get('max_automatic_model_requests', 3))
        self.cost_limit = round(float(self.ai.get('max_analysis_cost_usd', .02)) * 1e6)
        if not (0 <= self.daily_limit <= 100 and 1 <= self.request_limit <= 20 and self.cost_limit >= 0):
            raise ValueError('OpenAI 호출 상한 설정 범위를 확인하세요')

    def status(self):
        with self.store.connect() as db:
            row = db.execute("SELECT value FROM agent_metadata WHERE key='automatic_ai_stop'").fetchone()
            pending = db.execute("SELECT COUNT(*) FROM paid_sessions WHERE state IN ('planning','awaiting_outcome')").fetchone()[0]
        import json
        flags = json.loads(row[0]) if row else {'paused': False, 'reason': '', 'acknowledged_at': 0}
        return {**flags, 'enabled': self.enabled, 'pending_unverified_analysis': bool(pending)}

    def pause(self, reason='사용자가 자동 유료 분석을 중지했습니다.'):
        current = self.status()
        with self.store.connect() as db:
            db.execute("INSERT OR REPLACE INTO agent_metadata VALUES ('automatic_ai_stop',?)", (canonical({
                'paused': True, 'reason': reason, 'acknowledged_at': current.get('acknowledged_at', 0)}),))

    def resume(self):
        with self.store.connect() as db:
            db.execute("INSERT OR REPLACE INTO agent_metadata VALUES ('automatic_ai_stop',?)", (canonical({
                'paused': False, 'reason': '', 'acknowledged_at': time.time()}),))
            # Abandon unresolved automatic planning after explicit human acknowledgement.
            db.execute("UPDATE paid_sessions SET state='acknowledged',finished=? WHERE state IN ('planning','awaiting_outcome')", (time.time(),))
        return self.status()

    @staticmethod
    def pressure_warrants_payment(observation):
        available = observation.get('available_percent', 100)
        return (available <= 8 or (available <= 20 and (
            (observation.get('psi_some_avg10') or 0) >= 2 or (observation.get('psi_full_avg10') or 0) >= 1))
            or (available <= 15 and (observation.get('swap_io_mib_per_second') or 0) >= 2))

    def _legacy_unverified(self):
        path = self.store.path.parent / 'probe.sqlite3'
        if not path.is_file():
            return False
        with self.store.connect() as db:
            if db.execute('SELECT COUNT(*) FROM paid_sessions WHERE calls>0').fetchone()[0] or db.execute("SELECT COUNT(*) FROM learned_skills WHERE state='active'").fetchone()[0]:
                return False
        try:
            with sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True) as db:
                return bool(db.execute('SELECT COUNT(*) FROM usage WHERE COALESCE(actual,reserved)>0').fetchone()[0])
        except sqlite3.Error:
            return False

    def begin(self, mode, incident_id=None, observation=None):
        if mode not in ('manual', 'automatic'):
            raise SpendingBlocked('명시적인 호출 목적이 필요합니다.')
        if mode == 'automatic':
            state = self.status()
            if not self.enabled:
                raise SpendingBlocked('자동 API 호출 꺼짐 · 로컬 감시와 스킬 재사용은 유지합니다.')
            if state['paused']:
                raise SpendingBlocked(state['reason'])
            with self.store.connect() as db:
                unfinished=db.execute("SELECT state,COALESCE(finished,started) FROM paid_sessions WHERE calls>0 ORDER BY started DESC LIMIT 1").fetchone()
            if unfinished and unfinished[0] not in ('verified','planning','awaiting_outcome','acknowledged') and unfinished[1]>state.get('acknowledged_at',0):
                reason='최근 유료 분석에서 검증된 스킬을 얻지 못했습니다. 진단과 명시적 재개 전 추가 호출하지 않습니다.'
                self.pause(reason)
                raise SpendingBlocked(reason)
            if not self.pressure_warrants_payment(observation or {}):
                raise SpendingBlocked('사용률만 높고 실제 압박 근거가 부족하여 유료 분석하지 않습니다.')
            if not state.get('acknowledged_at') and self._legacy_unverified():
                reason = '기존 API 사용 이력은 있지만 검증 스킬이 없습니다. 원인 진단 전 자동 결제를 중지합니다.'
                self.pause(reason)
                raise SpendingBlocked(reason)
        ident = str(uuid.uuid4())
        now = time.time()
        day = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%d')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if mode == 'automatic':
                # Both limits survive new incidents, service restarts and concurrent callers.
                if db.execute("SELECT COUNT(*) FROM paid_sessions WHERE state IN ('planning','awaiting_outcome')").fetchone()[0]:
                    raise SpendingBlocked('이전 유료 대응의 실행·학습 결과가 확인되지 않아 추가 호출하지 않습니다.')
                count = db.execute("SELECT COUNT(*) FROM paid_sessions WHERE mode='automatic' AND day=? AND (calls>0 OR state='planning')", (day,)).fetchone()[0]
                if count >= self.daily_limit:
                    raise SpendingBlocked('자동 유료 분석의 일별 상한에 도달했습니다.')
            db.execute('INSERT INTO paid_sessions VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (ident, mode, incident_id, day, now, None, 'planning', 0, 0, '', ''))
        return ident

    def reserve_request(self, ident, estimate):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT mode,calls,used_micro,state FROM paid_sessions WHERE id=?', (ident,)).fetchone()
            if not row or row[3] != 'planning':
                raise SpendingBlocked('종료된 분석의 추가 요청을 차단했습니다.')
            if row[0] == 'automatic':
                import json
                flag = db.execute("SELECT value FROM agent_metadata WHERE key='automatic_ai_stop'").fetchone()
                if not self.enabled or (flag and json.loads(flag[0])['paused']):
                    raise SpendingBlocked('자동 유료 분석이 중지되었습니다.')
                if row[1] >= self.request_limit:
                    raise SpendingBlocked('자동 분석 한 회의 모델 요청 상한에 도달했습니다.')
            if row[2] + estimate > self.cost_limit:
                raise SpendingBlocked('분석 한 회의 예상 비용 상한에 도달했습니다.')
            db.execute('UPDATE paid_sessions SET calls=calls+1,used_micro=used_micro+? WHERE id=?', (estimate, ident))

    def settle_request(self, ident, estimate, actual):
        with self.store.connect() as db:
            db.execute('UPDATE paid_sessions SET used_micro=used_micro+? WHERE id=?', (actual - estimate, ident))

    def finish(self, ident, outcome, reason='', request_id=''):
        if not ident:
            return
        state = 'awaiting_outcome' if outcome == 'proposal' else outcome
        with self.store.connect() as db:
            row = db.execute('SELECT mode,calls FROM paid_sessions WHERE id=?', (ident,)).fetchone()
            db.execute('UPDATE paid_sessions SET state=?,reason=?,request_id=?,finished=? WHERE id=?',
                       (state, reason[:2000], request_id, None if state == 'awaiting_outcome' else time.time(), ident))
        if row and row[0] == 'automatic' and state not in ('awaiting_outcome', 'verified'):
            self.pause('검증된 성과 없이 유료 분석이 끝나 자동 호출을 중지했습니다. 진단 후 명시적으로 재개하세요.' if row[1] else 'API 전송 전에 분석이 차단됐습니다. 설정 진단 후 명시적으로 재개하세요.')
