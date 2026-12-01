"""Observe locally; coordinate verified skills before submitting any paid AI work."""
import os
from pathlib import Path
import time
from concurrent.futures import ThreadPoolExecutor
from .store import Store
from .tools import LinuxTools, run
from .telemetry import observe
from .skills import Coordinator
from .spending import SpendingGuard


def monitor(owner):
    from probe import STATE, RUNTIME, atomic_json, overrides, snapshot
    from build_info import BUILD
    store = Store(STATE / 'system-agent.sqlite3')
    tools = LinuxTools(store, owner.config)
    coordinator = Coordinator(store, tools, owner.config)
    spending = SpendingGuard(store, owner.config)
    pool = ThreadPoolExecutor(max_workers=1)
    future = None
    request = None
    runner = None
    inventory = []
    next_inventory = 0
    previous = None
    previous_level = None
    last_notice = -1000
    # An interrupted paid request is not repeated silently after a restart.
    interrupted = store.active_incident(store.boot())
    if interrupted and interrupted['state'] == 'analyzing':
        store.update_incident(interrupted, 'blocked', time.time())
        store.event('중단된 AI 조사', '서버 재시작으로 응답을 확인하지 못했습니다. 자동 재요청하지 않습니다.')
    try:
        while not owner.stop.is_set():
            now = time.monotonic()
            sample = owner.watch.sample()
            observation = observe(sample, previous)
            previous = observation
            level = owner.early.classify(sample, owner.analysis.pressure(sample), now)
            if now >= next_inventory:
                inventory = owner.analysis.applications()
                next_inventory = now + 5
            priorities = overrides()
            preferences = [{'name': a.name, 'priority': priorities.get(a.key, 500), 'protected': priorities.get(a.key, 500) == 0} for a in inventory if a.managed]
            if level != 'normal' and level != previous_level and now - last_notice >= 60:
                run(['notify-send', '메모리 관리 · ' + ('위험' if level == 'critical' else '주의'),
                     f'가용 메모리 {sample.available_percent:.1f}% · 실제 압박이면 저장된 스킬부터 확인합니다.'])
                last_notice = now
            previous_level = level
            if future and future.done():
                try:
                    outcome = future.result()
                except Exception as exc:
                    outcome = {'kind': 'error', 'summary': type(exc).__name__}
                    store.event('AI 조사 실행 오류', type(exc).__name__)
                coordinator.complete_ai(request['incident_id'], outcome)
                future = None
            guard_status=spending.status()
            allow_payment=spending.enabled and not guard_status['paused'] and not guard_status['pending_unverified_analysis']
            work = coordinator.tick(observation, preferences, allow_ai=future is None and allow_payment)
            if work:
                if runner is None:
                    from .runner import Runner
                    runner = Runner(store, tools, owner.config, STATE)
                request = work
                def analyze(trigger):
                    runner.run(trigger, owner.stop,mode='automatic')
                    return dict(runner.last_result)
                future = pool.submit(analyze, work)
            pending = store.pending()
            skills = store.skills(active_only=True)
            status = coordinator.summary
            if not spending.enabled:status += ' · 자동 API 꺼짐'
            elif guard_status['paused']:status += ' · 유료 분석 중지: '+guard_status['reason']
            if future and not future.done():
                status = '일치 스킬 없음/실패 · AI가 새 대응 조사 중'
            atomic_json(RUNTIME / 'status.json', {
                **snapshot(sample), 'usage': round(100 - sample.available_percent),
                'timestamp': time.time(), 'build': BUILD,
                'source_dir': str(Path(__file__).resolve().parents[1]),
                'config_path': str(getattr(owner, 'config_path', Path(__file__).resolve().parents[1] / 'config.yml')),
                'pid': os.getpid(), 'cost_micro': owner.budget.monthly()['estimated_microusd'],
                'automatic_ai_enabled':spending.enabled,'automatic_ai_paused':guard_status['paused'],
                'level': level, 'status': status, 'ai_status': f'자동 API {"꺼짐" if not spending.enabled else "중지" if guard_status["paused"] else "허용"} · 승인 대기 {len(pending)}건',
                'protected_scopes': 0, 'learned_skills': len(skills),
                'optimization_status': '시스템 변경은 매번 로컬 승인 · 실행 후 효과 검증',
                'pending_changes': len(pending),
                'apps': [{'id': a.key, 'name': a.name, 'rss_mib': round(a.rss / 1024 ** 2),
                          'priority': priorities.get(a.key, 500) if a.managed else 0,
                          'eligible': False, 'blocked_reason': 'approval_required' if a.managed else 'system_process'} for a in inventory],
            })
            owner.stop.wait(owner.interval)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
