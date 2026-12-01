"""Local-only diagnosis. No pricing lookup, model SDK or network request."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import psutil
from build_info import BUILD


def _connect(path):
    return sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True, timeout=3)


def _counts(db, table, column):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return {}
    return dict(db.execute(f'SELECT {column},COUNT(*) FROM {table} GROUP BY {column}').fetchall())


def diagnose(config, state, runtime, config_path):
    project = Path(__file__).resolve().parents[1]
    ai = config.get('openai', {})
    result = {
        'network_requests': 0, 'installed_build': BUILD, 'installed_source': str(project),
        'config_path': str(Path(config_path).expanduser().resolve()),
        'configured_model':ai.get('model') or 'gpt-6-luna',
        'api_key_configured': bool(ai.get('api_key') or os.environ.get('OPENAI_API_KEY')),
        'automatic_analysis_configured': ai.get('automatic_analysis') is True,
        'running_instance': None, 'flow': {}, 'recent_attempts': [], 'automatic_spending': {},
        'local_usage': {}, 'diagnosis': [],
    }
    try:
        status = json.loads((runtime / 'status.json').read_text())
        live = time.time() - status.get('timestamp', 0) <= 75
        result['running_instance'] = {key: status.get(key) for key in ('build', 'source_dir', 'config_path', 'status', 'automatic_ai_enabled', 'automatic_ai_paused')}
        result['running_instance']['fresh'] = live
        result['running_build_matches'] = live and status.get('build') == BUILD
        result['running_source_matches'] = status.get('source_dir') == str(project)
        result['running_config_matches'] = status.get('config_path') == result['config_path']
    except (OSError, ValueError):
        result['running_build_matches'] = False
    try:
        command = subprocess.run(['systemctl', '--user', 'show', 'memory-pressure-manager.service', '-p', 'ExecStart', '--value'], capture_output=True, text=True, timeout=2)
        result['service_uses_this_checkout'] = str(project / 'memory_pressure_manager.py') in command.stdout if command.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        result['service_uses_this_checkout'] = None
    result['agent_processes']=[]
    for proc in psutil.process_iter(['pid','cmdline','uids']):
        try:
            if proc.pid==os.getpid() or proc.info['uids'].real!=os.getuid():continue
            args=proc.info['cmdline'] or []
            script=next((arg for arg in args[:4] if Path(arg).name in ('probe.py','memora.py','memory_pressure_manager.py')),None)
            if script:
                config_arg=args[args.index('--config')+1] if '--config' in args and args.index('--config')+1<len(args) else None
                result['agent_processes'].append({'pid':proc.pid,'script':script,'config_path':config_arg})
        except (psutil.Error,TypeError,ValueError):continue
    path = state / 'system-agent.sqlite3'
    if path.is_file():
        try:
            with _connect(path) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ('changes', 'attempts', 'learned_skills', 'paid_sessions'):
                    result['flow'][table] = _counts(db, table, 'state')
                if 'agent_metadata' in tables:
                    row = db.execute("SELECT value FROM agent_metadata WHERE key='automatic_ai_stop'").fetchone()
                    if row:
                        result['automatic_spending'] = json.loads(row[0])
                if {'attempts', 'changes', 'executions'} <= tables:
                    rows = db.execute('''SELECT a.source,a.state,a.created,a.data,c.state,c.payload,e.baseline
FROM attempts a LEFT JOIN changes c ON c.id=a.change_id LEFT JOIN executions e ON e.change_id=a.change_id
ORDER BY a.created DESC LIMIT 8''').fetchall()
                    for source, status, created, data, change_status, payload, baseline in rows:
                        data = json.loads(data or '{}'); plan = json.loads(payload or '{}'); before = json.loads(baseline or '{}')
                        samples = data.get('samples') or []
                        result['recent_attempts'].append({
                            'source': source, 'state': status, 'created': created,
                            'action': plan.get('action'), 'change_state': change_status,
                            'failure_reason': data.get('failure_reason'), 'hazard': data.get('hazard'),
                            'before_available_mib': before.get('available_mib'),
                            'last_available_mib': samples[-1].get('available_mib') if samples else None,
                            'verification_samples': len(samples),
                        })
                if 'paid_sessions' in tables:
                    result['automatic_spending']['analyses'] = dict(db.execute('SELECT mode,COUNT(*) FROM paid_sessions GROUP BY mode'))
                    result['automatic_spending']['provider_requests'] = db.execute('SELECT COALESCE(SUM(calls),0) FROM paid_sessions').fetchone()[0]
        except (sqlite3.Error, ValueError):
            result['diagnosis'].append('학습 이력을 읽을 수 없습니다. 설정·프롬프트·키 값은 진단에 포함하지 않았습니다.')
    usage = state / 'probe.sqlite3'
    if usage.is_file():
        try:
            with _connect(usage) as db:
                result['local_usage']['request_states'] = _counts(db, 'usage', 'status')
                total, pending = db.execute("SELECT COALESCE(SUM(COALESCE(actual,reserved)),0),COALESCE(SUM(CASE WHEN status='pending' THEN reserved ELSE 0 END),0) FROM usage").fetchone()
                result['local_usage'].update(estimated_usd=total / 1e6, unknown_usage_reserved_usd=pending / 1e6)
        except sqlite3.Error:
            pass
    skills = result['flow'].get('learned_skills', {}).get('active', 0)
    changes = result['flow'].get('changes', {})
    attempts = result['flow'].get('attempts', {})
    if not skills:
        if not changes.get('complete', 0):
            result['diagnosis'].append('실행 완료된 변경이 없습니다. 조회·분석 응답만으로는 스킬이 생기지 않습니다. 승인 대기/거부/만료 수를 확인하세요.')
        elif not attempts:
            result['diagnosis'].append('실행된 변경은 있지만 학습에 연결된 대응 이력이 없습니다. 독립 MCP 제안 또는 다른 실행 경로인지 확인해야 합니다.')
        else:
            result['diagnosis'].append('학습에 연결된 실행 이력은 있으나 검증된 활성 스킬이 없습니다. 최근 대응의 실패 이유·표본 수·OOM/보호 앱 지표를 확인하세요.')
    if result['running_instance'] and not result['running_build_matches']:
        result['diagnosis'].append('현재 체크아웃과 실행 빌드가 다르거나 실행 상태가 오래됐습니다. 설치 경로와 서비스 재시작을 확인하세요.')
    if result['service_uses_this_checkout'] is False or (result['running_instance'] and result.get('running_source_matches') is False):
        result['diagnosis'].append('서비스/실행 프로세스가 현재 폴더와 다른 설치 경로를 사용합니다. 현재 폴더를 수정해도 그 프로세스에는 적용되지 않습니다.')
    if result['running_instance'] and result.get('running_config_matches') is False:
        result['diagnosis'].append('실행 프로그램과 진단 명령이 서로 다른 config.yml을 사용합니다.')
    if len(result['agent_processes'])>1:result['diagnosis'].append('여러 에이전트 실행 프로세스가 발견됐습니다. 각 설치 경로를 확인하세요.')
    if not result['automatic_analysis_configured']:
        result['diagnosis'].append('자동 유료 API 호출은 꺼져 있습니다. 로컬 감시와 스킬 재사용은 유지됩니다.')
    return result
