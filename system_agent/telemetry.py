"""Small local observations; cumulative swap counters are never treated as rates."""
import time
from pathlib import Path
import psutil

MIB = 1024 ** 2


def read_counter(name):
    try:
        for line in Path('/proc/vmstat').read_text().splitlines():
            key, value = line.split()
            if key == name:
                return int(value)
    except (OSError, ValueError):
        pass
    return None


def boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return 'unknown'


def observe(sample=None, previous=None, now=None):
    if now is None:
        now = time.time()
    if sample is None:
        from agents import WatchAgent
        sample = WatchAgent().sample()
    result = {
        'observed_at': now, 'boot_id': boot_id(),
        'total_mib': sample.total / MIB,
        'available_mib': sample.available / MIB,
        'available_percent': sample.available_percent,
        'psi_some_avg10': sample.some, 'psi_full_avg10': sample.full,
        'swap_used_mib': sample.swap_used / MIB,
        'swap_in_bytes': sample.swap_in, 'swap_out_bytes': sample.swap_out,
        'swap_io_mib_per_second': None,
        'oom_kills': read_counter('oom_kill'),
    }
    if previous and previous.get('boot_id') == result['boot_id']:
        dt = now - previous['observed_at']
        delta = sample.swap_in + sample.swap_out - previous['swap_in_bytes'] - previous['swap_out_bytes']
        if dt > 0 and delta >= 0:
            result['swap_io_mib_per_second'] = delta / MIB / dt
    return result


def protected_processes(state):
    """Capture identities, never commands or environment, of explicitly protected workloads."""
    from agents import AnalysisAgent
    from priorities import read_priorities
    priorities = read_priorities(Path(state) / 'priorities.json')
    identities = []
    try:
        for app in AnalysisAgent.applications():
            if priorities.get(app.key, 500) == 0:
                identities.extend({'pid': p.pid, 'started': p.started} for p in app.processes)
    except (OSError, psutil.Error, AttributeError):
        return None
    return identities


def protected_survived(identities):
    if identities is None:
        return None
    for identity in identities:
        try:
            proc = psutil.Process(identity['pid'])
            if proc.create_time() != identity['started'] or proc.status() == psutil.STATUS_ZOMBIE:
                return False
        except psutil.NoSuchProcess:
            return False
        except psutil.Error:
            return None
    return True
