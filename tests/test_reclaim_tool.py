"""Validate the exact approved write, using fake cgroup reads and a mocked subprocess."""
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from system_agent.store import Store
from system_agent.tools import LinuxTools


class ReclaimToolTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=Store(Path(self.temp.name)/'db');self.tools=LinuxTools(self.store)
        self.group=f'/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/app-test.scope'
        self.identity={'Id':'app-test.scope','InvocationID':'first','ControlGroup':self.group}

    def test_only_a_single_approved_bounded_cgroup_write_uses_pkexec_and_stdin(self):
        original_read=Path.read_text;original_is_file=Path.is_file
        def read(path,*a,**k):
            return '123\n' if path.name=='cgroup.procs' else original_read(path,*a,**k)
        def is_file(path):
            return True if path.name=='memory.reclaim' else original_is_file(path)
        with patch.object(self.tools,'unit_identity',return_value=self.identity),patch.object(Path,'read_text',read),patch.object(Path,'iterdir',return_value=iter(())),patch.object(Path,'is_file',is_file),patch('system_agent.tools.user_process',return_value=SimpleNamespace(name=lambda:'test-app')),patch('system_agent.tools.os.access',return_value=False),patch('system_agent.tools.shutil.which',return_value='/usr/bin/tee'),patch('system_agent.telemetry.protected_processes',return_value=[]),patch('system_agent.telemetry.observe',return_value={'available_mib':100}),patch('system_agent.tools.run',return_value={'ok':True}) as command:
            request=self.tools.propose('reclaim_user_unit',{'unit':'app-test.scope','mib':64},'bounded page reclaim','measure actual memory relief','stop reclaiming this workload')
            self.assertEqual(command.call_args.args[0][0],'notify-send')
            command.reset_mock()
            with self.assertRaises(ValueError):self.tools.execute_approved(request['request_id'])
            command.assert_not_called()
            self.store.decide(request['request_id'],request['digest'],True)
            self.assertTrue(self.tools.execute_approved(request['request_id'])['ok'])
            command.assert_called_once()
            argv=command.call_args.args[0]
            self.assertEqual(argv,['pkexec','/usr/bin/tee','/sys/fs/cgroup'+self.group+'/memory.reclaim'])
            self.assertEqual(command.call_args.kwargs['stdin'],'64M\n')
            self.assertFalse(command.call_args.kwargs.get('shell',False))

    def test_protected_member_is_not_reclaimed(self):
        original_read=Path.read_text
        def read(path,*a,**k):
            return '123\n' if path.name=='cgroup.procs' else original_read(path,*a,**k)
        with patch.object(self.tools,'unit_identity',return_value=self.identity),patch.object(Path,'read_text',read),patch.object(Path,'iterdir',return_value=iter(())),patch('system_agent.tools.user_process',return_value=SimpleNamespace(name=lambda:'test-app')),patch('system_agent.telemetry.protected_processes',return_value=[{'pid':123,'started':1}]):
            with self.assertRaisesRegex(ValueError,'protected'):
                self.tools.command('reclaim_user_unit',{'unit':'app-test.scope','mib':64})

    def test_reclaim_rejects_other_scopes_and_excessive_requests(self):
        for params in ({'unit':'app-gnome-org.gnome.Shell@wayland.service','mib':64},{'unit':'user.slice','mib':64},{'unit':'app-test.scope','mib':4096},{'unit':'app-test.scope','mib':0}):
            with self.assertRaises(ValueError):self.tools.command('reclaim_user_unit',params)

    def test_rewriting_an_already_applied_setting_is_not_a_learnable_action(self):
        shared={'parameters':{'key':'vm.swappiness','value':80},'action':'set_sysctl','target':{'before':'80\n'}}
        self.assertIsNone(self.tools.reusable_template(shared))

    def test_dbus_launched_application_unit_is_not_mistaken_for_core_dbus(self):
        from system_agent.tools import app_unit
        self.assertTrue(app_unit(r'app-dbus\x2d:1.2-org.gnome.Nautilus@0.service'))
        self.assertFalse(app_unit('app-gnome-org.gnome.Shell@wayland.service'))
