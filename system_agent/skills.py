"""Persistent incident coordinator: skills first, measured outcomes, bounded AI fallback.

No path here executes a change. Every attempt creates a fresh local approval request.
"""
import fcntl
import hashlib
import math
import time
from .store import canonical
from .telemetry import protected_survived

TITLES = {
    'reclaim_user_unit': '앱 cgroup 페이지 회수',
    'set_sysctl': '커널 메모리 회수 정책 조정',
    'set_cgroup_limit': '앱 cgroup 메모리 정책 조정',
    'zram_service': '압축 스왑 시작',
}


class Coordinator:
    def __init__(self, store, tools, config):
        self.store, self.tools = store, tools
        cfg = config.get('system_agent', {})
        self.enabled = cfg.get('enabled', True)
        c = cfg.get('skills', {})
        self.reuse = c.get('enabled', True)
        self.threshold = float(c.get('available_percent', 12))
        self.confirm = int(c.get('consecutive_samples', 3))
        self.recovery_margin = float(c.get('recovery_margin_percent', .25))
        self.verify_seconds = float(c.get('verification_seconds', 30))
        self.verify_timeout = float(c.get('verification_timeout_seconds', 90))
        self.stable = int(c.get('stable_samples', 3))
        self.gain = float(c.get('min_recovered_mib', 128))
        self.ttl = float(c.get('ttl_days', 30)) * 86400
        self.no_action_ttl = float(c.get('no_action_cooldown_seconds', 1800))
        self.retry_delay = float(cfg.get('analysis_interval_seconds', 300))
        self.max_ai = int(c.get('max_ai_attempts_per_incident', 2))
        numbers = (self.threshold, self.recovery_margin, self.verify_seconds, self.verify_timeout, self.gain, self.ttl, self.no_action_ttl, self.retry_delay)
        if not all(math.isfinite(x) for x in numbers) or not (3 <= self.threshold <= 20 and .1 <= self.recovery_margin <= 2 and 1 <= self.confirm <= 10 and 2 <= self.stable <= 10 and 5 <= self.verify_seconds <= self.verify_timeout <= 600 and self.gain >= 32 and self.ttl > 0 and self.no_action_ttl >= 60 and self.retry_delay >= 30 and 1 <= self.max_ai <= 5):
            raise ValueError('system_agent.skills 설정 범위를 확인하세요')
        self.danger_samples = 0
        self.last_observation = None
        self.summary = '실제 압박 감지 시 저장된 스킬부터 확인'

    def kind(self, observation):
        available = observation['available_percent']
        some = observation.get('psi_some_avg10') or 0
        full = observation.get('psi_full_avg10') or 0
        if available <= self.threshold:
            return 'low_available'
        if available <= 20 and (some >= 2 or full >= 1):
            return 'reclaim_stall'
        io = observation.get('swap_io_mib_per_second')
        if available <= 15 and io is not None and io >= 2:
            return 'swap_thrashing'
        return None

    def healthy(self, observation):
        return self.kind(observation) is None and observation['available_percent'] >= self.threshold + 2

    def recovered_for_learning(self, observation):
        # A 2% hysteresis on 16 GiB exceeds one bounded 256 MiB action.
        return self.kind(observation) is None and observation['available_percent'] >= self.threshold+self.recovery_margin

    @staticmethod
    def worse(now, before):
        return (now['available_percent'] <= before['available_percent'] - 3
                or (now.get('psi_full_avg10') or 0) >= max(2, (before.get('psi_full_avg10') or 0) + 2))

    def tick(self, observation, preferences=None, force=False, allow_ai=True):
        if not self.enabled:
            self.summary = '스킬·AI 대응 꺼짐 · 로컬 감시 유지'
            return None
        with self.store.path.with_suffix('.coordinator.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._tick(observation, preferences or [], force, allow_ai)

    def _tick(self, observation, preferences, force, allow_ai):
        now = observation['observed_at']
        kind = self.kind(observation)
        incident = self.store.active_incident(observation['boot_id'])
        if incident is None:
            self.danger_samples = self.danger_samples + 1 if kind else 0
            if not force and self.danger_samples < self.confirm:
                self.summary = '사용률 경고만으로 AI 호출하지 않음 · 압박 표본 확인 중' if kind else '실제 압박 없음 · API 호출 없음'
                return None
            context = {'environment': self.tools.environment(), 'kind': kind or 'manual'}
            data = {'context': context, 'ai_count': 0, 'ai_at': 0, 'attempt': None,
                    'calm_samples': 0, 'tried_skills': [], 'last_ai_observation': observation}
            incident = self.store.new_incident(observation['boot_id'], data, now)
            self.store.event('메모리 압박 대응 시작', '저장된 스킬을 먼저 확인합니다. '+(kind or '사용자 수동 조사'), now)
        data = incident['data']
        data['calm_samples'] = data.get('calm_samples', 0) + 1 if self.healthy(observation) else 0
        attempt = self.store.attempt(data['attempt']) if data.get('attempt') else None
        if attempt and attempt['state'] in ('awaiting_approval', 'verifying'):
            if self._attempt(incident, attempt, observation):
                return None
            # Failed skill: _attempt clears the attempt and selects AI fallback.
        elif data['calm_samples'] >= self.stable and not force:
            self._resolve(incident, now, '압박이 해소되어 추가 호출 없이 종료')
            return None
        if incident['state'] == 'analyzing':
            self.summary = '새 스킬을 얻기 위해 AI가 도구로 조사 중'
            return None
        if incident['state'] in ('blocked', 'observing'):
            retry = (force or (incident['state'] == 'observing' and kind and
                     self.worse(observation, data['last_ai_observation']) and now - data['ai_at'] >= self.retry_delay))
            if not retry:
                self.store.update_incident(incident, incident['state'], now)
                self.summary = data.get('blocked_reason','동일 압박의 반복 API 호출 억제 · 회복 또는 유의한 악화 대기')
                return None
            incident['state'] = 'selecting'
        if not kind and not force:
            self.store.update_incident(incident, 'observing', now)
            self.summary = '압박 완화 확인 중 · API 호출 없음'
            return None
        if self.reuse:
            for skill in self.store.skills(active_only=True):
                if skill['id'] in data['tried_skills'] or skill['context'] != data['context']:
                    continue
                if now - skill['updated'] > self.ttl:
                    self.store.expire_skill(skill['id'],now)
                    continue
                if not self.tools.skill_applicable(skill['template']):
                    continue
                template = skill['template']
                try:
                    request = self.tools.propose(**{key: template[key] for key in ('action', 'parameters', 'reason', 'expected_effect', 'rollback')})
                except (ValueError, KeyError, OSError):
                    continue
                attempt = self.store.new_attempt(incident['id'], request['request_id'], skill['id'], 'skill', now)
                data['attempt'] = attempt['id']
                data['tried_skills'].append(skill['id'])
                self.store.update_incident(incident, 'awaiting_approval', now)
                self.summary = '저장된 스킬 재사용 · API 호출 없음 · 로컬 승인 대기'
                self.store.event('스킬 재사용 승인 대기', skill['title']+'\n새 승인 후 실행하고 결과를 다시 검증합니다. API를 호출하지 않았습니다.', now)
                return None
        # A bounded local strategy can bootstrap a real skill without spending on a model.
        local=getattr(self.tools,'propose_local_reclaim',None)
        if local and not data.get('local_reclaim_tried') and (data.get('last_failure') or {}).get('action')!='reclaim_user_unit':
            from .spending import SpendingGuard
            if SpendingGuard.pressure_warrants_payment(observation):
                data['local_reclaim_tried']=True
                request=local()
                self.store.update_incident(incident,'selecting',now)
                if request:
                    attempt=self.store.new_attempt(incident['id'],request['request_id'],source='local',now=now)
                    data['attempt']=attempt['id']
                    self.store.update_incident(incident,'awaiting_approval',now)
                    self.store.event('무료 로컬 대응 승인 대기','보호되지 않은 전용 앱 cgroup의 최대 256 MiB 페이지 회수입니다. AI를 호출하지 않았으며 실행 후 같은 기준으로 검증·학습합니다.',now)
                    self.summary='로컬 페이지 회수 · API 호출 없음 · 승인 대기'
                    return None
        signature = hashlib.sha256(canonical(data['context']).encode()).hexdigest()
        cached = self.store.negative(signature, now)
        if not force and not data.get('skill_failed') and cached and not self.worse(observation, cached):
            self.store.update_incident(incident, 'observing', now)
            self.summary = '최근 동일 조건에서 변경 불필요 · API 재호출 생략'
            return None
        if data['ai_count'] >= self.max_ai:
            self.store.update_incident(incident, 'blocked', now)
            self.summary = '이번 압박의 AI 호출 상한 · 로컬 감시 유지'
            return None
        if not allow_ai:
            self.store.update_incident(incident, 'selecting', now)
            self.summary = '진행 중인 조사 완료 대기 · 중복 API 호출 없음'
            return None
        data['ai_count'] += 1
        data['ai_at'] = now
        data['last_ai_observation'] = observation
        data['signature'] = signature
        self.store.update_incident(incident, 'analyzing', now)
        self.summary = '일치하는 유효 스킬이 없어 AI 조사 요청'
        self.store.event('AI 대체 조사', ('저장된 스킬 실패 후 재계획' if data.get('skill_failed') else '현재 조건에 적용할 스킬 없음')+f" · 이번 압박 {data['ai_count']}/{self.max_ai}회", now)
        return {'incident_id': incident['id'], 'memory': observation, 'context': data['context'],
                'failed_attempt': data.get('last_failure'), 'app_preferences': preferences}

    def complete_ai(self, incident_id, outcome, now=None):
        now = time.time() if now is None else now
        with self.store.path.with_suffix('.coordinator.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            incident = self.store.active_incident(self.store.boot())
            if not incident or incident['id'] != incident_id or incident['state'] != 'analyzing':
                if outcome.get('request_id'):
                    self.store.cancel_pending(outcome['request_id'])
                if outcome.get('session_id'):
                    from .spending import SpendingGuard
                    SpendingGuard(self.store,{}).finish(outcome['session_id'],'unproductive','조사 중 압박 해소 또는 대상 변경')
                return
            data = incident['data']
            if outcome.get('kind') == 'proposal':
                if outcome.get('session_id'):data['paid_session_id']=outcome['session_id']
                attempt = self.store.new_attempt(incident_id, outcome['request_id'], source='ai', now=now)
                data['attempt'] = attempt['id']
                self.store.update_incident(incident, 'awaiting_approval', now)
                self.summary = '새 대응 제안 · 승인 후 효과 검증 예정'
            else:
                state = 'blocked' if outcome.get('kind') in ('error', 'disabled', 'cancelled') else 'observing'
                if state=='blocked':data['blocked_reason']=outcome.get('summary','AI 사용 불가 · 추가 호출 중지')
                self.store.update_incident(incident, state, now)
                if state == 'observing':
                    self.store.set_negative(data['signature'], data['last_ai_observation'], now + self.no_action_ttl)
                self.summary = data.get('blocked_reason') if state=='blocked' else '추가 변경 제안 없음 · 같은 압박에서 반복 호출하지 않음'

    def _attempt(self, incident, attempt, observation):
        now = observation['observed_at']
        data = incident['data']
        change = self.store.change(attempt['change_id'])
        if not change:
            return self._failed(incident, attempt, observation, '승인 요청을 찾을 수 없음')
        if change['state'] == 'pending' and data['calm_samples'] >= self.stable:
            self.store.cancel_pending(attempt['change_id'])
            self.store.update_attempt(attempt, 'cancelled')
            self._resolve(incident, now, '승인 전 압박 해소 · 제안 취소, 스킬 저장 안 함')
            return True
        if change['state']=='running':
            execution=self.store.execution(attempt['change_id'])
            if now-(execution['started'] if execution else change['created'])>120:
                self.store.update_attempt(attempt,'inconclusive')
                self._paid_outcome(incident,False,'실행 결과를 확인할 수 없음')
                data['blocked_reason']='실행 완료를 확인하지 못함 · 조회 후 수동 확인 필요'
                self.store.update_incident(incident,'blocked',now)
                self.summary=data['blocked_reason']
                return True
        if change['state'] in ('pending', 'approved', 'running'):
            self.summary = {'skill':'저장된 스킬','local':'무료 로컬 대응'}.get(attempt['source'],'AI 대응')
            self.summary += ' · 승인/실행 대기 · 추가 API 호출 없음'
            self.store.update_incident(incident, 'awaiting_approval', now)
            return True
        if change['state'] in ('rejected', 'expired', 'cancelled'):
            self.store.update_attempt(attempt, 'cancelled')
            self._paid_outcome(incident,False,'승인 거부 또는 만료')
            self.store.update_incident(incident, 'blocked', now)
            self.summary = '거부·만료된 대응은 실행·학습·API 재요청하지 않음'
            return True
        if change['state'] == 'failed':
            if (change['result'] or {}).get('outcome_unknown') or (change['result'] or {}).get('exit_code') in (126, 127):
                self.store.update_attempt(attempt, 'inconclusive')
                self._paid_outcome(incident,False,'권한 거부 또는 실행 결과 불명확')
                self.store.update_incident(incident, 'blocked', now)
                self.summary = '권한 거부 또는 실행 결과 불명확 · 자동 재시도 중지'
                return True
            return self._failed(incident, attempt, observation, '명령 실행 실패')
        execution = self.store.execution(attempt['change_id'])
        if not execution or execution['finished'] is None:
            return self._failed(incident, attempt, observation, '실행 전 측정 근거 없음 · 학습 제외')
        baseline = execution['baseline']
        if not self.kind(baseline) or self.tools.reusable_template(change['payload']) is None:
            self.store.update_attempt(attempt, 'not_learnable')
            self._paid_outcome(incident,False,'실행 전 압박 없음 또는 학습 대상이 아닌 행동')
            self.store.event('스킬 저장 제외', '실행 직전 실제 압박이 없었거나 반복 가능한 메모리 행동이 아닙니다.', now)
            self.store.update_incident(incident, 'observing', now)
            data['attempt'] = None
            self.store.update_incident(incident, 'observing', now)
            self.summary = '스킬 저장 조건 미충족 · 상태 관측 유지'
            return True
        metrics = attempt['data']
        metrics.setdefault('samples', [])
        metrics.setdefault('hazard', False)
        survived = protected_survived(baseline.get('protected_processes'))
        oom_known = baseline.get('oom_kills') is not None and observation.get('oom_kills') is not None
        if survived is not True or not oom_known or observation['boot_id'] != baseline['boot_id'] or observation['oom_kills'] > baseline['oom_kills']:
            metrics['hazard'] = True
        elapsed = now - execution['finished']
        if elapsed >= 2 and (not metrics['samples'] or metrics['samples'][-1]['observed_at'] != now):
            required_gain=self.gain
            target_reclaimed=True
            if change['payload']['action']=='reclaim_user_unit':
                required_gain=min(self.gain,change['payload']['parameters']['mib']/2)
                before_target=baseline.get('action_metrics')
                after_target=self.tools.action_metrics(change['payload'])
                target_reclaimed=bool(before_target and after_target and (before_target['memory_current']-after_target['memory_current'])/1024**2>=required_gain)
            recovered = observation['available_mib'] - baseline['available_mib'] >= required_gain
            stall_relief = ((baseline.get('psi_full_avg10') or 0) >= 1 and (observation.get('psi_full_avg10') or 0) <= baseline['psi_full_avg10'] / 2) or ((baseline.get('psi_some_avg10') or 0) >= 2 and (observation.get('psi_some_avg10') or 0) <= baseline['psi_some_avg10'] / 2)
            metrics['samples'].append({'observed_at': now, 'available_mib': observation['available_mib'], 'psi_full_avg10': observation.get('psi_full_avg10'), 'good': self.recovered_for_learning(observation) and target_reclaimed and (recovered or stall_relief)})
            metrics['samples'] = metrics['samples'][-20:]
        self.store.update_attempt(attempt, 'verifying')
        self.store.update_incident(incident, 'verifying', now)
        self.summary = '실행 후 회복·PSI·OOM·보호 앱 생존 검증 중 · API 호출 없음'
        stable = len(metrics['samples']) >= self.stable and all(s['good'] for s in metrics['samples'][-self.stable:])
        if elapsed >= self.verify_seconds and stable and not metrics['hazard']:
            template = self.tools.reusable_template(change['payload'])
            if template and self.tools.effect_applied(template):
                self.store.update_attempt(attempt, 'succeeded')
                if attempt['skill_id']:
                    self.store.skill_result(attempt['skill_id'], True, now)
                    self.store.event('스킬 재사용 성공', '여러 표본에서 회복을 확인했습니다. AI를 호출하지 않고 대응을 마쳤습니다.', now)
                else:
                    title = TITLES[template['action']]
                    self.store.learn(title, template, data['context'], now)
                    self.store.event('검증된 대응 스킬 저장', title+f"\n실행 전 가용 {baseline['available_mib']:.0f} MiB → 현재 {observation['available_mib']:.0f} MiB. 연속 {self.stable}개 표본과 보호 앱 생존을 확인했습니다.", now)
                self._paid_outcome(incident,True,'실행 후 메모리 회복과 스킬 학습 검증 완료')
                self._resolve(incident, now, '회복 검증 완료 · 다음에는 이 스킬부터 확인')
                return True
        if metrics['hazard'] or elapsed >= self.verify_timeout:
            reason = 'OOM/보호 앱 종료 또는 검증 정보 부족' if metrics['hazard'] else '검증 시간 내 지속적 회복을 확인하지 못함'
            return self._failed(incident, attempt, observation, reason)
        return True

    def _failed(self, incident, attempt, observation, reason):
        now = observation['observed_at']
        attempt['data']['failure_reason']=reason
        self.store.update_attempt(attempt, 'failed')
        self._paid_outcome(incident,False,reason)
        if attempt['skill_id']:
            self.store.skill_result(attempt['skill_id'], False, now)
        data = incident['data']
        data['attempt'] = None
        data['skill_failed'] = bool(attempt['skill_id'])
        change=self.store.change(attempt['change_id']) or {}
        data['last_failure'] = {'reason': reason, 'source': attempt['source'], 'metrics': attempt['data'], 'action':change.get('payload',{}).get('action'),'parameters':change.get('payload',{}).get('parameters'),'execution_result':change.get('result')}
        self.store.update_incident(incident, 'selecting', now)
        self.store.event('스킬 비활성화' if attempt['skill_id'] else '대응 효과 미확인 · 저장 제외', reason+'\n압박이 계속되면 유효한 다른 스킬을 확인하고 AI로 대체 조사합니다.', now)
        self.summary = reason
        return False

    def _resolve(self, incident, now, reason):
        if not reason.startswith('회복 검증 완료'):self._paid_outcome(incident,False,reason)
        self.store.update_incident(incident, 'resolved', now)
        self.store.event('메모리 압박 대응 종료', reason, now)
        self.danger_samples = 0
        self.summary = reason

    def _paid_outcome(self,incident,verified,reason):
        session_id=incident['data'].pop('paid_session_id',None)
        if session_id:
            from .spending import SpendingGuard
            SpendingGuard(self.store,{}).finish(session_id,'verified' if verified else 'unproductive',reason)
