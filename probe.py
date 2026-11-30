"""Run Probe's watch, analysis and response loop."""
import argparse
import fcntl
import json
import logging
import math
import os
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import yaml

from agents import (APP_NAMES, MIB, AnalysisAgent, OOMPreference, ResponseAgent,
                    WatchAgent, get_process, priority)
from budget import Budget, BudgetExceeded
from model_pricing import rates_for
from history import initialize, record
from priorities import read_priorities
from response_status import explain
from tab_response import TabResponse
from build_info import BUILD
from memory_knowledge import retrieve
from memory_reclaim import ReclaimResponse
from early_pressure import EarlyPressure
from protection_client import publish, status as protection_status

LOG = logging.getLogger('probe')
STATE = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'probe'
RUNTIME = Path(os.environ.get('XDG_RUNTIME_DIR') or os.environ.get('XDG_CACHE_HOME')
               or Path.home() / '.cache') / 'probe'


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f'사용자 전용 폴더가 필요합니다: {path}')


def atomic_json(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def overrides():
    return {k: v for k, v in read_priorities(STATE / 'priorities.json').items() if k in APP_NAMES or (k.startswith('process:') and len(k) == 28)}


class Skills:
    """Store local reclaim rules separately from non-executable termination evidence."""
    def __init__(self, database):
        self.database = database
        self.matches = {}
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE IF NOT EXISTS app_labels (id TEXT PRIMARY KEY, name TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS outcomes (app TEXT PRIMARY KEY, successes INTEGER, failures INTEGER, gain_mib REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS skills (scenario TEXT PRIMARY KEY, app TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS termination_records (scenario TEXT, app TEXT, PRIMARY KEY(scenario,app))')
            db.execute("INSERT OR IGNORE INTO termination_records SELECT scenario,app FROM skills WHERE app NOT IN ('reclaim_cgroup','chrome_tab_highest_priority')")
            db.execute("DELETE FROM skills WHERE app NOT IN ('reclaim_cgroup','chrome_tab_highest_priority')")

    def get(self, scenario, candidates):
        # App termination outcomes are evidence, never executable learned skills.
        return None

    def save(self, scenario, key):
        self.matches.pop(scenario, None)
        with sqlite3.connect(self.database) as db:
            if key in ('reclaim_cgroup','chrome_tab_highest_priority'):
                db.execute('INSERT OR REPLACE INTO skills VALUES (?,?)', (scenario, key))
            else:
                db.execute('INSERT OR IGNORE INTO termination_records VALUES (?,?)', (scenario,key))

    def record_outcome(self, key, success, gain):
        with sqlite3.connect(self.database) as db:
            db.execute('INSERT INTO outcomes VALUES (?,?,?,?) ON CONFLICT(app) DO UPDATE SET successes=successes+excluded.successes, failures=failures+excluded.failures, gain_mib=(gain_mib+excluded.gain_mib)/2',
                       (key,int(success),int(not success),max(0,gain)))

    def rank(self, candidates):
        with sqlite3.connect(self.database) as db:
            results={key:(ok,bad,gain) for key,ok,bad,gain in db.execute('SELECT * FROM outcomes')}
        def score(app):
            ok,bad,gain=results.get(app.key,(0,0,0))
            return (-(ok+1)/(ok+bad+2), -max(gain,app.rss/MIB*.1), -app.rss, app.key)
        return sorted(candidates,key=score)

    def count(self):
        with sqlite3.connect(self.database) as db:
            return db.execute('SELECT COUNT(*) FROM skills').fetchone()[0]

    def discard(self, scenario):
        with sqlite3.connect(self.database) as db:
            db.execute('DELETE FROM skills WHERE scenario IN (?,?)', (scenario, self.matches.pop(scenario, scenario)))


class Advisor:
    """One bounded, structured API call per unseen pressure episode."""
    def __init__(self, settings, budget):
        self.model = settings.get('model') or 'gpt-6-luna'
        self.key = settings.get('api_key') or os.environ.get('OPENAI_API_KEY', '')
        self.budget = budget

    @property
    def enabled(self):
        return bool(self.model and self.key and self.budget.limit and not getattr(self, 'failed', False))

    def advise(self, telemetry, candidates):
        from openai import OpenAI

        choices = [item['id'] for item in candidates]
        if not self.enabled or not choices:
            return None
        instructions = ('Choose one listed permitted memory-recovery action or low-priority application, '
                        'or choose none. Only the listed identifiers may be returned. '
                        'Use observed pressure and provided resource data; tab RSS may be unavailable. '
                        'You cannot execute actions or provide commands.')
        evidence = []
        with sqlite3.connect(self.budget.path) as db:
            try:
                rows = db.execute("SELECT kind, details FROM history WHERE kind IN ('skill_saved','recovery_failed','action_cancelled') ORDER BY id DESC LIMIT 12").fetchall()
                evidence = [{'outcome':kind, 'measurement':json.loads(details)} for kind,details in rows]
            except sqlite3.Error:
                pass
        payload = json.dumps({'history_evidence': evidence, 'memory': telemetry, 'eligible_apps': candidates, 'reference_policy': retrieve(candidates)}, ensure_ascii=False)
        schema = {'type': 'object', 'properties': {'app': {'type': 'string',
                   'enum': ['none', *choices]}}, 'required': ['app'], 'additionalProperties': False}
        input_rate, output_rate = rates_for(self.model)
        estimate = math.ceil((len(payload.encode()) + len(instructions.encode())
                              + len(json.dumps(schema)) + 4096) * input_rate + 300 * output_rate)
        reservation = self.budget.reserve(estimate)
        with OpenAI(api_key=self.key, max_retries=0, timeout=8) as client:
            response = client.responses.create(
                model=self.model, instructions=instructions, input=payload,
                max_output_tokens=300, store=False,
                text={'format': {'type': 'json_schema', 'name': 'probe_choice',
                                 'strict': True, 'schema': schema}})
        if response.usage is None:
            raise RuntimeError('API 사용량을 확인하지 못했습니다')
        usage = response.usage
        self.budget.finalize(reservation, math.ceil(usage.input_tokens * input_rate
                             + usage.output_tokens * output_rate), usage.input_tokens, usage.output_tokens)
        selected = json.loads(response.output_text)['app']
        return selected if selected in (*choices, 'none') else None


def notify(message):
    LOG.info('%s', message)
    try:
        subprocess.run(('notify-send', 'Memory Pressure Manager', message), timeout=2, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def scenario_for(sample, previous, candidates):
    if sample.full is None:
        pressure = 'psi-unavailable'
    else:
        pressure = 'stall' if sample.full >= 2 else 'low-available'
    swap_io = previous is not None and (sample.swap_in > previous.swap_in or sample.swap_out > previous.swap_out)
    return json.dumps([pressure, swap_io, sorted(app.key for app in candidates)])


def same_candidates(first, second):
    return json.loads(first)[2] == json.loads(second)[2]


def snapshot(sample):
    return {'available_mib': round(sample.available / MIB), 'total_mib': round(sample.total / MIB),
            'swap_used_mib': round(sample.swap_used / MIB), 'psi_some_avg10': sample.some,
            'psi_full_avg10': sample.full}


def recovery_verified(before, after, critical_percent, exited):
    gain = max(32 * MIB, int(before.total * .002))
    return (exited and after.available - before.available >= gain
            and (after.full is None or after.full <= (before.full or 0) + .5))


class Probe:
    def __init__(self, config, database):
        self.config = config
        cfg = config.get('watch', {})
        self.interval = int(cfg.get('interval_seconds', 5))
        self.threshold = float(cfg.get('critical_available_percent', 8))
        confirm = int(cfg.get('consecutive_samples', 3))
        self.verify_seconds = int(cfg.get('verification_seconds', 25))
        self.cooldown = int(cfg.get('cooldown_seconds', 90))
        self.allow_force = bool(cfg.get('allow_force_kill', True))
        self.force_after = int(cfg.get('force_kill_after_seconds', 8))
        if not 2 <= self.force_after <= 60:
            raise ValueError('force_kill_after_seconds는 2~60초여야 합니다')
        if not (2 <= self.interval <= 60 and 3 <= self.threshold <= 20 and 2 <= confirm <= 10
                and self.interval <= self.verify_seconds <= 120 and self.cooldown >= 60):
            raise ValueError('watch 설정 범위를 확인하세요')
        self.database = database
        initialize(database)
        self.watch = WatchAgent()
        self.analysis = AnalysisAgent(self.threshold, confirm)
        self.early = EarlyPressure(config)
        self.protection = OOMPreference() if cfg.get('systemd_oom_preference', True) else None
        self.skills = Skills(database)
        ai = config.get('openai', {})
        self.budget = Budget(database, round(float(ai.get('monthly_budget_usd', 0)) * 1_000_000))
        self.advisor = Advisor(ai, self.budget)
        self.automatic_analysis = ai.get('automatic_analysis', False) is True
        self.stop = threading.Event()
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.tab_response = TabResponse(self, RUNTIME)
        self.reclaim_response = ReclaimResponse(self, config)

    def event(self, kind, details):
        try:
            record(self.database, kind, details)
            if kind in ('skill_saved','action_effective','recovery_failed') and hasattr(self,'skills'):
                self.skills.record_outcome(details['app'], kind in ('skill_saved','action_effective'), details.get('after_mib',0)-details.get('before_mib',0))
        except (sqlite3.Error, OSError):
            LOG.warning("대응 이력을 저장하지 못했습니다")

    def ask_advisor(self, scenario, telemetry, candidates):
        self.event("ai_request", {"scenario": scenario, "memory": telemetry, "candidates": candidates, "model": self.advisor.model, "sources": [d["source"] for d in retrieve(candidates)]})
        try:
            choice = self.advisor.advise(telemetry, candidates)
        except Exception as exc:
            self.advisor.failed = True
            self.event("ai_error", {"scenario": scenario, "error": type(exc).__name__})
            raise
        self.planned_choice = choice
        self.event("ai_proposal", {"scenario": scenario, "app": choice, "model": self.advisor.model})
        return choice

    def run(self):
        from system_agent.runtime import monitor
        return monitor(self)

    def close(self):
        self.stop.set()
        (RUNTIME / 'status.json').unlink(missing_ok=True)
        (RUNTIME / 'protection.json').unlink(missing_ok=True)
        if self.protection:
            self.protection.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config.yml')
    parser.add_argument('--diagnose', action='store_true', help='민감정보 없이 설정 및 대응 조건 확인 (API 호출 없음)')
    parser.add_argument('--check-ai', action='store_true', help='예산 안에서 소액 OpenAI 테스트 호출; 앱 종료 없음')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    os.umask(0o077)
    private_directory(STATE)
    private_directory(RUNTIME)
    path = Path(args.config).expanduser()
    config = {}
    if path.exists():
        with path.open() as file:
            st = os.fstat(file.fileno())
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                parser.error('설정 파일 권한을 chmod 600으로 바꾸세요')
            config = yaml.safe_load(file) or {}
    if args.check_ai:
        ai = config.get('openai', {})
        budget = Budget(STATE / 'probe.sqlite3', round(float(ai.get('monthly_budget_usd', 0)) * 1_000_000))
        advisor = Advisor(ai, budget)
        if not advisor.enabled:
            print('AI 테스트 불가: API 키와 0보다 큰 월 예산을 확인하세요.')
            raise SystemExit(1)
        before = budget.monthly()
        initialize(STATE / 'probe.sqlite3')
        try:
            result = advisor.advise({'available_mib': 1024, 'total_mib': 16384},
                                    [{'id': 'test_app', 'rss_mib': 256}])
            if result not in ('none', 'test_app'):
                raise ValueError('AI 응답 형식 오류')
        except Exception as exc:
            record(STATE / 'probe.sqlite3', 'ai_test_failed', {'model': advisor.model, 'error': type(exc).__name__})
            print('AI 테스트 실패:', type(exc).__name__)
            print('키 값은 출력하지 않습니다. 위 오류 유형과 서비스 로그를 확인하세요.')
            raise SystemExit(1)
        after = budget.monthly()
        record(STATE / 'probe.sqlite3', 'ai_test_success', {'model': advisor.model})
        print('AI API 테스트 성공 · 모델:', advisor.model)
        print('테스트 응답:', result, '· 앱 종료 없음')
        print('이번 달 로컬 추정 사용액: $%.6f (테스트 전 $%.6f)' %
              (after['estimated_microusd'] / 1e6, before['estimated_microusd'] / 1e6))
        print('실제 청구액은 로컬 추정치와 다를 수 있습니다.')
        return
    if args.diagnose:
        from diagnostics import inspect
        result = inspect(config, overrides(), STATE / 'probe.sqlite3')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    with (RUNTIME / 'guard.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error('Memory Pressure Manager가 이미 실행 중입니다')
        guard = Probe(config, STATE / 'probe.sqlite3')
        guard.config_path = path.resolve()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: guard.stop.set())
        try:
            guard.run()
        finally:
            guard.close()


if __name__ == '__main__':
    main()
