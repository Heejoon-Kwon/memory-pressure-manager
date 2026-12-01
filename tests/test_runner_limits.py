"""A batch of reads must end in a useful final response, not a raw trace dump."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from system_agent.runner import Runner
from system_agent.store import Store
from system_agent.tools import LinuxTools


def call(topic, ident):
    arguments = json.dumps({'topic': topic})
    return SimpleNamespace(type='function_call', name='inspect_linux', arguments=arguments, call_id=ident,
        model_dump=lambda **_: {'type': 'function_call', 'name': 'inspect_linux', 'arguments': arguments, 'call_id': ident})


def response(calls=(), text=''):
    return SimpleNamespace(output=list(calls), output_text=text, usage=SimpleNamespace(input_tokens=10, output_tokens=5))


class RunnerLimitTests(unittest.TestCase):
    def test_exhausted_read_batch_gets_final_summary_and_trace_is_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp);store=Store(state/'agent.db');tools=LinuxTools(store)
            runner=Runner(store,tools,{'openai':{'api_key':'test-key','monthly_budget_usd':1},'system_agent':{'max_tool_calls':2,'max_tool_steps':2}},state)
            client=MagicMock()
            create=client.return_value.__enter__.return_value.responses.create
            create.side_effect=[response([call('memory','one'),call('compression','two'),call('vm_counters','three')]),response(text='수집한 근거에서 현재 변경할 이유를 찾지 못했습니다.')]
            with patch.dict(sys.modules,{'openai':SimpleNamespace(OpenAI=client)}),patch('system_agent.runner.rates_for',return_value=(.1,.5)),patch('system_agent.runner.dispatch',return_value={'value':'read-only'}) as dispatch:
                result=runner.run({'test':True})
            self.assertEqual(dispatch.call_count,2)
            self.assertEqual(create.call_count,2)
            self.assertEqual(create.call_args.kwargs['tools'],[])
            self.assertEqual(store.latest_report()['body'],result)
            self.assertNotIn('evidence_preview',result)
            self.assertEqual(runner.last_result['kind'],'no_action')
            with store.connect() as db:
                trace=json.loads(db.execute('SELECT trace FROM report_traces').fetchone()[0])
            self.assertIn('read_budget_exhausted',json.dumps(trace))

    def test_both_responses_are_budgeted_and_paid_usage_is_finalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp);store=Store(state/'agent.db')
            runner=Runner(store,LinuxTools(store),{'openai':{'api_key':'test-key','monthly_budget_usd':1},'system_agent':{'max_tool_steps':2}},state)
            client=MagicMock();client.return_value.__enter__.return_value.responses.create.side_effect=[response([call('memory','one')]),response(text='추가 변경 없음')]
            with patch.dict(sys.modules,{'openai':SimpleNamespace(OpenAI=client)}),patch('system_agent.runner.rates_for',return_value=(.1,.5)):
                runner.run({'test':True})
            with __import__('sqlite3').connect(runner.budget.path) as db:
                rows=db.execute('SELECT status,input_tokens,output_tokens FROM usage').fetchall()
            self.assertEqual(rows,[('complete',10,5),('complete',10,5)])
