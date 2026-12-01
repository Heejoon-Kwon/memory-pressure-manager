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

    def test_paid_auto_analysis_remains_off_with_a_key_budget_and_real_pressure(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from agents import Sample,GIB
        from system_agent.runtime import monitor
        class Stop:
            n=0
            def is_set(self):return self.n>=6
            def wait(self,_):self.n+=1
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            config={'openai':{'api_key':'test-key','monthly_budget_usd':10},'system_agent':{'local_reclaim_enabled':False}}
            owner=SimpleNamespace(config=config,interval=5,stop=Stop(),
                watch=SimpleNamespace(sample=lambda:Sample(16*GIB,GIB,0,0,5,2)),
                analysis=SimpleNamespace(applications=lambda:[],pressure=lambda sample:'critical'),
                early=SimpleNamespace(classify=lambda *args:'critical'),
                budget=SimpleNamespace(monthly=lambda:{'estimated_microusd':0}))
            with patch('probe.STATE',root),patch('probe.RUNTIME',root),patch('system_agent.runner.Runner') as runner,patch('system_agent.runtime.run'):
                monitor(owner)
                runner.assert_not_called()
            data=json.loads((root/'status.json').read_text())
            self.assertFalse(data['automatic_ai_enabled'])
            self.assertIn('자동 API 꺼짐',data['status'])
