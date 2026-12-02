import tempfile
import unittest
from pathlib import Path

from heatdesk.workbench import Workbench


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'desk.db'
        self.desk = Workbench(self.path)
        self.desk.demo()
        self.sequence = 0

    def do(self, at, role, action, **data):
        self.sequence += 1
        return self.desk.command(str(self.sequence), at, action, role=role, **data)

    def shift(self, at, window='morning'):
        return {(row['kind'], row['id']): row for row in
                Workbench(self.path).query(at, 'shift', window=window)['items']}

    def test_shift_tracks_shared_trial_and_hold_and_closes_execution(self):
        for branch, district in [('east', 'clinic'), ('west', 'homes')]:
            self.do(1, 'dispatch', 'branch', id=branch, district=district, boundary='shared')
        self.do(1, 'dispatch', 'window', id='next', start=20, end=30, demand={'homes': 20}, damaged=[])
        self.do(1, 'field', 'permit', id='east-permit', window='morning', branch='east')
        self.do(10, 'field', 'trial', id='run', permit='east-permit', deadline=19)
        self.do(11, 'field', 'hold', id='isolate', branch='east', reason='inspection')
        self.do(12, 'field', 'evidence', id='release', kind='hold', target='isolate',
                outcome='clear', reference='clearance')
        self.do(13, 'field', 'evidence', id='run-log', kind='trial', target='run',
                outcome='pass', reference='reading')
        self.do(14, 'field', 'execute', request='clinic-heat', measured=45, reference='delivered')
        future = self.shift(19, 'next')
        self.assertEqual(future['hold', 'isolate']['affected_branches'], ['west'])
        self.assertEqual(future['hold', 'isolate']['disposition'], 'waiting')
        self.assertTrue(future['trial_review', 'run']['overdue'])
        self.assertEqual(future['trial_review', 'run']['permit']['id'], 'east-permit')
        self.assertEqual(self.shift(11)['hold', 'isolate']['disposition'], 'crew')
        self.assertEqual(self.shift(19)['commitment', 'homes-heat']['next_action'], 'execute')
        at_end = self.shift(20)
        self.assertEqual(at_end['commitment', 'homes-heat']['disposition'], 'expired')
        self.assertIsNone(at_end['commitment', 'homes-heat']['next_action'])
        self.assertEqual(at_end['finalize', 'morning']['deliveries'][0]['reference'], 'delivered')
        self.do(21, 'meter', 'review', evidence='release', accepted=True, reference='approved')
        self.do(21, 'meter', 'review', evidence='run-log', accepted=True, reference='verified')
        self.do(21, 'dispatch', 'finalize', window='morning')
        self.assertNotIn(('hold', 'isolate'), self.shift(21, 'next'))
        self.assertNotIn(('trial_review', 'run'), self.shift(21, 'next'))
        self.assertNotIn(('finalize', 'morning'), self.shift(21))
        self.assertEqual(self.shift(21)['commitment', 'homes-heat']['record']['status'], 'unfulfilled')

    def test_supplement_historical_dispute_and_original_receipt_revision(self):
        def handoff(at):
            return Workbench(self.path).query(at, 'supplement', district='homes', start=10, end=20)

        self.assertEqual(handoff(9)['status'], 'no_account')
        self.do(10, 'field', 'estimate', id='outage', district='homes', start=10, end=20,
                households=['h2', 'h1'], shortage=40, reference='estimate')
        self.do(10, 'meter', 'promise', account='outage', household='h1', heat=17, reference='promise')
        self.do(11, 'field', 'payout', account='outage', household='h1', heat=6, receipt='receipt')
        self.do(12, 'meter', 'reconcile', account='outage', shortage=21, reference='checked')
        self.do(13, 'field', 'dispute', account='outage', id='dispute', reference='complaint')
        self.do(14, 'meter', 'reconcile', account='outage', shortage=8, dispute='dispute', reference='corrected')
        estimated = handoff(11)['rows'][0]
        self.assertIsNone(estimated['confirmed_entitlement_kwh'])
        self.assertEqual(estimated['deliverable_kwh'], 0)
        rows = handoff(12)['rows']
        self.assertEqual([row['household'] for row in rows], ['h1', 'h2'])
        self.assertEqual(rows[0]['outstanding_promised_kwh'], 11)
        self.assertEqual(rows[0]['deliverable_kwh'], 5)
        self.assertEqual(rows[1]['blockers'], ['promise_missing'])
        self.assertEqual(rows[1]['receipts'], [])
        self.assertEqual(handoff(13)['rows'][0]['blockers'], ['dispute_pending'])
        corrected = handoff(14)['rows'][0]
        self.assertEqual(corrected['deliverable_kwh'], 0)
        self.assertEqual(corrected['excess_paid_kwh'], 2)
        self.assertEqual(corrected['receipts'][0]['revision_record']['reference'], 'estimate')
