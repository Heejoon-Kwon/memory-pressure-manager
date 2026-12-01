import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from system_agent.doctor import diagnose
from system_agent.store import Store
from budget import Budget


class DoctorTests(unittest.TestCase):
    def test_no_sdk_pricing_http_or_secret_is_needed_to_explain_zero_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp);store=Store(state/'system-agent.sqlite3')
            budget=Budget(state/'probe.sqlite3',1000000)
            ident=budget.reserve(20);budget.finalize(ident,20,10,5)
            with patch('urllib.request.urlopen',side_effect=AssertionError('network access forbidden')),patch('system_agent.doctor.subprocess.run',side_effect=FileNotFoundError):
                report=diagnose({'openai':{'api_key':'never-print-this-key'}},state,state,state/'config.yml')
            self.assertNotIn('never-print-this-key',json.dumps(report))
            self.assertEqual(report['network_requests'],0)
            self.assertFalse(report['automatic_analysis_configured'])
            self.assertEqual(report['local_usage']['estimated_usd'],.00002)
            self.assertIn('실행 완료된 변경이 없습니다',report['diagnosis'][0])

    def test_cli_doctor_uses_isolated_state_and_no_api_key(self):
        import os,subprocess,sys
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);config=root/'config.yml'
            config.write_text('openai:\n  automatic_analysis: false\n  api_key: ""\n  monthly_budget_usd: 0\n');config.chmod(0o600)
            env={**os.environ,'OPENAI_API_KEY':'','XDG_STATE_HOME':str(root/'state'),'XDG_RUNTIME_DIR':str(root/'runtime')}
            script=Path(__file__).resolve().parents[1]/'system_agent_cli.py'
            result=subprocess.run([sys.executable,str(script),'--config',str(config),'doctor'],env=env,capture_output=True,text=True,check=True,timeout=10)
            data=json.loads(result.stdout)
            self.assertEqual(data['network_requests'],0)
            self.assertFalse(data['automatic_analysis_configured'])
