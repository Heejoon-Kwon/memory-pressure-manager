"""Run the real read-only monitor in isolated state, then stop only that test process."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class MonitorIntegrationTests(unittest.TestCase):
    def test_read_only_monitor_stops_cleanly_without_mutation_requests(self):
        source=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);runtime=root/'runtime';runtime.mkdir(mode=0o700)
            config=root/'config.yml';config.write_text('system_agent:\n  enabled: false\n');config.chmod(0o600)
            env={**os.environ,'XDG_STATE_HOME':str(root/'state'),'XDG_RUNTIME_DIR':str(runtime)}
            child=subprocess.Popen([sys.executable,str(source/'memory_pressure_manager.py'),'--config',str(config)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                status=runtime/'probe/status.json'
                deadline=time.monotonic()+10
                while not status.exists() and child.poll() is None and time.monotonic()<deadline:time.sleep(.05)
                self.assertIsNone(child.poll())
                self.assertTrue(status.exists())
                data=json.loads(status.read_text())
                self.assertFalse(data.get('discard_allowed',False))
                self.assertFalse(data.get('termination_allowed',False))
                self.assertEqual(data['pending_changes'],0)
                self.assertFalse((runtime/'probe/protection.json').exists())
                child.terminate();child.communicate(timeout=10)
                self.assertEqual(child.returncode,0)
                self.assertFalse(status.exists())
            finally:
                if child.poll() is None:child.kill();child.communicate(timeout=5)
