"""No real API calls: prove the default-off gate and persistent no-progress stop."""
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from budget import Budget
from system_agent.runner import Runner
from system_agent.spending import SpendingGuard, SpendingBlocked
from system_agent.store import Store
from system_agent.tools import LinuxTools


class SpendingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.state=Path(self.temp.name);self.store=Store(self.state/'agent.db')
        self.config={'openai':{'api_key':'not-a-real-key','monthly_budget_usd':1,'automatic_analysis':True}}
        self.pressure={'available_percent':7,'psi_full_avg10':1}

    def test_automatic_is_off_even_with_key_budget_and_severe_pressure(self):
        config={'openai':{'api_key':'not-a-real-key','monthly_budget_usd':10}}
        runner=Runner(self.store,LinuxTools(self.store),config,self.state)
        client=MagicMock()
        with patch.dict(sys.modules,{'openai':SimpleNamespace(OpenAI=client)}),patch('system_agent.runner.rates_for') as rates:
            runner.run({'memory':self.pressure},mode='automatic')
        client.assert_not_called();rates.assert_not_called()
        self.assertEqual(runner.last_result['kind'],'disabled')
        self.assertEqual(runner.budget.monthly()['estimated_microusd'],0)

    def test_twelve_percent_without_stalls_does_not_warrant_paid_analysis(self):
        guard=SpendingGuard(self.store,self.config)
        with self.assertRaises(SpendingBlocked):
            guard.begin('automatic',observation={'available_percent':11.5,'psi_some_avg10':0,'psi_full_avg10':0,'swap_io_mib_per_second':0})

    def test_unproductive_analysis_blocks_other_incidents_and_restarts(self):
        guard=SpendingGuard(self.store,self.config)
        ident=guard.begin('automatic','incident-a',self.pressure)
        guard.reserve_request(ident,100)
        guard.settle_request(ident,100,20)
        guard.finish(ident,'no_action')
        restarted=SpendingGuard(Store(self.store.path),self.config)
        self.assertTrue(restarted.status()['paused'])
        with self.assertRaises(SpendingBlocked):restarted.begin('automatic','incident-b',self.pressure)

    def test_unverified_proposal_blocks_another_paid_plan(self):
        guard=SpendingGuard(self.store,self.config)
        ident=guard.begin('automatic','a',self.pressure)
        guard.reserve_request(ident,100);guard.finish(ident,'proposal',request_id='change')
        with self.assertRaises(SpendingBlocked):guard.begin('automatic','b',self.pressure)

    def test_daily_limit_cannot_be_reset_by_new_incident_or_resume(self):
        guard=SpendingGuard(self.store,self.config)
        ident=guard.begin('automatic','a',self.pressure)
        guard.reserve_request(ident,100);guard.finish(ident,'verified')
        guard.resume()
        with self.assertRaises(SpendingBlocked):guard.begin('automatic','b',self.pressure)

    def test_old_spending_without_a_skill_is_stopped_before_first_new_call(self):
        budget=Budget(self.state/'probe.sqlite3',1000000)
        reservation=budget.reserve(20);budget.finalize(reservation,20,10,5)
        guard=SpendingGuard(self.store,self.config)
        with self.assertRaisesRegex(SpendingBlocked,'기존 API'):
            guard.begin('automatic','a',self.pressure)
        self.assertTrue(guard.status()['paused'])

    def test_analysis_cost_limit_releases_only_undispatched_reservation(self):
        config={'openai':{'api_key':'not-a-real-key','monthly_budget_usd':1,'max_analysis_cost_usd':0}}
        runner=Runner(self.store,LinuxTools(self.store),config,self.state)
        client=MagicMock()
        with patch.dict(sys.modules,{'openai':SimpleNamespace(OpenAI=client)}),patch('system_agent.runner.rates_for',return_value=(.1,.5)):
            runner.run({'memory':self.pressure})
        client.return_value.__enter__.return_value.responses.create.assert_not_called()
        self.assertEqual(runner.budget.monthly()['estimated_microusd'],0)
        with sqlite3.connect(runner.budget.path) as db:
            self.assertEqual(db.execute('SELECT status FROM usage').fetchone()[0],'cancelled')

    def test_verified_session_allows_next_day_but_failed_session_requires_resume(self):
        config={'openai':{**self.config['openai'],'max_automatic_analyses_per_day':2}}
        guard=SpendingGuard(self.store,config)
        first=guard.begin('automatic','a',self.pressure)
        guard.reserve_request(first,100);guard.finish(first,'verified')
        second=guard.begin('automatic','b',self.pressure)
        guard.reserve_request(second,100);guard.finish(second,'unproductive')
        with self.assertRaises(SpendingBlocked):guard.begin('automatic','c',self.pressure)

    def test_manual_analysis_without_learning_also_blocks_automatic_followups(self):
        guard=SpendingGuard(self.store,self.config)
        ident=guard.begin('manual','a')
        guard.reserve_request(ident,100);guard.finish(ident,'no_action')
        with self.assertRaises(SpendingBlocked):guard.begin('automatic','b',self.pressure)

    def test_explicit_resume_acknowledges_abandoned_request_without_resetting_daily_usage(self):
        config={'openai':{**self.config['openai'],'max_automatic_analyses_per_day':2}}
        guard=SpendingGuard(self.store,config)
        ident=guard.begin('automatic','a',self.pressure)
        guard.reserve_request(ident,100)
        guard.resume()
        self.assertIsNotNone(guard.begin('automatic','b',self.pressure))

    def test_automatic_request_limit_stops_a_fourth_request(self):
        guard=SpendingGuard(self.store,self.config)
        ident=guard.begin('automatic','a',self.pressure)
        for _ in range(3):guard.reserve_request(ident,100)
        with self.assertRaises(SpendingBlocked):guard.reserve_request(ident,100)
