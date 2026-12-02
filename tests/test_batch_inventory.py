"""Offline coverage for numbered batch heat inventory and reservation feasibility.

The acceptance ledger from the feature request is replayed end to end through the
JSON CLI (the same ``do`` / ``query shift`` / ``query meter`` surface the
dispatch crew uses).  This implementation chooses the *reassignable promise*
approach: a reservation only guarantees coverable heat and never locks a batch;
at finalize a joint integer allocation is rebuilt for the current window draw
together with every outstanding reservation, so a later registered qualified
batch can take over an earlier reservation.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from heatdesk.__main__ import main
from heatdesk.workbench import Workbench


class BatchInventoryCLI(unittest.TestCase):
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
        return self.invoke('do', action, '--at', str(at), '--role', role,
                           '--key', key or f'k{self.sequence}', '--data', json.dumps(data),
                           status=status)

    def query(self, at, action, **data):
        return self.invoke('query', action, '--at', str(at), '--data', json.dumps(data))

    def boot_acceptance_ledger(self):
        """The exact ledger of the task specification (reassignment outcome)."""
        self.do(0, 'dispatch', 'district', id='park', effective=0, critical=10, stored=0)
        self.do(0, 'dispatch', 'batch_enable', district='park')
        self.do(0, 'dispatch', 'branch', id='park-loop', district='park')
        self.do(0, 'dispatch', 'source', id='grid', effective=0, capacity=100, min_off=0,
                districts=['park'])
        self.do(0, 'dispatch', 'window', id='w1', start=10, end=20,
                demand={'park': 20}, damaged=[])
        self.do(0, 'dispatch', 'window', id='w2', start=20, end=30,
                demand={'park': 10}, damaged=[])
        self.do(0, 'dispatch', 'window', id='w3', start=30, end=40,
                demand={'park': 10}, damaged=[])
        # Batch A: 10 kWh available across all three windows (minute 10 to 40).
        self.do(1, 'dispatch', 'batch', id='A', district='park', heat=10,
                available_from=10, available_until=40)
        # Reserve the full critical backstop for the next window w2.
        self.do(2, 'dispatch', 'reserve', id='r-w2', district='park', window='w2', heat=10)
        # A second 10 kWh reservation for w3 looks coverable by A alone, but the
        # two reservations together exceed A: the later one must not take effect.
        refused = self.do(3, 'dispatch', 'reserve', id='r-w3', district='park', window='w3',
                          heat=10, status=2)
        self.assertEqual(refused['error'], 'reservation_uncoverable')
        as_of_3 = self.query(3, 'configuration')
        self.assertEqual([r['id'] for r in as_of_3['reservations']], ['r-w2'])
        self.assertEqual([b['id'] for b in as_of_3['batches']], ['A'])
        # Confirmed batch B arrives later and only covers w2 exactly (20..30).
        self.do(4, 'dispatch', 'batch', id='B', district='park', heat=10,
                available_from=20, available_until=30)
        # w1 ultimately receives 10 kWh of real external heat through the
        # unchanged commitment / permit / execution rules.
        self.do(5, 'field', 'permit', id='park-permit', window='w1', branch='park-loop')
        self.do(5, 'dispatch', 'request', id='park-w1', window='w1', branch='park-loop',
                source='grid', heat=10, order=0)
        committed = self.do(6, 'dispatch', 'commit', window='w1')
        self.assertEqual(committed['decisions'][0]['blockers'], [])
        executed = self.do(15, 'field', 'execute', request='park-w1', measured=10,
                           reference='meter-w1')
        self.assertEqual(executed['status'], 'running')

    def finalize_item(self, at, window):
        shift = self.query(at, 'shift', window=window)
        return next(item for item in shift['items'] if item['kind'] == 'finalize'), shift

    def test_acceptance_flow_reassignment_keeps_both_windows_served(self):
        self.boot_acceptance_ledger()

        # At w1's close the shift hands the dispatcher the 0..10 kWh choice.
        item, shift20 = self.finalize_item(20, 'w1')
        self.assertFalse(shift20['window']['finalized'])
        self.assertEqual(item['next_action'], 'finalize')
        self.assertIsNotNone(item['decision'])
        self.assertTrue(item['decision']['required'])
        option = item['decision']['options'][0]
        self.assertEqual((option['district'], option['min_kwh'], option['max_kwh']),
                         ('park', 0, 10))
        decision = item['batch_decisions'][0]
        self.assertEqual((decision['measured_kwh'], decision['backstop_kwh'],
                          decision['extra_max_kwh']), (10, 0, 10))

        # The original no-usage finalize is prompted to complete the decision.
        plain = self.do(20, 'dispatch', 'finalize', window='w1', status=2)
        self.assertEqual(plain['error'], 'extra_decision_required')
        self.assertEqual(plain['details']['options'][0]['max_kwh'], 10)

        # An amount above the acceptable ceiling is returned as a whole.
        over = self.do(20, 'dispatch', 'finalize', window='w1',
                       extra={'park': 11}, status=2)
        self.assertEqual(over['error'], 'extra_usage_unallocatable')
        self.assertEqual(over['details']['max_extra_kwh'], 10)

        # Shift still shows w1 pending; meter shows no deduction and no service.
        item_after, shift_after = self.finalize_item(20, 'w1')
        self.assertFalse(shift_after['window']['finalized'])
        self.assertIsNotNone(item_after['decision'])
        meter20 = self.query(20, 'meter', district='park', start=10, end=40)
        self.assertIsNone(meter20['windows'][0]['service'])
        self.assertEqual({b['id']: (b['used_kwh'], b['remaining_kwh']) for b in meter20['batches']},
                         {'A': (0, 10), 'B': (0, 10)})

        # Confirm 10 kWh extra for w1: reassignment puts w1 on A and keeps
        # r-w2 coverable by the later qualified B.
        done = self.do(20, 'dispatch', 'finalize', key='finalize-w1', window='w1',
                       extra={'park': 10})
        service_w1 = done['service']['park']
        self.assertEqual((service_w1['measured_kwh'], service_w1['storage_used'],
                          service_w1['effective_kwh'], service_w1['shortage_kwh'],
                          service_w1['critical_shortage_kwh']), (10, 10, 20, 0, 0))
        self.assertEqual(service_w1['batch_allocations'],
                         [{'batch': 'A', 'used_kwh': 10}])
        self.assertEqual(done['batch_settlement'][0]['allocations'],
                         [{'batch': 'A', 'used_kwh': 10}])
        self.assertEqual(self.query(20, 'configuration')['batches'][0]['remaining_kwh'], 0)
        active = [r['id'] for r in self.query(20, 'configuration')['reservations']
                  if r['status'] == 'active']
        self.assertEqual(active, ['r-w2'])

        # Journal key replay returns the identical result; changed input conflicts.
        replay = self.do(20, 'dispatch', 'finalize', key='finalize-w1', window='w1',
                         extra={'park': 10})
        self.assertEqual(replay, done)
        conflict = self.do(20, 'dispatch', 'finalize', key='finalize-w1', window='w1',
                           extra={'park': 9}, status=2)
        self.assertEqual(conflict['error'], 'command_id_conflict')

        # w2 uses its reserved backstop automatically; its extra ceiling is zero,
        # so shift offers the ordinary finalize action with no decision.
        item_w2, shift30 = self.finalize_item(30, 'w2')
        self.assertFalse(shift30['window']['finalized'])
        self.assertEqual(item_w2['next_action'], 'finalize')
        self.assertIsNone(item_w2['decision'])
        decision_w2 = item_w2['batch_decisions'][0]
        self.assertEqual((decision_w2['backstop_kwh'], decision_w2['extra_max_kwh'],
                          decision_w2['requires_decision']), (10, 0, False))

        # Finish w2 with no external delivery: B supplies the reserved 10 kWh.
        done_w2 = self.do(30, 'dispatch', 'finalize', window='w2')
        service_w2 = done_w2['service']['park']
        self.assertEqual((service_w2['measured_kwh'], service_w2['storage_used'],
                          service_w2['effective_kwh'], service_w2['shortage_kwh'],
                          service_w2['critical_shortage_kwh']), (0, 10, 10, 0, 0))
        self.assertEqual(service_w2['batch_allocations'],
                         [{'batch': 'B', 'used_kwh': 10}])
        self.assertEqual(service_w2['reservation_settlements'],
                         [{'id': 'r-w2', 'heat_kwh': 10, 'applied_kwh': 10,
                           'status': 'fulfilled'}])

        # Meter cross-check over the whole span: w2 got 10 kWh storage with zero
        # shortage, and w1's frozen result matches its first finalization.
        meter40 = self.query(40, 'meter', district='park', start=10, end=40)
        windows = {w['id']: w for w in meter40['windows']}
        self.assertEqual(windows['w1']['service']['batch_allocations'],
                         [{'batch': 'A', 'used_kwh': 10}])
        self.assertEqual((windows['w1']['service']['storage_used'],
                          windows['w1']['service']['shortage_kwh']), (10, 0))
        self.assertEqual((windows['w2']['service']['storage_used'],
                          windows['w2']['service']['shortage_kwh']), (10, 0))
        self.assertEqual({b['id']: (b['used_kwh'], b['remaining_kwh'])
                          for b in meter40['batches']},
                         {'A': (10, 0), 'B': (10, 0)})
        self.assertEqual({r['id']: r['status'] for r in meter40['reservations']},
                         {'r-w2': 'fulfilled'})

        # Reopening the ledger through the library API replays the same facts.
        reopened = Workbench(self.db)
        meter_replay = reopened.query(40, 'meter', district='park', start=10, end=40)
        self.assertEqual({w['id']: w['service']['storage_used'] for w in meter_replay['windows']
                          if w['service']}, {'w1': 10, 'w2': 10})

    def test_legacy_district_without_batch_enable_keeps_single_balance(self):
        self.do(0, 'dispatch', 'district', id='leg', effective=0, critical=10, stored=10)
        self.do(0, 'dispatch', 'branch', id='leg-loop', district='leg')
        self.do(0, 'dispatch', 'source', id='grid', effective=0, capacity=100, min_off=0,
                districts=['leg'])
        self.do(0, 'dispatch', 'window', id='w1', start=10, end=20,
                demand={'leg': 20}, damaged=[])
        self.do(0, 'dispatch', 'window', id='w2', start=20, end=30,
                demand={'leg': 10}, damaged=[])
        self.do(5, 'field', 'permit', id='p1', window='w1', branch='leg-loop')
        self.do(5, 'dispatch', 'request', id='q1', window='w1', branch='leg-loop',
                source='grid', heat=10, order=0)
        self.do(6, 'dispatch', 'commit', window='w1')
        self.do(15, 'field', 'execute', request='q1', measured=10, reference='r1')

        item, _ = self.finalize_item(20, 'w1')
        self.assertIsNone(item['decision'])
        self.assertEqual(item['batch_decisions'], [])
        self.do(20, 'dispatch', 'finalize', window='w1')
        s1 = self.query(20, 'meter', district='leg', start=10, end=20)['windows'][0]['service']
        # Old single-balance rule: 10 carried stored kWh covers the 10 kWh gap.
        self.assertEqual((s1['storage_used'], s1['shortage_kwh'], s1['stored_remaining_kwh']),
                         (10, 0, 0))

        item_w2, _ = self.finalize_item(30, 'w2')
        self.assertIsNone(item_w2['decision'])
        # Extra batch usage is meaningless for a district never enabled.
        rejected = self.do(30, 'dispatch', 'finalize', window='w2',
                           extra={'leg': 1}, status=2)
        self.assertEqual(rejected['error'], 'invalid_extra_district')
        # The original finalize entry point still closes the window.
        self.do(30, 'dispatch', 'finalize', window='w2')
        s2 = self.query(30, 'meter', district='leg', start=20, end=30)['windows'][0]['service']
        # The exhausted single balance carries nothing into w2: shortage remains 10.
        self.assertEqual((s2['storage_used'], s2['shortage_kwh']), (0, 10))

    def test_batch_registration_and_reservation_rules(self):
        self.do(0, 'dispatch', 'district', id='d', effective=0, critical=10, stored=0)
        # Batches require explicit enablement first.
        disabled = self.do(0, 'dispatch', 'batch', id='A', district='d', heat=10,
                            available_from=10, available_until=20, status=2)
        self.assertEqual(disabled['error'], 'batch_management_disabled')
        self.do(0, 'dispatch', 'batch_enable', district='d')
        already = self.do(0, 'dispatch', 'batch_enable', district='d', status=2)
        self.assertEqual(already['error'], 'batch_already_enabled')
        self.do(0, 'dispatch', 'window', id='w', start=10, end=20,
                demand={'d': 10}, damaged=[])
        # Interval must be strictly positive and endpoint ordering valid.
        bad_interval = self.do(1, 'dispatch', 'batch', id='Bad', district='d', heat=10,
                               available_from=10, available_until=10, status=2)
        self.assertEqual(bad_interval['error'], 'invalid_batch_interval')
        # A confirmed batch with enough stock to back the baseline reservation.
        self.do(1, 'dispatch', 'batch', id='A', district='d', heat=20,
                available_from=10, available_until=30)
        # A reservation may not exceed the critical service baseline.
        over_critical = self.do(2, 'dispatch', 'reserve', id='r1', district='d', window='w',
                                heat=11, status=2)
        self.assertEqual(over_critical['error'], 'reservation_above_critical')
        self.do(2, 'dispatch', 'reserve', id='r1', district='d', window='w', heat=6)
        # Aggregate reservations for one window are capped at the baseline too.
        over_aggregate = self.do(3, 'dispatch', 'reserve', id='r2', district='d', window='w',
                                 heat=5, status=2)
        self.assertEqual(over_aggregate['error'], 'reservation_over_critical')
        # Duplicate batch ids and unknown districts follow the usual codes.
        duplicate = self.do(4, 'dispatch', 'batch', id='A', district='d', heat=10,
                            available_from=10, available_until=20, status=2)
        self.assertEqual(duplicate['error'], 'already_exists')
        unknown = self.do(4, 'dispatch', 'reserve', id='r3', district='nope', window='w',
                          heat=1, status=2)
        self.assertEqual(unknown['error'], 'unknown_record')

    def test_partial_backstop_is_used_first_and_remainder_released(self):
        # critical=10; w1 demand 20 with 6 kWh measured delivery.  The 10 kWh
        # reservation only needs 4 kWh to close the critical gap; the other 6
        # are released at finalize.  The dispatcher may then draw the remaining
        # demand gap from the batch, provided future promises stay coverable.
        self.do(0, 'dispatch', 'district', id='p', effective=0, critical=10, stored=0)
        self.do(0, 'dispatch', 'batch_enable', district='p')
        self.do(0, 'dispatch', 'branch', id='p-loop', district='p')
        self.do(0, 'dispatch', 'source', id='grid', effective=0, capacity=100, min_off=0,
                districts=['p'])
        self.do(0, 'dispatch', 'window', id='w1', start=10, end=20,
                demand={'p': 20}, damaged=[])
        self.do(0, 'dispatch', 'window', id='w2', start=20, end=30,
                demand={'p': 10}, damaged=[])
        # One batch of 20 kWh covers both windows, then both windows reserve 10.
        self.do(1, 'dispatch', 'batch', id='S', district='p', heat=20,
                available_from=10, available_until=30)
        self.do(2, 'dispatch', 'reserve', id='r-w1', district='p', window='w1', heat=10)
        self.do(2, 'dispatch', 'reserve', id='r-w2', district='p', window='w2', heat=10)
        self.do(5, 'field', 'permit', id='perm1', window='w1', branch='p-loop')
        self.do(5, 'dispatch', 'request', id='q1', window='w1', branch='p-loop',
                source='grid', heat=6, order=0)
        self.do(6, 'dispatch', 'commit', window='w1')
        self.do(15, 'field', 'execute', request='q1', measured=6, reference='read-6')

        item, _ = self.finalize_item(20, 'w1')
        decision = item['batch_decisions'][0]
        # measured 6 -> critical gap 4 -> automatic backstop 4.  Keeping
        # r-w2's 10 coverable from S (20) leaves 6 of extra headroom for w1.
        self.assertEqual(decision['backstop_kwh'], 4)
        self.assertEqual(decision['extra_max_kwh'], 6)

        # Ask for extra 10: w1 would draw 14 and together with r-w2's 10 exceed
        # S's 20 -> the whole attempt is rejected and stock stays untouched.
        too_much = self.do(20, 'dispatch', 'finalize', window='w1',
                           extra={'p': 10}, status=2)
        self.assertEqual(too_much['error'], 'extra_usage_unallocatable')
        self.assertEqual({b['id']: b['used_kwh'] for b in self.query(20, 'configuration')['batches']},
                         {'S': 0})

        # extra=6: w1 draws 4 backstop + 6 extra = 10 from S; r-w2 keeps 10.
        done = self.do(20, 'dispatch', 'finalize', window='w1', extra={'p': 6})
        s1 = done['service']['p']
        self.assertEqual((s1['measured_kwh'], s1['storage_used'], s1['effective_kwh'],
                          s1['shortage_kwh']), (6, 10, 16, 4))
        self.assertEqual(s1['batch_allocations'], [{'batch': 'S', 'used_kwh': 10}])
        self.assertEqual(s1['reservation_settlements'],
                         [{'id': 'r-w1', 'heat_kwh': 10, 'applied_kwh': 4, 'status': 'released'}])
        # w2 finalizes with its reserved 10 from the remainder of S.
        self.do(30, 'dispatch', 'finalize', window='w2')
        meter_w2 = self.query(30, 'meter', district='p', start=20, end=30)
        self.assertEqual([w['id'] for w in meter_w2['windows']], ['w2'])
        s2 = meter_w2['windows'][0]['service']
        self.assertEqual((s2['storage_used'], s2['shortage_kwh']), (10, 0))
        self.assertEqual(s2['batch_allocations'], [{'batch': 'S', 'used_kwh': 10}])
        final_batches = self.query(40, 'meter', district='p', start=10, end=30)['batches']
        self.assertEqual([(b['id'], b['used_kwh'], b['remaining_kwh']) for b in final_batches],
                         [('S', 20, 0)])

    def test_window_draw_can_split_across_qualified_batches(self):
        self.do(0, 'dispatch', 'district', id='q', effective=0, critical=10, stored=0)
        self.do(0, 'dispatch', 'batch_enable', district='q')
        self.do(0, 'dispatch', 'window', id='w1', start=10, end=20,
                demand={'q': 20}, damaged=[])
        self.do(1, 'dispatch', 'batch', id='A', district='q', heat=12,
                available_from=10, available_until=20)
        self.do(1, 'dispatch', 'batch', id='B', district='q', heat=8,
                available_from=10, available_until=20)
        item, _ = self.finalize_item(20, 'w1')
        option = item['decision']['options'][0]
        self.assertEqual(option['max_kwh'], 20)
        done = self.do(20, 'dispatch', 'finalize', window='w1', extra={'q': 20})
        allocations = done['service']['q']['batch_allocations']
        self.assertEqual(sum(line['used_kwh'] for line in allocations), 20)
        self.assertEqual({line['batch']: line['used_kwh'] for line in allocations},
                         {'A': 12, 'B': 8})
        self.assertEqual(done['service']['q']['shortage_kwh'], 0)


class BatchInventoryDirectAPI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'desk.db'
        self.desk = Workbench(self.path)
        self.sequence = 0

    def do(self, at, role, action, **data):
        self.sequence += 1
        return self.desk.command(str(self.sequence), at, action, role=role, **data)

    def test_alias_action_and_field_spellings_share_one_ledger(self):
        self.do(0, 'dispatch', 'district', id='a', effective=0, critical=5, stored=0)
        self.do(0, 'dispatch', 'enable_batches', id='a')  # alias action + id field
        self.do(0, 'dispatch', 'window', id='w', start=5, end=15,
                demand={'a': 5}, damaged=[])
        batch = self.do(1, 'dispatch', 'batches', id='X', district='a', kwh=5,
                        start=5, end=15)  # alias action + field aliases
        self.assertEqual(batch['remaining_kwh'], 5)
        reservation = self.do(2, 'dispatch', 'reservation', id='r', district='a',
                             window_id='w', amount=5)  # alias action + field aliases
        self.assertEqual(reservation['status'], 'active')
        snapshot = Workbench(self.path).query(10, 'configuration')
        self.assertEqual([b['id'] for b in snapshot['batches']], ['X'])
        self.assertEqual([r['id'] for r in snapshot['reservations']], ['r'])


if __name__ == '__main__':
    unittest.main()
