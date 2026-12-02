"""Offline acceptance cases for batch window rescheduling (改期).

These cases encode the rolling-heat scenario from the task brief:

* minute-5 handling of A=[10,14), B=[20,24) sharing a 10 kWh / min-off 4
  source, each with one 10 kWh committed request and an issued permit;
* the two selection principles (fewest moved windows vs smallest maximum
  move), the global-vs-greedy trap (10 + 17 leaves only 3 minutes off);
* a second ledger where a source version effective at 21 raises min-off to
  11 before commitments are taken;
* the infeasible A={10}, B={17} submission and whole-batch rollback;
* the field handoff after a successful move: historical shift queries still
  show the old permits, moved windows need re-issued permits, stale permit
  ids cannot start trials, and the original commitment id delivers the
  promised 10 kWh in the new slot;
* old permits never revive, even when a window is moved back to its original
  slot;
* idempotent retry with the same command key and reopening from SQLite.
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from heatdesk.__main__ import main
from heatdesk.reschedule import (ScheduleError, evaluate, extract_submission,
                                 prepare_batch, solve)
from heatdesk.workbench import RuleError, State, Workbench

CANDIDATES = [
    {'id': 'A', 'starts': [7, 10]},
    {'id': 'B', 'starts': [17, 24]},
]


def seed_scenario(path, *, min_off_version=None, capacity=10, min_off=4,
                  demand=10, district_critical=0, permits=True):
    """Build the canonical A/B ledger described in the brief."""
    desk = Workbench(path)
    counter = {'seq': 0}

    def do(at, role, action, key=None, **data):
        counter['seq'] += 1
        return desk.command(key or f'cmd-{counter["seq"]}', at, action,
                            role=role, **data)

    do(0, 'dispatch', 'district', id='heat', effective=0,
       critical=district_critical, stored=0)
    do(0, 'dispatch', 'source', id='shared', effective=0, capacity=capacity,
       min_off=min_off, districts=['heat'])
    do(0, 'dispatch', 'branch', id='A-loop', district='heat')
    do(0, 'dispatch', 'branch', id='B-loop', district='heat')
    do(0, 'dispatch', 'window', id='A', start=10, end=14,
       demand={'heat': demand}, damaged=[])
    do(0, 'dispatch', 'window', id='B', start=20, end=24,
       demand={'heat': demand}, damaged=[])
    if permits:
        do(0, 'field', 'permit', id='A-permit', window='A', branch='A-loop')
        do(0, 'field', 'permit', id='B-permit', window='B', branch='B-loop')
    if min_off_version is not None:
        effective, new_min_off = min_off_version
        # Registered before the commitments, exactly as in the brief.
        do(0, 'dispatch', 'source', id='shared', effective=effective,
           capacity=capacity, min_off=new_min_off, districts=['heat'])
    do(0, 'dispatch', 'request', id='A-heat', window='A', branch='A-loop',
       source='shared', heat=demand, order=0)
    do(0, 'dispatch', 'request', id='B-heat', window='B', branch='B-loop',
       source='shared', heat=demand, order=0)
    do(1, 'dispatch', 'commit', window='A')
    do(1, 'dispatch', 'commit', window='B')
    return desk, do


def commitment_item(shift, request_id):
    return next(item for item in shift['items']
                if item['kind'] == 'commitment' and item['id'] == request_id)


class RescheduleApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'desk.db'

    def seed(self, **kwargs):
        return seed_scenario(self.db, **kwargs)

    def reschedule(self, do, key='resched', principle='min_changes',
                   windows=None, at=5):
        return do(at, 'dispatch', 'reschedule', key=key, principle=principle,
                  windows=CANDIDATES if windows is None else windows)

    def test_min_changes_picks_10_24_and_a_keeps_its_permit(self):
        desk, do = self.seed()
        result = self.reschedule(do, key='rs-changes', principle='min_changes')
        self.assertEqual([(w['id'], w['new_start']) for w in result['windows']],
                         [('A', 10), ('B', 24)])
        self.assertEqual(result['principle'], 'min_changes')
        self.assertEqual(result['changed_windows'], 1)
        self.assertEqual(result['total_move_minutes'], 4)
        self.assertEqual(result['max_move_minutes'], 4)
        self.assertEqual(result['feasible_schedules'], 3)
        by_id = {w['id']: w for w in result['windows']}
        self.assertFalse(by_id['A']['moved'])
        self.assertEqual(by_id['A']['move_minutes'], 0)
        self.assertTrue(by_id['A']['permit_valid'])
        self.assertEqual(by_id['A']['permit_id'], 'A-permit')
        self.assertTrue(by_id['B']['moved'])
        self.assertEqual(by_id['B']['move_minutes'], 4)
        self.assertFalse(by_id['B']['permit_valid'])
        self.assertIsNone(by_id['B']['permit_id'])
        self.assertEqual(by_id['B']['previous_permit_ids'], ['B-permit'])

        fresh = Workbench(self.db)
        field_a = fresh.query(5, 'field', window='A')
        field_b = fresh.query(5, 'field', window='B')
        self.assertEqual(field_a['window']['start'], 10)
        self.assertEqual(field_a['branch_blockers']['A-loop'], [])
        self.assertEqual(field_b['window']['start'], 24)
        self.assertEqual([b['code'] for b in field_b['branch_blockers']['B-loop']],
                         ['permit_required'])
        # The stale permit record is retained for history and audits.
        self.assertEqual([p['id'] for p in field_b['permits']], ['B-permit'])
        self.assertEqual(field_b['permits'][0]['plan_rev'], 0)
        self.assertEqual(field_b['window']['plan_rev'], 1)

    def test_min_max_picks_7_17_and_both_permits_go_stale(self):
        desk, do = self.seed()
        result = self.reschedule(do, key='rs-max', principle='min_max_move')
        self.assertEqual([(w['id'], w['new_start']) for w in result['windows']],
                         [('A', 7), ('B', 17)])
        self.assertEqual(result['changed_windows'], 2)
        self.assertEqual(result['total_move_minutes'], 6)
        self.assertEqual(result['max_move_minutes'], 3)
        for window_id, branch, permit_id in [('A', 'A-loop', 'A-permit'),
                                             ('B', 'B-loop', 'B-permit')]:
            field = Workbench(self.db).query(5, 'field', window=window_id)
            self.assertEqual(field['window']['plan_rev'], 1)
            codes = [block['code'] for block in field['branch_blockers'][branch]]
            self.assertIn('permit_required', codes)
            permit = next(p for p in field['permits'] if p['id'] == permit_id)
            self.assertEqual(permit['plan_rev'], 0)

    def test_nearest_per_window_combo_10_17_is_infeasible_and_rolls_back(self):
        desk, do = self.seed()
        with self.assertRaises(RuleError) as raised:
            self.reschedule(do, key='bad-combo', principle='min_changes',
                            windows=[{'id': 'A', 'starts': [10]},
                                     {'id': 'B', 'starts': [17]}])
        self.assertEqual(raised.exception.args[0], 'no_feasible_schedule')
        details = raised.exception.args[1]
        self.assertEqual(details['windows'], ['A', 'B'])
        self.assertEqual(details['combinations'], 1)

        # Whole submission rolled back: original times and permits stand.
        shift_a = Workbench(self.db).query(5, 'shift', window='A')
        shift_b = Workbench(self.db).query(5, 'shift', window='B')
        self.assertEqual((shift_a['window']['start'], shift_a['window']['end']), (10, 14))
        self.assertEqual((shift_b['window']['start'], shift_b['window']['end']), (20, 24))
        self.assertEqual(commitment_item(shift_a, 'A-heat')['permit']['id'], 'A-permit')
        self.assertEqual(commitment_item(shift_b, 'B-heat')['permit']['id'], 'B-permit')
        self.assertEqual(Workbench(self.db).query(10, 'field', window='A')
                         ['branch_blockers']['A-loop'], [])
        self.assertEqual(Workbench(self.db).query(20, 'field', window='B')
                         ['branch_blockers']['B-loop'], [])
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM journal WHERE action='reschedule'").fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM journal WHERE command_id='bad-combo'").fetchone()[0], 0)

    def test_min_off_version_effective_at_21_forces_7_17_under_both_principles(self):
        for principle, key in [('min_changes', 'v21-changes'),
                                ('min_max_move', 'v21-max')]:
            db = Path(self.tmp.name) / f'v21-{principle}.db'
            desk, do = seed_scenario(db, min_off_version=(21, 11))
            # The original schedule remains valid under the old version.
            field_b = Workbench(db).query(1, 'field', window='B')
            self.assertEqual({r['id']: r['status'] for r in field_b['requests']}['B-heat'],
                             'committed')
            result = do(5, 'dispatch', 'reschedule', key=key, principle=principle,
                        windows=CANDIDATES)
            self.assertEqual([(w['id'], w['new_start']) for w in result['windows']],
                             [('A', 7), ('B', 17)])
            # Only (7,17) and (7,24) survive the 11-minute rule at B's late start.
            self.assertEqual(result['feasible_schedules'], 2)

    def test_lexicographic_tiebreak_on_equal_scores(self):
        symmetric = [{'id': 'A', 'starts': [7, 13]},
                     {'id': 'B', 'starts': [17, 23]}]
        for principle in ('min_changes', 'min_max_move'):
            db = Path(self.tmp.name) / f'tie-{principle}.db'
            desk, do = seed_scenario(db, capacity=100, min_off=0)
            result = do(5, 'dispatch', 'reschedule', key=f'tie-{principle}',
                        principle=principle, windows=symmetric)
            # Every combination has identical objective scores; the lex-smallest
            # new-start vector in original window order is (7, 17).
            self.assertEqual([w['new_start'] for w in result['windows']], [7, 17])
            self.assertEqual(result['feasible_schedules'], 4)

    def test_principle_is_remembered_when_a_later_submission_omits_it(self):
        desk, do = self.seed()
        first = self.reschedule(do, key='rs-max', principle='min_max_move')
        self.assertEqual([w['new_start'] for w in first['windows']], [7, 17])
        second = do(6, 'dispatch', 'reschedule', key='rs-again',
                    windows=[{'id': 'A', 'starts': [7]}, {'id': 'B', 'starts': [17]}])
        self.assertEqual(second['principle'], 'min_max_move')
        self.assertEqual([w['new_start'] for w in second['windows']], [7, 17])

    def test_moving_back_to_original_slot_does_not_revive_old_permits(self):
        desk, do = self.seed()
        # First move: B 20 -> 24 (generation 1); issue the permit for it.
        first = do(5, 'dispatch', 'reschedule', key='r1', principle='min_changes',
                   windows=[{'id': 'A', 'starts': [10]}, {'id': 'B', 'starts': [24]}])
        self.assertEqual(next(w for w in first['windows'] if w['id'] == 'B')['plan_rev'], 1)
        permit_2 = do(6, 'field', 'permit', key='pb2', id='B-permit-2',
                      window='B', branch='B-loop')
        self.assertEqual(permit_2['plan_rev'], 1)
        # Second move: B 24 -> 20 (generation 2), via the mapping payload shape.
        second = do(7, 'dispatch', 'reschedule', key='r2', principle='min_changes',
                    windows={'B': [20]})
        b_window = next(w for w in second['windows'] if w['id'] == 'B')
        self.assertEqual((b_window['old_start'], b_window['new_start'], b_window['plan_rev']),
                         (24, 20, 2))

        field_b = Workbench(self.db).query(20, 'field', window='B')
        self.assertEqual(field_b['window']['start'], 20)
        self.assertEqual([b['code'] for b in field_b['branch_blockers']['B-loop']],
                         ['permit_required'])
        # Both earlier permit generations are dead, including the original one
        # whose window now sits back at the original time.
        for permit_id in ('B-permit', 'B-permit-2'):
            with self.assertRaises(RuleError) as raised:
                do(20, 'field', 'trial', key=f'trial-{permit_id}', id=f't-{permit_id}',
                   permit=permit_id, deadline=30)
            self.assertEqual(raised.exception.args[0], 'permit_not_current')

        # Finish A first (its slot never moved) so the B trial gate is reachable.
        do(10, 'field', 'execute', key='exec-A', request='A-heat', measured=10,
           reference='A-flow')
        do(14, 'dispatch', 'finalize', key='fin-A', window='A')
        permit_3 = do(20, 'field', 'permit', key='pb3', id='B-permit-3',
                      window='B', branch='B-loop')
        self.assertEqual(permit_3['plan_rev'], 2)
        trial = do(20, 'field', 'trial', key='trial-p3', id='B-trial-3',
                   permit='B-permit-3', deadline=30)
        self.assertEqual(trial['permit'], 'B-permit-3')
        # Resolve the trial with a passing reviewed result; the undamaged
        # branch then has no gate blockers under the new generation permit.
        do(20, 'field', 'evidence', key='ev-p3', id='B-ev-3', kind='trial',
           target='B-trial-3', outcome='pass', reference='trial-log-3')
        do(20, 'meter', 'review', key='rev-p3', evidence='B-ev-3', accepted=True,
           reference='trial-signoff-3')
        self.assertEqual(Workbench(self.db).query(20, 'field', window='B')
                         ['branch_blockers']['B-loop'], [])

    def test_eligibility_and_input_validation(self):
        desk, do = self.seed()
        # A starts at 10; an execution attempt at 10 does not move it, but the
        # window is now started and cannot be rescheduled.
        do(10, 'field', 'execute', key='exec-A', request='A-heat', measured=10,
           reference='A-flow')
        with self.assertRaises(RuleError) as raised:
            self.reschedule(do, key='rs-started', at=10,
                            windows=[{'id': 'A', 'starts': [12]}])
        self.assertEqual(raised.exception.args[0], 'window_started')

        do(14, 'dispatch', 'finalize', key='fin-A', window='A')
        with self.assertRaises(RuleError) as raised:
            self.reschedule(do, key='rs-closed', at=14,
                            windows=[{'id': 'A', 'starts': [16]}])
        self.assertEqual(raised.exception.args[0], 'window_closed')

        with self.assertRaises(RuleError) as raised:
            self.reschedule(do, key='rs-missing', at=15,
                            windows=[{'id': 'ghost', 'starts': [10]}])
        self.assertEqual(raised.exception.args[0], 'unknown_record')

        with self.assertRaises(RuleError) as raised:
            self.reschedule(do, key='rs-early', at=16,
                            windows=[{'id': 'B', 'starts': [4]}])
        self.assertEqual(raised.exception.args[0], 'candidate_before_handling')

        with self.assertRaises(RuleError) as raised:
            do(17, 'dispatch', 'reschedule', key='rs-principle',
               principle='bogus', windows=CANDIDATES)
        self.assertEqual(raised.exception.args[0], 'invalid_principle')

        with self.assertRaises(RuleError) as raised:
            desk.command('rs-role', 18, 'reschedule', role='field',
                         principle='min_changes', windows=CANDIDATES)
        self.assertEqual(raised.exception.args[0], 'role_not_authorized')


class RescheduleSolverUnitTests(unittest.TestCase):
    """Direct checks of the pure feasibility evaluator."""

    def _state(self):
        state = State()
        state.at = 5
        state.districts['d'] = [dict(id='d', effective=0, critical=0, stored=0)]
        state.sources['s'] = [dict(id='s', effective=0, capacity=10, min_off=4,
                                    districts=['d'])]
        state.branches['b'] = dict(id='b', district='d', boundary=None)
        state.windows['A'] = dict(id='A', start=10, end=14, demand={'d': 10},
                                  damaged=[], finalized=False, plan_rev=0)
        state.windows['C'] = dict(id='C', start=15, end=19, demand={'d': 10},
                                  damaged=[], finalized=False, plan_rev=0)
        state.requests['rA'] = dict(id='rA', window='A', branch='b', district='d',
                                    source='s', heat=10, status='committed')
        state.requests['rC'] = dict(id='rC', window='C', branch='b', district='d',
                                    source='s', heat=10, status='completed')
        return state

    def test_overlap_with_fixed_window_is_blocked(self):
        state = self._state()
        _, batch = extract_submission(
            {'principle': 'min_changes', 'windows': [{'id': 'A', 'starts': [12]}]}, None)
        batch = prepare_batch(state, batch)
        blockers = evaluate(state, batch, {'A': 12})
        self.assertTrue(any(b['code'] == 'window_overlap' and b['other'] == 'C'
                            for b in blockers), blockers)

    def test_completed_occupancy_counts_for_min_off(self):
        state = self._state()
        _, batch = extract_submission(
            {'principle': 'min_changes', 'windows': [{'id': 'A', 'starts': [20]}]}, None)
        batch = prepare_batch(state, batch)
        blockers = evaluate(state, batch, {'A': 20})
        # C is completed at [15,19); A at [20,24) leaves 1 minute < min_off 4.
        self.assertTrue(any(b['code'] == 'source_min_off' and b['windows'] == ['C', 'A']
                            for b in blockers), blockers)

    def test_order_preservation_is_enforced(self):
        state = self._state()
        state.windows['D'] = dict(id='D', start=30, end=34, demand={'d': 10},
                                  damaged=[], finalized=False, plan_rev=0)
        state.requests['rD'] = dict(id='rD', window='D', branch='b', district='d',
                                    source='s', heat=10, status='committed')
        _, batch = extract_submission({'principle': 'min_changes', 'windows': [
            {'id': 'A', 'starts': [32]}, {'id': 'D', 'starts': [10]}]}, None)
        batch = prepare_batch(state, batch)
        # Submission order is canonicalised to original order (A before D); the
        # crossed assignment puts A at [32,36) and D at [10,14).
        blockers = evaluate(state, batch, {'A': 32, 'D': 10})
        self.assertTrue(any(b['code'] == 'window_order_changed' for b in blockers),
                        blockers)

    def test_min_off_uses_version_effective_at_later_new_start(self):
        state = State()
        state.at = 5
        state.districts['d'] = [dict(id='d', effective=0, critical=0, stored=0)]
        state.sources['s'] = [
            dict(id='s', effective=0, capacity=10, min_off=4, districts=['d']),
            dict(id='s', effective=21, capacity=10, min_off=11, districts=['d']),
        ]
        state.branches['b'] = dict(id='b', district='d', boundary=None)
        state.windows['A'] = dict(id='A', start=10, end=14, demand={'d': 10},
                                  damaged=[], finalized=False, plan_rev=0)
        state.windows['B'] = dict(id='B', start=20, end=24, demand={'d': 10},
                                  damaged=[], finalized=False, plan_rev=0)
        state.requests['rA'] = dict(id='rA', window='A', branch='b', district='d',
                                    source='s', heat=10, status='committed')
        state.requests['rB'] = dict(id='rB', window='B', branch='b', district='d',
                                    source='s', heat=10, status='committed')
        _, batch = extract_submission({'principle': 'min_changes', 'windows': [
            {'id': 'A', 'starts': [10, 7]}, {'id': 'B', 'starts': [24, 17]}]}, None)
        batch = prepare_batch(state, batch)
        blocked = evaluate(state, batch, {'A': 10, 'B': 24})
        self.assertTrue(any(b['code'] == 'source_min_off' and b['minutes'] == 11
                            for b in blocked), blocked)
        # B at 17 still precedes the 21 effective time, so min-off stays 4 and
        # the (7, 17) arrangement leaves a 6-minute gap.
        ok = evaluate(state, batch, {'A': 7, 'B': 17})
        self.assertFalse(any(b['code'] == 'source_min_off' for b in ok), ok)

    def test_solve_raises_when_nothing_feasible(self):
        state = self._state()
        _, raw = extract_submission(
            {'principle': 'min_changes', 'windows': [{'id': 'A', 'starts': [20]}]}, None)
        with self.assertRaises(ScheduleError) as raised:
            solve(state, raw, 'min_changes')
        self.assertEqual(raised.exception.code, 'no_feasible_schedule')


class RescheduleAcceptanceCliTests(unittest.TestCase):
    """End-to-end offline acceptance through the ``python -m heatdesk`` entry."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'operations.sqlite3'
        self.sequence = 0

    def invoke(self, *args, status=0):
        output = StringIO()
        with patch.object(sys, 'argv', ['heatdesk', '--db', str(self.db), *args]), \
                redirect_stdout(output):
            result = main()
        self.assertEqual(result, status, output.getvalue())
        return json.loads(output.getvalue())

    def do(self, at, role, action, *, key=None, status=0, **data):
        self.sequence += 1
        return self.invoke('do', action, '--at', str(at), '--role', role,
                           '--key', key or str(self.sequence),
                           '--data', json.dumps(data), status=status)

    def query(self, at, action, **data):
        return self.invoke('query', action, '--at', str(at), '--data', json.dumps(data))

    def seed_cli(self):
        self.do(0, 'dispatch', 'district', id='heat', effective=0, critical=0, stored=0)
        self.do(0, 'dispatch', 'source', id='shared', effective=0, capacity=10,
                min_off=4, districts=['heat'])
        self.do(0, 'dispatch', 'branch', id='A-loop', district='heat')
        self.do(0, 'dispatch', 'branch', id='B-loop', district='heat')
        self.do(0, 'dispatch', 'window', id='A', start=10, end=14,
                demand={'heat': 10}, damaged=[])
        self.do(0, 'dispatch', 'window', id='B', start=20, end=24,
                demand={'heat': 10}, damaged=[])
        self.do(0, 'field', 'permit', id='A-permit', window='A', branch='A-loop')
        self.do(0, 'field', 'permit', id='B-permit', window='B', branch='B-loop')
        self.do(0, 'dispatch', 'request', id='A-heat', window='A', branch='A-loop',
                source='shared', heat=10, order=0)
        self.do(0, 'dispatch', 'request', id='B-heat', window='B', branch='B-loop',
                source='shared', heat=10, order=0)
        self.do(1, 'dispatch', 'commit', window='A')
        self.do(1, 'dispatch', 'commit', window='B')

    def test_min_changes_handoff_meter_and_same_key_retry_reopen(self):
        self.seed_cli()
        payload = {'principle': 'min_changes', 'windows': CANDIDATES}
        first = self.do(5, 'dispatch', 'reschedule', key='resched-main', **payload)
        self.assertEqual([(w['id'], w['new_start']) for w in first['windows']],
                         [('A', 10), ('B', 24)])

        # After the change, a shift query as of before minute 5 still shows the
        # original slots and the original permits.
        old_shift_b = self.query(4, 'shift', window='B')
        self.assertEqual((old_shift_b['window']['start'], old_shift_b['window']['end']),
                         (20, 24))
        old_b = commitment_item(old_shift_b, 'B-heat')
        self.assertEqual(old_b['permit']['id'], 'B-permit')
        self.assertEqual(old_b['permit']['plan_rev'], 0)
        old_shift_a = self.query(4, 'shift', window='A')
        self.assertEqual(commitment_item(old_shift_a, 'A-heat')['permit']['id'], 'A-permit')

        # At A's selected slot the crew runs A and closes it before B's slot.
        run_a = self.do(10, 'field', 'execute', key='exec-A', request='A-heat',
                        measured=10, reference='A-flow-register')
        self.assertEqual(run_a['status'], 'running')
        self.do(14, 'dispatch', 'finalize', key='finalize-A', window='A')
        field_a_done = self.query(14, 'field', window='A')
        self.assertEqual(next(r for r in field_a_done['requests']
                              if r['id'] == 'A-heat')['status'], 'completed')

        # At B's new start the handoff must demand a re-issued permit.
        shift_b = self.query(24, 'shift', window='B')
        item_b = commitment_item(shift_b, 'B-heat')
        self.assertEqual(item_b['disposition'], 'waiting')
        self.assertIsNone(item_b['next_action'])
        self.assertIsNone(item_b['permit'])
        self.assertIn('permit_required', [b['code'] for b in item_b['blockers']])

        # Driving B's original commitment with the old permit gate is blocked.
        blocked = self.do(24, 'field', 'execute', key='exec-B-blocked',
                          request='B-heat', measured=10, reference='B-early-reading')
        self.assertEqual(blocked['status'], 'committed')
        self.assertIn('permit_required',
                      [b['code'] for b in blocked['attempt']['blockers']])

        # Re-issue a permit bound to the new schedule generation.
        new_permit = self.do(24, 'field', 'permit', key='permit-B-2-cmd',
                             id='B-permit-2', window='B', branch='B-loop')
        self.assertEqual(new_permit['plan_rev'], 1)

        # A trial launched with the OLD permit id is still rejected and leaves
        # no trial record behind.
        rejected_trial = self.do(24, 'field', 'trial', key='trial-old-permit',
                                 id='B-trial-old', permit='B-permit', deadline=30,
                                 status=2)
        self.assertEqual(rejected_trial['error'], 'permit_not_current')
        self.assertEqual(self.query(24, 'field', window='B')['trials'], [])

        # With the new permit the handoff can emit the execute action.
        ready_shift = self.query(24, 'shift', window='B')
        ready_item = commitment_item(ready_shift, 'B-heat')
        self.assertEqual(ready_item['disposition'], 'crew')
        self.assertEqual(ready_item['next_action'], 'execute')
        self.assertEqual(ready_item['blockers'], [])
        self.assertEqual(ready_item['permit']['id'], 'B-permit-2')

        # The original commitment id, branch and 10 kWh remain valid.
        run_b = self.do(24, 'field', 'execute', key='exec-B', request='B-heat',
                        measured=10, reference='B-meter-10')
        self.assertEqual(run_b['status'], 'running')
        self.assertEqual(run_b['attempt']['blockers'], [])
        self.do(28, 'dispatch', 'finalize', key='finalize-B', window='B')

        meter = self.query(28, 'meter', district='heat', start=10, end=28)
        windows = {w['id']: w for w in meter['windows']}
        self.assertEqual((windows['A']['start'], windows['A']['end']), (10, 14))
        self.assertEqual((windows['B']['start'], windows['B']['end']), (24, 28))
        self.assertTrue(windows['B']['finalized'])
        delivery_b = windows['B']['deliveries']
        self.assertEqual(len(delivery_b), 1)
        self.assertEqual(delivery_b[0]['request'], 'B-heat')
        self.assertEqual(delivery_b[0]['measured_kwh'], 10)
        self.assertEqual(delivery_b[0]['reference'], 'B-meter-10')
        delivery_a = windows['A']['deliveries'][0]
        self.assertEqual((delivery_a['request'], delivery_a['measured_kwh'],
                           delivery_a['reference']),
                         ('A-heat', 10, 'A-flow-register'))

        # Retry the already-effective reschedule with the same command key.
        with sqlite3.connect(self.db) as connection:
            count_before = connection.execute('SELECT COUNT(*) FROM journal').fetchone()[0]
            resched_rows_before = connection.execute(
                "SELECT COUNT(*) FROM journal WHERE command_id='resched-main'").fetchone()[0]
        retried = self.do(5, 'dispatch', 'reschedule', key='resched-main', **payload)
        self.assertEqual(retried, first)
        with sqlite3.connect(self.db) as connection:
            count_after = connection.execute('SELECT COUNT(*) FROM journal').fetchone()[0]
            rows = connection.execute(
                "SELECT at, action, input FROM journal WHERE command_id='resched-main'").fetchall()
        self.assertEqual(count_before, count_after)
        self.assertEqual(resched_rows_before, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1]), (5, 'reschedule'))

        # Reopen from SQLite in a fresh workbench and verify times and the
        # effective permit set were not changed by the retry.
        reopened = Workbench(self.db)
        field_b = reopened.query(28, 'field', window='B')
        self.assertEqual((field_b['window']['start'], field_b['window']['end'],
                          field_b['window']['plan_rev']), (24, 28, 1))
        permits = {p['id']: p['plan_rev'] for p in field_b['permits']}
        self.assertEqual(permits, {'B-permit': 0, 'B-permit-2': 1})
        self.assertEqual(reopened.query(28, 'field', window='B')
                         ['branch_blockers']['B-loop'], [])
        field_a = reopened.query(28, 'field', window='A')
        self.assertEqual((field_a['window']['start'], field_a['window']['plan_rev']),
                         (10, 0))
        self.assertEqual({p['id']: p['plan_rev'] for p in field_a['permits']},
                         {'A-permit': 0})

    def test_max_move_principle_moves_both_windows_and_reissues_both_permits(self):
        self.seed_cli()
        result = self.do(5, 'dispatch', 'reschedule', key='resched-max',
                         principle='min_max_move', windows=CANDIDATES)
        self.assertEqual([(w['id'], w['new_start']) for w in result['windows']],
                         [('A', 7), ('B', 17)])

        # A's new slot is 7; its original permit is stale, so re-issue first.
        self.do(5, 'field', 'permit', key='permit-A-2-cmd', id='A-permit-2',
                window='A', branch='A-loop')
        old_a_trial = self.do(7, 'field', 'trial', key='trial-old-A',
                              id='A-trial-old', permit='A-permit', deadline=12,
                              status=2)
        self.assertEqual(old_a_trial['error'], 'permit_not_current')
        run_a = self.do(7, 'field', 'execute', key='exec-A-max', request='A-heat',
                        measured=10, reference='A-max-reading')
        self.assertEqual(run_a['status'], 'running')
        self.do(11, 'dispatch', 'finalize', key='finalize-A-max', window='A')

        # B at 17 still carries only its stale original permit.
        shift_b = self.query(17, 'shift', window='B')
        item_b = commitment_item(shift_b, 'B-heat')
        self.assertEqual(item_b['disposition'], 'waiting')
        self.assertIn('permit_required', [b['code'] for b in item_b['blockers']])
        blocked = self.do(17, 'field', 'execute', key='exec-B-max-blocked',
                          request='B-heat', measured=10, reference='B-max-early')
        self.assertIn('permit_required',
                      [b['code'] for b in blocked['attempt']['blockers']])

        self.do(17, 'field', 'permit', key='permit-B-2-cmd', id='B-permit-2',
                window='B', branch='B-loop')
        old_b_trial = self.do(17, 'field', 'trial', key='trial-old-B',
                               id='B-trial-old', permit='B-permit', deadline=22,
                               status=2)
        self.assertEqual(old_b_trial['error'], 'permit_not_current')
        ready = self.query(17, 'shift', window='B')
        ready_item = commitment_item(ready, 'B-heat')
        self.assertEqual(ready_item['next_action'], 'execute')
        run_b = self.do(17, 'field', 'execute', key='exec-B-max', request='B-heat',
                        measured=10, reference='B-max-reading')
        self.assertEqual(run_b['status'], 'running')
        self.do(21, 'dispatch', 'finalize', key='finalize-B-max', window='B')

        meter = self.query(21, 'meter', district='heat', start=7, end=21)
        windows = {w['id']: w for w in meter['windows']}
        self.assertEqual((windows['A']['start'], windows['A']['end']), (7, 11))
        self.assertEqual((windows['B']['start'], windows['B']['end']), (17, 21))
        self.assertEqual(windows['A']['deliveries'][0]['measured_kwh'], 10)
        self.assertEqual(windows['B']['deliveries'][0]['measured_kwh'], 10)
        self.assertEqual(windows['B']['deliveries'][0]['reference'], 'B-max-reading')

    def test_failed_single_candidate_submission_leaves_cli_permits_usable(self):
        self.seed_cli()
        rejected = self.do(5, 'dispatch', 'reschedule', key='resched-none',
                           principle='min_changes',
                           windows=[{'id': 'A', 'starts': [10]},
                                    {'id': 'B', 'starts': [17]}], status=2)
        self.assertEqual(rejected['error'], 'no_feasible_schedule')
        # Both original permits still drive the gates at the original slots.
        self.assertEqual(self.query(10, 'field', window='A')
                         ['branch_blockers']['A-loop'], [])
        self.assertEqual(self.query(20, 'field', window='B')
                         ['branch_blockers']['B-loop'], [])
        shift_b = self.query(20, 'shift', window='B')
        self.assertEqual(commitment_item(shift_b, 'B-heat')['permit']['id'],
                         'B-permit')


if __name__ == '__main__':
    unittest.main()
