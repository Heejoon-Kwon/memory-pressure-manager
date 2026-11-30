import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,MagicMock,patch
from system_agent.store import Store
from system_agent.tools import LinuxTools
from system_agent.api import dispatch


class SystemAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=Store(Path(self.temp.name)/'agent.db');self.tools=LinuxTools(self.store)
    def proposal(self):
        with patch('system_agent.tools.run'):
            return self.tools.propose('set_sysctl',{'key':'vm.swappiness','value':80},'adjust swap preference','expect less disk pressure','restore previous sysctl value')
    def test_cache_ttl_and_boot_invalidation(self):
        fetch=Mock(return_value={'fact':1})
        a=self.store.context('fact',60,fetch);b=self.store.context('fact',60,fetch)
        self.assertFalse(a['cached']);self.assertTrue(b['cached']);fetch.assert_called_once()
        with patch.object(self.store,'boot',return_value='new-boot'):
            self.assertFalse(self.store.context('fact',60,fetch)['cached'])
    def test_proposal_never_runs_change_and_requires_single_use_local_approval(self):
        item=self.proposal()
        with self.assertRaises(ValueError):self.store.claim(item['request_id'])
        self.store.decide(item['request_id'],item['digest'],True)
        self.store.claim(item['request_id'])
        with self.assertRaises(ValueError):self.store.claim(item['request_id'])
    def test_decline_expiry_and_digest_change_block_execution(self):
        p=self.proposal();self.store.decide(p['request_id'],p['digest'],False)
        with self.assertRaises(ValueError):self.store.claim(p['request_id'])
        p=self.proposal()
        with self.assertRaises(ValueError):self.store.decide(p['request_id'],'tampered',True)
        with self.store.connect() as db:db.execute('UPDATE changes SET expires=0')
        with self.assertRaises(ValueError):self.store.decide(p['request_id'],p['digest'],True)
    def test_model_cannot_approve_and_shell_is_not_an_action(self):
        self.assertEqual(dispatch(self.tools,'approve_change',{})['error'],'unknown_tool')
        with self.assertRaises(ValueError):self.tools.command('shell',{'command':'sudo sh'})
        with self.assertRaises(ValueError):self.tools.command('set_sysctl',{'key':'kernel.core_pattern','value':0})
        with self.assertRaises(ValueError):self.tools.cgroup('../../etc')
    def test_changed_pid_after_approval_is_rejected(self):
        proc=SimpleNamespace(pid=123,create_time=lambda:1,nice=lambda:0)
        with patch('system_agent.tools.user_process',return_value=proc),patch('system_agent.tools.run'):
            p=self.tools.propose('renice_process',{'pid':123,'nice':5},'lower background CPU priority','reduce contention for foreground app','restore previous nice value')
        self.store.decide(p['request_id'],p['digest'],True)
        with patch('system_agent.tools.user_process',return_value=SimpleNamespace(pid=123,create_time=lambda:2,nice=lambda:0)),patch('system_agent.tools.run') as run:
            self.assertFalse(self.tools.execute_approved(p['request_id'])['ok']);run.assert_not_called()
    def test_inspection_works_without_optional_command(self):
        with patch('system_agent.tools.subprocess.run',side_effect=FileNotFoundError):
            self.assertFalse(self.tools.inspect('numa')['value']['ok'])

    def test_model_tool_loop_stops_at_proposal_without_executing(self):
        import sys
        from system_agent.runner import Runner
        from unittest.mock import MagicMock
        def call(name,args,ident):
            raw=json.dumps(args)
            return SimpleNamespace(type='function_call',name=name,arguments=raw,call_id=ident,
                model_dump=lambda **_: {'type':'function_call','name':name,'arguments':raw,'call_id':ident})
        responses=[SimpleNamespace(output=[call('inspect_linux',{'topic':'memory'},'one')],output_text='',usage=SimpleNamespace(input_tokens=10,output_tokens=5)),
          SimpleNamespace(output=[call('propose_system_change',{'action':'set_sysctl','parameters':{'key':'vm.swappiness','value':80},'reason':'investigate swap pressure','expected_effect':'measure whether swap stalls fall','rollback':'restore the observed previous value'},'two')],output_text='',usage=SimpleNamespace(input_tokens=10,output_tokens=5))]
        client=MagicMock();client.return_value.__enter__.return_value.responses.create.side_effect=responses
        runner=Runner(self.store,self.tools,{'openai':{'api_key':'test-secret','monthly_budget_usd':1}},Path(self.temp.name))
        with patch.dict(sys.modules,{'openai':SimpleNamespace(OpenAI=client)}),patch('system_agent.runner.rates_for',return_value=(.1,.5)),patch('system_agent.tools.run'),patch.object(self.tools,'execute_approved') as execute:
            runner.run({'test':True})
            execute.assert_not_called()
        self.assertEqual(len(self.store.pending()),1)
        self.assertNotIn('test-secret',self.store.latest_report()['body'])

    def test_cache_expires_and_finished_change_invalidates_all_context(self):
        fetch=Mock(return_value='initial')
        with patch('system_agent.store.time.time',return_value=100):
            self.store.context('host',10,fetch)
        with patch('system_agent.store.time.time',return_value=111):
            self.assertFalse(self.store.context('host',10,fetch)['cached'])
        item=self.proposal();self.store.decide(item['request_id'],item['digest'],True)
        self.store.claim(item['request_id']);self.store.finish(item['request_id'],{'ok':True})
        self.assertFalse(self.store.context('host',10,fetch)['cached'])
        self.assertEqual(self.store.change_revision(),1)
        self.assertEqual(fetch.call_count,3)

    def test_approved_command_runs_once_and_records_result(self):
        proc=SimpleNamespace(pid=123,create_time=lambda:1,nice=lambda:0)
        with patch('system_agent.tools.user_process',return_value=proc),patch('system_agent.tools.run'):
            item=self.tools.propose('renice_process',{'pid':123,'nice':5},'background CPU scheduling','reduce foreground CPU contention','restore previous scheduling value')
        self.store.decide(item['request_id'],item['digest'],True)
        with patch('system_agent.tools.user_process',return_value=proc),patch('system_agent.tools.run',return_value={'ok':True,'stdout':''}) as command:
            self.assertTrue(self.tools.execute_approved(item['request_id'])['ok'])
            command.assert_called_once()
            self.assertNotIn('pkexec',command.call_args.args[0])
            with self.assertRaises(ValueError):self.tools.execute_approved(item['request_id'])
        self.assertEqual(self.store.change_revision(),1)

    def test_expired_or_changed_boot_cannot_execute(self):
        item=self.proposal();self.store.decide(item['request_id'],item['digest'],True)
        with patch.object(self.store,'boot',return_value='different-boot'),patch('system_agent.tools.run') as command:
            result=self.tools.execute_approved(item['request_id'])
            self.assertFalse(result['ok']);command.assert_not_called()

    def test_changed_unit_invocation_is_rejected(self):
        with patch.object(self.tools,'unit_identity',return_value={'InvocationID':'first'}),patch('system_agent.tools.run'):
            item=self.tools.propose('user_service',{'unit':'test.service','operation':'stop'},'stop an unused user service','reduce its measured private memory','start the same service again')
        self.store.decide(item['request_id'],item['digest'],True)
        with patch.object(self.tools,'unit_identity',return_value={'InvocationID':'replacement'}),patch('system_agent.tools.run') as command:
            self.assertFalse(self.tools.execute_approved(item['request_id'])['ok']);command.assert_not_called()

    def test_private_settings_are_required(self):
        from system_agent.settings import load
        path=Path(self.temp.name)/'config.yml';path.write_text('openai: {}')
        path.chmod(0o644)
        with self.assertRaises(PermissionError):load(path)
        path.chmod(0o600);self.assertEqual(load(path),{'openai':{}})

    def test_budget_blocks_before_api_call_and_disables_retry(self):
        import sys
        from system_agent.runner import Runner
        client=MagicMock()
        runner=Runner(self.store,self.tools,{'openai':{'api_key':'test-secret','monthly_budget_usd':0.000001}},Path(self.temp.name))
        with patch.dict(sys.modules,{'openai':SimpleNamespace(OpenAI=client)}),patch('system_agent.runner.rates_for',return_value=(1,1)):
            result=runner.run({'test':True})
            runner.run({'test':True})
        self.assertIn('BudgetExceeded',result)
        self.assertTrue(runner.disabled)
        client.return_value.__enter__.return_value.responses.create.assert_not_called()

    def test_privileged_change_requires_approval_then_uses_pkexec(self):
        item=self.proposal()
        with patch('system_agent.tools.run') as command:
            with self.assertRaises(ValueError):self.tools.execute_approved(item['request_id'])
            command.assert_not_called()
        self.store.decide(item['request_id'],item['digest'],True)
        with patch('system_agent.tools.shutil.which',return_value='/usr/sbin/sysctl'),patch('system_agent.tools.run',return_value={'ok':True}) as command:
            self.assertTrue(self.tools.execute_approved(item['request_id'])['ok'])
            self.assertEqual(command.call_args.args[0],['pkexec','/usr/sbin/sysctl','-w','vm.swappiness=80'])
