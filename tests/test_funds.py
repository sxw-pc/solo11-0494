import tempfile
import unittest
from pathlib import Path

from heatdesk.workbench import RuleError, Workbench


class FundedSupplementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'desk.db'
        self.desk = Workbench(self.path)
        self.sequence = 0

    def do(self, at, role, action, status=0, **data):
        self.sequence += 1
        try:
            return self.desk.command(str(self.sequence), at, action, role=role, **data)
        except RuleError as error:
            self.assertEqual(status, 2, error.args)
            return error

    def query(self, at, action, **data):
        return Workbench(self.path).query(at, action, **data)

    def boot(self, account='A', order=('F', 'R')):
        self.do(0, 'dispatch', 'district', id='d', effective=0, critical=0, stored=0)
        self.do(0, 'field', 'estimate', id=account, district='d', start=0, end=10,
                households=['甲', '乙', '丙'], shortage=30, reference='outage')
        self.do(0, 'meter', 'reconcile', account=account, shortage=30, reference='checked')
        eligibility = {'F': ['甲', '乙'], 'R': ['甲', '丙']}
        for fund in order:
            self.do(0, 'meter', 'fund', id=fund, account=account, limit=10,
                    households=eligibility[fund])

    def rows(self, account='A'):
        return {row['household']: row for row in
                self.query(10, 'supplement', district='d', start=0, end=10)['rows']
                if row['account'] == account}

    def test_joint_liability_preview_and_frozen_receipt_version(self):
        self.boot()
        self.do(1, 'meter', 'promise', account='A', household='甲', heat=10, reference='first')
        self.do(2, 'meter', 'promise', account='A', household='乙', heat=10, reference='second')
        preview = self.rows()['甲']
        self.assertEqual(preview['deliverable_kwh'], 10)
        self.assertEqual(preview['suggested_funds'], [{'id': 'R', 'heat_kwh': 10}])

        paid = self.do(3, 'field', 'payout', account='A', household='甲', heat=4, receipt='receipt-1')
        self.assertEqual(paid['receipts'][0]['funds'], [{'id': 'R', 'heat_kwh': 4}])
        self.assertEqual(paid['receipts'][0]['revision'], 2)
        self.assertEqual(self.rows()['甲']['suggested_funds'], [{'id': 'R', 'heat_kwh': 6}])

        refused = self.do(4, 'meter', 'promise', account='A', household='丙', heat=1, reference='third',
                          status=2)
        self.assertEqual(refused.args[0], 'fund_capacity')
        self.assertEqual(self.rows()['丙']['promises'], [])

        self.do(5, 'field', 'dispute', account='A', id='recheck', reference='complaint')
        paused = self.do(5, 'field', 'payout', account='A', household='甲', heat=1, receipt='receipt-x',
                         status=2)
        self.assertEqual(paused.args[0], 'dispute_pending')
        under_review = self.rows()['甲']
        self.assertEqual(under_review['deliverable_kwh'], 0)
        self.assertEqual(under_review['outstanding_promised_kwh'], 6)

        self.do(6, 'meter', 'reconcile', account='A', shortage=30, dispute='recheck', reference='fixed')
        self.assertEqual(self.rows()['甲']['suggested_funds'], [{'id': 'R', 'heat_kwh': 6}])
        self.assertEqual(self.rows()['乙']['suggested_funds'], [{'id': 'F', 'heat_kwh': 10}])
        self.do(7, 'field', 'payout', account='A', household='甲', heat=6, receipt='receipt-2')
        self.do(7, 'field', 'payout', account='A', household='乙', heat=10, receipt='receipt-3')
        receipts = self.rows()['甲']['receipts']
        self.assertEqual(receipts[0]['funds'], [{'id': 'R', 'heat_kwh': 4}])
        self.assertEqual(receipts[0]['revision_record']['reference'], 'checked')
        self.assertEqual(receipts[0]['revision'], 2)
        self.assertEqual(self.rows()['乙']['receipts'][0]['funds'], [{'id': 'F', 'heat_kwh': 10}])

    def _first_payout(self, order):
        self.boot(account='B', order=order)
        self.do(1, 'meter', 'promise', account='B', household='甲', heat=10, reference='first')
        paid = self.do(2, 'field', 'payout', account='B', household='甲', heat=4, receipt='receipt-1')
        self.assertEqual(paid['receipts'][0]['funds'], [{'id': order[0], 'heat_kwh': 4}])
        return order[1]

    def test_preview_and_payout_follow_the_same_later_fund(self):
        for order, household in [(('F', 'R'), '丙'), (('R', 'F'), '乙')]:
            with self.subTest(order=order):
                self.setUp()
                later = self._first_payout(order)
                self.do(3, 'meter', 'promise', account='B', household=household, heat=8, reference='next')
                self.assertEqual(self.rows('B')[household]['deliverable_kwh'], 8)
                self.assertEqual(self.rows('B')[household]['suggested_funds'],
                                 [{'id': later, 'heat_kwh': 8}])
                paid = self.do(4, 'field', 'payout', account='B', household=household, heat=8,
                               receipt='receipt-2')
                self.assertEqual(paid['receipts'][-1]['funds'], [{'id': later, 'heat_kwh': 8}])
                self.assertEqual({fund['id']: fund['paid_kwh'] for fund in paid['funds']},
                                 {order[0]: 4, later: 8})
                self.assertEqual(self.rows('B')[household]['paid_kwh'], 8)

    def test_same_first_payout_blocks_the_mirrored_follow_up(self):
        for order, blocked in [(('F', 'R'), '乙'), (('R', 'F'), '丙')]:
            with self.subTest(order=order):
                self.setUp()
                self._first_payout(order)
                # 丙/乙 can only be funded from the later fund; 甲 already took
                # 4 of it, leaving 6 < 8.
                refused = self.do(3, 'meter', 'promise', account='B', household=blocked, heat=8,
                                  reference='other', status=2)
                self.assertEqual(refused.args[0], 'fund_capacity')
                self.assertEqual(self.rows('B')[blocked]['promises'], [])
                self.assertEqual(self.rows('B')['甲']['paid_kwh'], 4)

    def test_later_command_cannot_move_an_existing_receipt(self):
        self.boot(account='B')
        self.do(1, 'meter', 'promise', account='B', household='甲', heat=10, reference='first')
        self.do(2, 'field', 'payout', account='B', household='甲', heat=4, receipt='receipt-1')
        self.do(3, 'meter', 'promise', account='B', household='丙', heat=8, reference='next')
        preview = self.rows('B')
        self.assertEqual(preview['甲']['receipts'][0]['funds'], [{'id': 'F', 'heat_kwh': 4}])
        self.assertEqual(preview['甲']['paid_kwh'], 4)
        self.assertEqual(preview['丙']['suggested_funds'], [{'id': 'R', 'heat_kwh': 8}])
        self.assertEqual(self.do(4, 'field', 'payout', account='B', household='丙', heat=8,
                                 receipt='receipt-2')['receipts'][-1]['funds'],
                         [{'id': 'R', 'heat_kwh': 8}])
        self.assertEqual(self.rows('B')['甲']['receipts'][0]['funds'], [{'id': 'F', 'heat_kwh': 4}])

    def test_eligibility_and_invalid_command_keep_existing_promises(self):
        self.boot()
        refused = self.do(1, 'meter', 'fund', id='X', account='A', limit=5, households=['丁'],
                          status=2)
        self.assertEqual(refused.args[0], 'household_outside_account')
        self.do(1, 'meter', 'promise', account='A', household='甲', heat=10, reference='first')
        self.do(1, 'meter', 'promise', account='A', household='乙', heat=10, reference='second')
        denied = self.do(2, 'meter', 'promise', account='A', household='丙', heat=1, reference='third',
                         status=2)
        self.assertEqual(denied.args[0], 'fund_capacity')
        self.assertEqual(self.rows()['丙']['promises'], [])
        self.assertEqual(self.rows()['甲']['promised_kwh'], 10)
        self.assertEqual(self.rows()['乙']['promised_kwh'], 10)

    def test_close_reopen_retry_returns_same_receipt_and_counts_once(self):
        self.boot()
        self.do(1, 'meter', 'promise', account='A', household='甲', heat=10, reference='first')
        first = self.desk.command('payout-key', 2, 'payout', role='field', account='A', household='甲',
                                  heat=4, receipt='receipt-1')
        reopened = Workbench(self.path)
        again = reopened.command('payout-key', 2, 'payout', role='field', account='A', household='甲',
                                 heat=4, receipt='receipt-1')
        self.assertEqual(again, first)
        self.assertEqual(again['receipts'][0]['funds'], [{'id': 'F', 'heat_kwh': 4}])
        handoff = reopened.query(10, 'supplement', district='d', start=0, end=10)
        row = {item['household']: item for item in handoff['rows']}['甲']
        self.assertEqual((row['paid_kwh'], len(row['receipts'])), (4, 1))
        self.assertEqual([(fund['id'], fund['paid_kwh']) for fund in handoff['accounts'][0]['funds']],
                         [('F', 4), ('R', 0)])
