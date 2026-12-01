"""Exercise the complete learn/reuse/fail/relearn cycle without changing the host or calling APIs."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from system_agent.store import Store
from system_agent.skills import Coordinator


class FakeTools:
    def __init__(self, store):
        self.store = store
        self.proposals = []
        self.applicable = True
        self.applied = True

    def environment(self):
        return {'kernel': 'test', 'ram_total': 16 * 1024 ** 3, 'zram': []}

    def skill_applicable(self, template):
        return self.applicable

    def propose(self, action='reclaim_user_unit', parameters=None, reason='bounded app page reclaim', expected_effect='measure sustained pressure relief', rollback='stop reclaiming; future pages reload on demand'):
        payload = {'action': action, 'parameters': parameters or {'unit': 'app-test.scope', 'mib': 64},
                   'argv': ['test-only-no-execution'], 'root': False, 'target': None,
                   'reason': reason, 'expected_effect': expected_effect, 'rollback': rollback,
                   'boot_id': self.store.boot()}
        result = self.store.propose(payload)
        self.proposals.append(result)
        return result

    def reusable_template(self, payload):
        if payload['action'] not in ('reclaim_user_unit', 'set_sysctl', 'set_cgroup_limit', 'zram_service'):
            return None
        return {k: payload[k] for k in ('action', 'parameters', 'reason', 'expected_effect', 'rollback')}

    def action_metrics(self, plan):
        return {'memory_current':1024**3}

    def effect_applied(self, template):
        return self.applied


class SkillCycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'agent.db')
        self.tools = FakeTools(self.store)
        self.config = {'system_agent': {'skills': {'verification_seconds': 30, 'verification_timeout_seconds': 60}}}
        self.engine = Coordinator(self.store, self.tools, self.config)
        self.base = 1000000.0

    def obs(self, seconds, percent=7, some=3, full=1, oom=0):
        return {'observed_at': self.base + seconds, 'boot_id': self.store.boot(),
                'available_percent': percent, 'available_mib': 16384 * percent / 100,
                'total_mib': 16384, 'psi_some_avg10': some, 'psi_full_avg10': full,
                'swap_io_mib_per_second': 0, 'oom_kills': oom,
                'swap_in_bytes': 0, 'swap_out_bytes': 0}

    def trigger(self, start=0):
        self.assertIsNone(self.engine.tick(self.obs(start)))
        self.assertIsNone(self.engine.tick(self.obs(start + 5)))
        return self.engine.tick(self.obs(start + 10))

    def attach_ai(self, work, at, parameters=None, action='reclaim_user_unit'):
        request = self.tools.propose(action, parameters)
        self.engine.complete_ai(work['incident_id'], {'kind': 'proposal', 'request_id': request['request_id']}, self.base + at)
        return request

    def execute_mock(self, request, at, baseline=None, result=None):
        self.store.decide(request['request_id'], request['digest'], True)
        self.store.claim(request['request_id'])
        baseline = dict(baseline or self.obs(at))
        baseline['protected_processes'] = []
        baseline['action_metrics']={'memory_current':2*1024**3}
        self.store.execution_start(request['request_id'], baseline, self.base + at)
        with patch('system_agent.store.time.time', return_value=self.base + at + 1):
            self.store.finish(request['request_id'], result or {'ok': True})

    def recover(self, at):
        for offset in (6, 11, 36):
            self.engine.tick(self.obs(at + offset, 20, 0, 0))

    def learn_first(self):
        work = self.trigger()
        self.assertIsNotNone(work)
        request = self.attach_ai(work, 11)
        self.execute_mock(request, 12)
        self.recover(12)
        self.assertEqual(len(self.store.skills(active_only=True)), 1)
        return self.store.skills()[0]

    def test_warning_only_with_idle_psi_never_calls_ai(self):
        for at in range(0, 2000, 5):
            self.assertIsNone(self.engine.tick(self.obs(at, percent=17.6, some=0, full=0)))
        self.assertEqual(self.store.skills(), [])
        self.assertIsNone(self.store.active_incident(self.store.boot()))
        self.assertEqual(self.tools.proposals, [])

    def test_verified_plan_is_saved_and_reused_without_any_second_ai_request(self):
        self.learn_first()
        self.assertIsNone(self.trigger(55))  # It queued the saved skill instead of an AI job.
        self.assertIn('API 호출 없음', self.engine.summary)
        incident = self.store.active_incident(self.store.boot())
        self.assertEqual(incident['data']['ai_count'], 0)
        self.assertEqual(len(self.tools.proposals), 2)
        self.execute_mock(self.tools.proposals[-1], 66)
        self.recover(66)
        skill = self.store.skills()[0]
        self.assertEqual(skill['successes'], 2)
        self.assertEqual(skill['failures'], 0)
        self.assertIsNone(self.store.active_incident(self.store.boot()))

    def test_failed_reuse_disables_old_skill_then_ai_can_learn_a_replacement(self):
        old = self.learn_first()
        self.assertIsNone(self.trigger(55))
        self.execute_mock(self.tools.proposals[-1], 66)
        for at in (72, 77):
            self.assertIsNone(self.engine.tick(self.obs(at)))
        work = self.engine.tick(self.obs(128))
        self.assertIsNotNone(work)
        self.assertIn('검증 시간', work['failed_attempt']['reason'])
        old_now = next(s for s in self.store.skills() if s['id'] == old['id'])
        self.assertEqual(old_now['state'], 'disabled')
        self.assertEqual(old_now['failures'], 1)
        request = self.attach_ai(work, 129, {'unit': 'app-test.scope', 'mib': 128})
        self.execute_mock(request, 130)
        self.recover(130)
        self.assertEqual(len(self.store.skills(active_only=True)), 1)
        self.assertNotEqual(self.store.skills(active_only=True)[0]['id'], old['id'])

    def test_same_unresolved_incident_does_not_repeat_paid_analysis(self):
        work = self.trigger()
        self.engine.complete_ai(work['incident_id'], {'kind': 'no_action'}, self.base + 11)
        for at in range(15, 5000, 5):
            self.assertIsNone(self.engine.tick(self.obs(at)))
        incident = self.store.active_incident(self.store.boot())
        self.assertEqual(incident['data']['ai_count'], 1)
        restarted = Coordinator(self.store, self.tools, self.config)
        self.assertIsNone(restarted.tick(self.obs(5005)))

    def test_no_action_cache_spans_recovered_incidents_but_allows_material_worsening(self):
        work = self.trigger()
        self.engine.complete_ai(work['incident_id'], {'kind': 'no_action'}, self.base + 11)
        for at in (15, 20, 25):
            self.engine.tick(self.obs(at, 20, 0, 0))
        self.assertIsNone(self.trigger(30))
        self.assertIn('재호출 생략', self.engine.summary)
        work = self.engine.tick(self.obs(350, 3))
        self.assertIsNotNone(work)

    def test_rejected_skill_proposal_does_not_execute_or_spend_on_new_ai(self):
        self.learn_first(); self.trigger(55)
        request = self.tools.proposals[-1]
        self.store.decide(request['request_id'], request['digest'], False)
        for at in (70, 100, 500):
            self.assertIsNone(self.engine.tick(self.obs(at)))
        self.assertEqual(self.store.skills()[0]['failures'], 0)

    def test_exit_zero_is_not_enough_to_learn(self):
        work = self.trigger(); request = self.attach_ai(work, 11)
        self.execute_mock(request, 12)
        for at in (18, 23, 74):
            self.engine.tick(self.obs(at))
        self.assertEqual(self.store.skills(), [])

    def test_protected_exit_or_oom_blocks_learning(self):
        for issue in ('protected', 'oom'):
            with self.subTest(issue=issue):
                self.setUp()
                work = self.trigger(); request = self.attach_ai(work, 11)
                self.execute_mock(request, 12)
                with patch('system_agent.skills.protected_survived', return_value=False if issue == 'protected' else True):
                    self.engine.tick(self.obs(48, 20, 0, 0, oom=1 if issue == 'oom' else 0))
                self.assertEqual(self.store.skills(), [])

    def test_wrong_environment_does_not_reuse_a_skill(self):
        self.learn_first()
        self.tools.environment = lambda: {'kernel': 'different'}
        self.assertIsNotNone(self.trigger(55))
        self.assertEqual(len(self.tools.proposals), 1)

    def test_restart_during_verification_resumes_and_saves_only_once(self):
        work = self.trigger(); request = self.attach_ai(work, 11)
        self.execute_mock(request, 12)
        self.engine.tick(self.obs(18, 20, 0, 0))
        self.engine = Coordinator(self.store, self.tools, self.config)
        self.engine.tick(self.obs(23, 20, 0, 0))
        self.engine.tick(self.obs(48, 20, 0, 0))
        self.engine.tick(self.obs(53, 20, 0, 0))
        self.assertEqual(self.store.skills()[0]['successes'], 1)

    def test_terminal_or_service_stop_and_renice_are_not_reusable_memory_skills(self):
        from system_agent.tools import LinuxTools
        tools = LinuxTools(self.store)
        for action in ('user_service', 'renice_process', 'set_oom_preference'):
            self.assertIsNone(tools.reusable_template({'action': action}))

    def test_natural_host_recovery_without_target_reclaim_is_not_learned(self):
        work=self.trigger();request=self.attach_ai(work,11)
        self.execute_mock(request,12)
        self.tools.action_metrics=lambda plan:{'memory_current':2*1024**3}
        self.recover(12)
        self.engine.tick(self.obs(80,20,0,0))
        self.assertEqual(self.store.skills(),[])

    def test_identical_observation_is_not_three_independent_verification_samples(self):
        work=self.trigger();request=self.attach_ai(work,11)
        self.execute_mock(request,12)
        for _ in range(3):self.engine.tick(self.obs(48,20,0,0))
        self.assertEqual(self.store.skills(),[])

    def test_stale_skill_expires_and_falls_back_to_ai(self):
        self.learn_first()
        with self.store.connect() as db:db.execute('UPDATE learned_skills SET updated=?',(self.base-40*86400,))
        self.assertIsNotNone(self.trigger(55))
        self.assertEqual(self.store.skills()[0]['state'],'expired')

    def test_material_renewed_failure_is_bounded_by_incident_ai_limit(self):
        work=self.trigger()
        self.engine.complete_ai(work['incident_id'],{'kind':'no_action'},self.base+11)
        work=self.engine.tick(self.obs(350,3))
        self.assertIsNotNone(work)
        self.engine.complete_ai(work['incident_id'],{'kind':'no_action'},self.base+351)
        self.assertIsNone(self.engine.tick(self.obs(700,0.1,20,20)))
        self.assertEqual(self.store.active_incident(self.store.boot())['data']['ai_count'],2)

    def test_realistic_128mib_relief_can_verify_without_impossible_two_percent_headroom(self):
        self.engine.tick(self.obs(0,11.8,3,1))
        self.engine.tick(self.obs(5,11.8,3,1))
        work=self.engine.tick(self.obs(10,11.8,3,1))
        request=self.attach_ai(work,11,{'unit':'app-test.scope','mib':256})
        self.execute_mock(request,12,baseline=self.obs(12,11.8,3,1))
        self.tools.action_metrics=lambda plan:{'memory_current':2*1024**3-128*1024**2}
        for at in (18,23,48):self.engine.tick(self.obs(at,12.6,0,0))
        self.assertEqual(len(self.store.skills(active_only=True)),1)
        self.assertIsNone(self.store.active_incident(self.store.boot()))

    def test_partial_relief_still_under_pressure_is_not_falsely_saved(self):
        work=self.trigger()
        request=self.attach_ai(work,11,{'unit':'app-test.scope','mib':256})
        self.execute_mock(request,12)
        self.tools.action_metrics=lambda plan:{'memory_current':2*1024**3-128*1024**2}
        for at in (18,23,48):self.engine.tick(self.obs(at,7.8,3,1))
        self.assertEqual(self.store.skills(),[])

    def test_free_local_plan_bootstraps_a_verified_skill_with_no_ai_work(self):
        self.tools.propose_local_reclaim=lambda:self.tools.propose(parameters={'unit':'app-test.scope','mib':256})
        self.assertIsNone(self.trigger())
        incident=self.store.active_incident(self.store.boot())
        self.assertEqual(incident['data']['ai_count'],0)
        attempt=self.store.attempt(incident['data']['attempt'])
        self.assertEqual(attempt['source'],'local')
        self.execute_mock(self.tools.proposals[-1],12)
        self.recover(12)
        self.assertEqual(len(self.store.skills(active_only=True)),1)

    def test_only_verified_learning_completes_the_paid_outcome_slot(self):
        from system_agent.spending import SpendingGuard
        work=self.trigger()
        request=self.tools.propose(parameters={'unit':'app-test.scope','mib':256})
        guard=SpendingGuard(self.store,{'openai':{'automatic_analysis':True,'max_automatic_analyses_per_day':2}})
        session=guard.begin('automatic',work['incident_id'],work['memory'])
        guard.reserve_request(session,100)
        guard.finish(session,'proposal',request_id=request['request_id'])
        self.engine.complete_ai(work['incident_id'],{'kind':'proposal','request_id':request['request_id'],'session_id':session},self.base+11)
        self.execute_mock(request,12)
        self.recover(12)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM paid_sessions WHERE id=?',(session,)).fetchone()[0],'verified')
        self.assertFalse(guard.status()['paused'])
        self.assertFalse(guard.status()['pending_unverified_analysis'])
