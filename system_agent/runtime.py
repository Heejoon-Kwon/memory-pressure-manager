import json
import time
from concurrent.futures import ThreadPoolExecutor
from .store import Store
from .tools import LinuxTools, run


def monitor(owner):
    # Import lazily to retain a lightweight monitor without API access.
    from probe import STATE,RUNTIME,atomic_json,overrides,snapshot
    from build_info import BUILD
    store=Store(STATE/'system-agent.sqlite3'); tools=LinuxTools(store,owner.config)
    pool=ThreadPoolExecutor(max_workers=1); future=None; next_analysis=0
    cfg=owner.config.get('system_agent',{})
    interval=max(30,int(cfg.get('analysis_interval_seconds',300)))
    runner=None
    inventory=[]; next_inventory=0
    revision=store.change_revision()
    previous_level=None; last_notice=-1000
    try:
        while not owner.stop.is_set():
            now=time.monotonic(); sample=owner.watch.sample()
            level=owner.early.classify(sample,owner.analysis.pressure(sample),now)
            if now>=next_inventory:
                inventory=owner.analysis.applications();next_inventory=now+5
            priorities=overrides()
            if level!='normal' and level!=previous_level and now-last_notice>=60:
                run(['notify-send','메모리 관리 · '+('위험' if level=='critical' else '주의'),f'가용 메모리 {sample.available_percent:.1f}% · 시스템 변경은 관리창 승인 후 실행됩니다.'])
                last_notice=now
            previous_level=level
            # Never publish kernel-protection/reclaim/close commands from this monitor.
            current_revision=store.change_revision()
            changed=current_revision != revision
            if cfg.get('enabled',True) and ((level!='normal' and now>=next_analysis) or changed) and (future is None or future.done()):
                if runner is None:
                    from .runner import Runner
                    runner=Runner(store,tools,owner.config,STATE)
                future=pool.submit(runner.run,{'level':level,'memory':snapshot(sample),'approved_change_finished':changed,'app_preferences':[{'name':a.name,'priority':priorities.get(a.key,500),'protected':priorities.get(a.key,500)==0} for a in inventory if a.managed]},owner.stop)
                revision=current_revision
                next_analysis=now+interval
            status='조회·분석 모드 · 시스템 변경은 승인 후 실행'
            if future and not future.done(): status='AI가 Linux 도구로 원인 조사 중'
            pending=store.pending()
            ai_state='시스템 에이전트 꺼짐' if not cfg.get('enabled',True) else '압박 감지 시 조사'
            if runner:
                ai_state='오류 후 API 중지 · 이력 확인' if runner.disabled else ('API 키 또는 월 예산 확인' if not runner.key or runner.budget.limit<=0 else '조사 대기')
            if future and not future.done():ai_state='Linux 도구로 조사 중'
            atomic_json(RUNTIME/'status.json',{**snapshot(sample),'usage':round(100-sample.available_percent),
              'timestamp':time.time(),'build':BUILD,'source_dir':str(__import__('pathlib').Path(__file__).resolve().parents[1]),
              'config_path':str(getattr(owner,'config_path',__import__('pathlib').Path(__file__).resolve().parents[1]/'config.yml')),
              'pid':__import__('os').getpid(),'cost_micro':owner.budget.monthly()['estimated_microusd'],
              'level':level,'status':status,'ai_status':f'{ai_state} · 변경 승인 대기 {len(pending)}건', 'protected_scopes':0,
              'learned_skills':0,'optimization_status':'자동 종료·회수·커널 변경 중지 · 승인 필요',
              'pending_changes':len(pending),'apps':[{'id':a.key,'name':a.name,'rss_mib':round(a.rss/1024**2),
                'priority':priorities.get(a.key,500) if a.managed else 0,'eligible':False,
                'blocked_reason':'approval_required' if a.managed else 'system_process'} for a in inventory]})
            owner.stop.wait(owner.interval)
    finally:
        pool.shutdown(wait=False,cancel_futures=True)
