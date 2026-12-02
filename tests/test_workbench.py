import json
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from heatdesk.__main__ import main


class WorkbenchCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'operations.sqlite3'
        self.sequence = 0

    def invoke(self, *args, status=0):
        output = StringIO()
        with patch.object(sys, 'argv', ['heatdesk', '--db', str(self.db), *args]), redirect_stdout(output):
            result = main()
        self.assertEqual(result, status, output.getvalue())
        return json.loads(output.getvalue())

    def do(self, at, role, action, *, key=None, status=0, **data):
        self.sequence += 1
        return self.invoke('do', action, '--at', str(at), '--role', role, '--key', key or str(self.sequence),
                           '--data', json.dumps(data), status=status)

    def query(self, at, action, **data):
        return self.invoke('query', action, '--at', str(at), '--data', json.dumps(data))

    def test_demo_close_reopen_and_retry(self):
        seeded = self.invoke('demo')
        self.assertEqual(seeded, self.invoke('demo'))
        forecast = self.query(1, 'field', window='morning')
        self.assertEqual(forecast['service']['clinic']['planned_shortage_kwh'], 5)
        for district, heat in [('clinic', 45), ('homes', 20)]:
            result = self.do(10, 'field', 'execute', key=district,
                             request=f'{district}-heat', measured=heat, reference='flow-register')
            self.assertEqual(result['status'], 'running')
        self.do(20, 'dispatch', 'finalize', window='morning')
        repeated = self.do(10, 'field', 'execute', key='clinic', request='clinic-heat', measured=45,
                           reference='flow-register')
        self.assertEqual(repeated['status'], 'running')
        conflict = self.do(10, 'field', 'execute', key='clinic', request='clinic-heat', measured=44,
                           reference='flow-register', status=2)
        self.assertEqual(conflict['error'], 'command_id_conflict')
        metered = self.query(20, 'meter', district='clinic', start=10, end=20)['windows'][0]
        self.assertTrue(metered['usable_for_review'])
        self.assertEqual(metered['service']['effective_kwh'], 55)
        self.assertEqual(len(metered['deliveries']), 1)
        self.assertIsNone(self.query(9, 'meter', district='clinic', start=10, end=20)['windows'][0]['service'])
        self.do(21, 'dispatch', 'district', id='clinic', effective=30, critical=50, stored=25)
        self.assertEqual(self.query(29, 'configuration')['districts'][0]['critical'], 45)
        self.assertEqual(self.query(30, 'configuration')['districts'][0]['critical'], 50)
        self.assertEqual(self.query(30, 'field', window='morning')['service']['clinic']['critical_kwh'], 45)

    def test_competition_partial_delivery_and_post_payout_review(self):
        for district, critical, stored, boundary in [('a', 45, 5, 'tie'), ('b', 10, 0, None), ('c', 0, 0, 'tie')]:
            self.do(0, 'dispatch', 'district', id=district, effective=0, critical=critical, stored=stored)
            self.do(0, 'dispatch', 'branch', id=f'{district}-loop', district=district, boundary=boundary)
        self.do(0, 'dispatch', 'source', id='shared', effective=0, capacity=60, min_off=5, districts=['a', 'b'])
        self.do(0, 'dispatch', 'source', id='mobile', effective=0, capacity=15, min_off=0, districts=['a', 'b', 'c'])
        self.do(0, 'dispatch', 'window', id='first', start=10, end=20, demand={'a': 55, 'b': 30}, damaged=['a-loop'])
        self.do(0, 'dispatch', 'window', id='next', start=22, end=30, demand={'a': 50, 'b': 20, 'c': 10}, damaged=[])
        for window, request, branch, source, heat in [
            ('first', 'b-heat', 'b-loop', 'shared', 25), ('first', 'a-heat', 'a-loop', 'shared', 45),
            ('next', 'next-a', 'a-loop', 'shared', 45), ('next', 'next-b', 'b-loop', 'mobile', 10),
        ]:
            self.do(0, 'dispatch', 'request', id=request, window=window, branch=branch, source=source, heat=heat, order=0)
        plan = self.do(1, 'dispatch', 'commit', window='first')['decisions']
        self.assertEqual([item['request'] for item in plan], ['a-heat', 'b-heat'])
        self.assertEqual(plan[1]['blockers'], [{'code': 'source_capacity', 'available_kwh': 15}])
        self.assertEqual(self.do(1, 'dispatch', 'commit', window='next')['decisions'][0]['blockers'][0]['code'],
                         'source_min_off')
        self.do(2, 'dispatch', 'request', id='alternate', window='first', branch='a-loop', source='mobile', heat=10,
                order=0, replaces='a-heat')
        self.assertEqual(self.do(2, 'dispatch', 'withdraw', request='alternate')['status'], 'withdrawn')
        for window, branch, permit in [('first', 'a-loop', 'a1'), ('next', 'a-loop', 'a2'),
                                       ('next', 'b-loop', 'b2'), ('next', 'c-loop', 'c2')]:
            self.do(2, 'field', 'permit', id=permit, branch=branch, window=window)
        self.do(10, 'field', 'trial', id='partial', permit='a1', deadline=18)
        self.do(10, 'field', 'estimate', id='account', district='a', start=10, end=20, households=['h1', 'h2'],
                shortage=48, reference='outage-sheet')
        self.do(10, 'meter', 'promise', account='account', household='h1', heat=24, reference='allocation-slip')
        self.do(10, 'field', 'payout', account='account', household='h1', heat=20, receipt='receipt-1')
        self.do(11, 'field', 'evidence', id='trial-log', kind='trial', target='partial', outcome='partial', limit=20,
                reference='trial-sheet')
        rejected = self.do(11, 'field', 'execute', request='a-heat', measured=20, reference='reading-11')
        self.assertEqual(rejected['status'], 'committed')
        self.assertEqual(rejected['attempt']['blockers'][0]['code'], 'trial_result_pending')
        denied = self.do(12, 'field', 'review', evidence='trial-log', accepted=True, reference='signoff', status=2)
        self.assertEqual(denied['error'], 'role_not_authorized')
        self.do(12, 'meter', 'review', evidence='trial-log', accepted=True, reference='signoff')
        failure = self.do(12, 'field', 'execute', request='a-heat', measured=25, reference='reading-high')
        self.assertEqual(failure['attempt']['blockers'][0]['code'], 'above_trial_limit')
        self.assertEqual(self.do(12, 'field', 'execute', request='a-heat', measured=20,
                                 reference='meter-actual')['status'], 'running')
        self.do(13, 'field', 'hold', id='isolation', branch='a-loop', reason='joint inspection')
        self.do(20, 'dispatch', 'finalize', window='first')
        self.do(21, 'field', 'dispute', account='account', id='recheck', reference='resident-request')
        corrected = self.do(21, 'meter', 'reconcile', account='account', windows=['first'], dispute='recheck',
                            reference='meter-signoff')
        self.assertEqual(corrected['revisions'][-1]['shortage_kwh'], 30)
        self.assertEqual(corrected['balances']['h1']['excess_paid_kwh'], 5)
        self.assertEqual(corrected['receipts'][0]['revision'], 1)
        refused = self.do(21, 'field', 'payout', account='account', household='h1', heat=1, receipt='receipt-2', status=2)
        self.assertEqual(refused['error'], 'above_claimable_balance')
        field = self.query(22, 'field', window='next')
        self.assertEqual(field['service']['a']['stored_remaining_kwh'], 0)
        self.assertEqual(field['trial_blockers']['c-loop'][0]['code'], 'active_hold')
        self.assertEqual(field['trial_blockers']['b-loop'], [])
        self.assertIn('b2', [row['id'] for row in field['permits']])
        self.assertEqual(self.do(22, 'field', 'execute', request='next-b', measured=10,
                                 reference='b-meter')['status'], 'running')
        self.do(22, 'field', 'evidence', id='release', kind='hold', target='isolation', outcome='clear',
                reference='joint-clearance')
        self.assertEqual(self.query(22, 'field', window='next')['trial_blockers']['c-loop'][0]['code'], 'active_hold')
        self.do(23, 'meter', 'review', evidence='release', accepted=True, reference='release-signoff')
        self.assertEqual(self.query(23, 'field', window='next')['trial_blockers']['c-loop'], [])
        evidence = self.query(23, 'meter', district='a', start=10, end=20)
        self.assertEqual(evidence['windows'][0]['deliveries'][0]['reference'], 'meter-actual')
        self.assertEqual(evidence['accounts'][0]['disputes'][0]['resolution'], 2)

    def test_replacement_preserves_commitment_on_failure_and_releases_capacity_on_success(self):
        self.invoke('demo')
        self.do(1, 'dispatch', 'source', id='aux', effective=1, capacity=20, min_off=0, districts=['homes'])
        self.do(10, 'dispatch', 'request', id='oversized', window='morning', branch='homes-loop', source='aux',
                heat=21, order=0, replaces='homes-heat')
        blocked = self.do(10, 'dispatch', 'commit', window='morning')['decisions'][0]
        self.assertEqual(blocked['blockers'][0]['code'], 'source_capacity')
        field = self.query(10, 'field', window='morning')
        self.assertEqual({row['id']: row['status'] for row in field['requests']}['homes-heat'], 'committed')
        self.do(10, 'dispatch', 'withdraw', request='oversized')
        self.do(10, 'dispatch', 'request', id='auxiliary', window='morning', branch='homes-loop', source='aux',
                heat=20, order=0, replaces='homes-heat')
        self.do(10, 'dispatch', 'request', id='clinic-extra', window='morning', branch='clinic-loop', source='central',
                heat=65, order=1, replaces='clinic-heat')
        decisions = self.do(10, 'dispatch', 'commit', window='morning')['decisions']
        self.assertEqual([row['blockers'] for row in decisions], [[], []])
        field = self.query(10, 'field', window='morning')
        statuses = {row['id']: row['status'] for row in field['requests']}
        self.assertEqual(statuses['homes-heat'], 'superseded')
        self.assertEqual(statuses['clinic-extra'], 'committed')
        self.assertTrue(field['service']['clinic']['recoverable'])
        self.assertEqual(field['service']['clinic']['planned_shortage_kwh'], 0)

    def test_overdue_trial_blocks_shared_scope_until_review(self):
        for district, boundary in [('east', 'tie'), ('west', 'tie'), ('south', None)]:
            self.do(0, 'dispatch', 'district', id=district, effective=0, critical=0, stored=0)
            self.do(0, 'dispatch', 'branch', id=district, district=district, boundary=boundary)
        demand = dict(east=5, west=5, south=5)
        self.do(0, 'dispatch', 'window', id='one', start=1, end=3, demand=demand, damaged=['east'])
        self.do(0, 'dispatch', 'window', id='two', start=3, end=7, demand=demand, damaged=[])
        for branch, window, permit in [('east', 'one', 'p1'), ('west', 'two', 'p2'), ('south', 'two', 'p3')]:
            self.do(0, 'field', 'permit', id=permit, window=window, branch=branch)
        self.do(1, 'field', 'trial', id='opening', permit='p1', deadline=3)
        self.do(3, 'dispatch', 'finalize', window='one')
        result = self.do(3, 'field', 'trial', id='west-run', permit='p2', deadline=6, status=2)
        self.assertEqual(result['details']['blockers'][0]['code'], 'trial_result_overdue')
        self.assertEqual(self.do(3, 'field', 'trial', id='south-run', permit='p3', deadline=6)['permit'], 'p3')
        self.do(4, 'field', 'evidence', id='report', kind='trial', target='opening', reference='late-log', outcome='pass')
        self.assertEqual(self.query(4, 'field', window='two')['trial_blockers']['west'][0]['trial'], 'opening')
        self.do(5, 'meter', 'review', evidence='report', accepted=True, reference='checked')
        self.assertEqual(self.do(5, 'field', 'trial', id='west-run', permit='p2', deadline=6)['permit'], 'p2')
        self.assertTrue(self.query(5, 'field', window='one')['trials'][0]['result']['late'])
        self.assertIsNone(self.query(3, 'field', window='one')['trials'][0]['result'])
