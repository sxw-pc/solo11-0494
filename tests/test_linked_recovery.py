"""Local offline regression for linked recovery arrangements.

Covers the 10..20 minute A/B/C reservation boundary from the task:
* per-scenario joint reservation accepts the optional group C with a full
  basis in every declared sealing scenario;
* two independent initial states register the two inspection outcomes and
  the group dispatch routes match the routes that can actually be delivered;
* group commissioning is atomic (one district below the agreed minimum
  rejects the whole group), old single ``execute`` cannot bypass it, and a
  successful command is idempotent across database reopen;
* ordinary ``commit`` cannot steal capacity reserved by a confirmed plan;
* joint capacity traps never confirm all groups.

Run with:  python3 -B -m unittest tests.test_linked_recovery -v
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from heatdesk.__main__ import main
from heatdesk.workbench import RuleError, Workbench

ROOT = Path(__file__).resolve().parents[1]

DISTRICTS = {
    'A': dict(critical=10, stored=0),
    'B': dict(critical=10, stored=0),
    'C': dict(critical=10, stored=0),
}
SOURCES = {
    'S': dict(capacity=10, min_off=0, districts=['A']),
    'X': dict(capacity=10, min_off=0, districts=['B', 'C']),
    'Y': dict(capacity=10, min_off=0, districts=['B', 'C']),
}
BRANCHES = {
    'a-s': 'A', 'b-x': 'B', 'b-y': 'B', 'c-x': 'C', 'c-y': 'C',
}
# request id -> (branch, source, heat)
ROUTES = {
    'a-req': ('a-s', 'S', 10),
    'b-x-req': ('b-x', 'X', 10),
    'b-y-req': ('b-y', 'Y', 10),
    'c-x-req': ('c-x', 'X', 10),
    'c-y-req': ('c-y', 'Y', 10),
}
CORE_REQUESTS = ['a-req', 'b-x-req', 'b-y-req']
EXTRA_REQUESTS = ['c-x-req', 'c-y-req']
SCENARIO_1_SEALED = ['b-y', 'c-x']
SCENARIO_2_SEALED = ['b-x', 'c-y']
# Chosen joint assignment per inspection outcome: district -> request id.
EXPECTED_BY_SCENARIO = {
    's1': {'A': 'a-req', 'B': 'b-x-req', 'C': 'c-y-req'},
    's2': {'A': 'a-req', 'B': 'b-y-req', 'C': 'c-x-req'},
}


def seed_fixture(desk, *, plan_id='plan1', with_confirm=True):
    """Seed the canonical A/B/C input through the journaled command entry."""
    def emit(when, role, action, key, **data):
        return desk.command(key, when, action, role=role, **data)

    for district, cfg in DISTRICTS.items():
        emit(0, 'dispatch', 'district', f'dist-{district}', id=district, effective=0,
             critical=cfg['critical'], stored=cfg['stored'])
    for source, cfg in SOURCES.items():
        emit(0, 'dispatch', 'source', f'src-{source}', id=source, effective=0,
             capacity=cfg['capacity'], min_off=cfg['min_off'], districts=cfg['districts'])
    for branch, district in BRANCHES.items():
        emit(0, 'dispatch', 'branch', f'br-{branch}', id=branch, district=district)
    emit(0, 'dispatch', 'window', 'win-rec', id='rec', start=10, end=20,
         demand={'A': 10, 'B': 10, 'C': 10}, damaged=[])
    for request_id, (branch, source, heat) in ROUTES.items():
        emit(0, 'dispatch', 'request', f'req-{request_id}', id=request_id, window='rec',
             branch=branch, source=source, heat=heat, order=0)
    for branch in BRANCHES:
        emit(2, 'field', 'permit', f'perm-{branch}', id=f'p-{branch}', window='rec', branch=branch)
    emit(5, 'dispatch', 'link_plan', 'link-plan', id=plan_id, window='rec')
    emit(5, 'dispatch', 'link_group', 'link-core', id='core', plan=plan_id, required=True,
         minimums={'A': 10, 'B': 10}, requests=CORE_REQUESTS)
    emit(5, 'dispatch', 'link_group', 'link-extra', id='extra', plan=plan_id, required=False,
         minimums={'C': 10}, requests=EXTRA_REQUESTS)
    emit(5, 'dispatch', 'link_scenario', 'link-s1', id='s1', plan=plan_id,
         sealed=SCENARIO_1_SEALED)
    emit(5, 'dispatch', 'link_scenario', 'link-s2', id='s2', plan=plan_id,
         sealed=SCENARIO_2_SEALED)
    confirmation = None
    if with_confirm:
        confirmation = emit(6, 'dispatch', 'link_confirm', 'link-confirm', plan=plan_id)
    return emit, confirmation


def register_seals(emit, seals, *, at=10, prefix='seal'):
    for index, branch in enumerate(seals):
        emit(at, 'field', 'hold', f'{prefix}-{index}-{branch}', id=f'{prefix}-{branch}',
             branch=branch, reason='inspection-result')


def group_items(shift):
    return {item['id']: item for item in shift['items'] if item['kind'] == 'link_group'}


class LinkedRecoveryCLI(unittest.TestCase):
    """Drive the real ``python -m heatdesk`` CLI entry in-process."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'duty.sqlite3'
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
                           '--key', key or f'cli-{self.sequence}',
                           '--data', json.dumps(data), status=status)

    def query(self, at, action, **data):
        return self.invoke('query', action, '--at', str(at), '--data', json.dumps(data))

    def seed_cli(self):
        for district, cfg in DISTRICTS.items():
            self.do(0, 'dispatch', 'district', key=f'dist-{district}', id=district,
                    effective=0, critical=cfg['critical'], stored=cfg['stored'])
        for source, cfg in SOURCES.items():
            self.do(0, 'dispatch', 'source', key=f'src-{source}', id=source, effective=0,
                    capacity=cfg['capacity'], min_off=cfg['min_off'],
                    districts=cfg['districts'])
        for branch, district in BRANCHES.items():
            self.do(0, 'dispatch', 'branch', key=f'br-{branch}', id=branch, district=district)
        self.do(0, 'dispatch', 'window', key='win-rec', id='rec', start=10, end=20,
                demand={'A': 10, 'B': 10, 'C': 10}, damaged=[])
        for request_id, (branch, source, heat) in ROUTES.items():
            self.do(0, 'dispatch', 'request', key=f'req-{request_id}', id=request_id,
                    window='rec', branch=branch, source=source, heat=heat, order=0)
        for branch in BRANCHES:
            self.do(2, 'field', 'permit', key=f'perm-{branch}', id=f'p-{branch}',
                    window='rec', branch=branch)
        self.do(5, 'dispatch', 'link_plan', key='link-plan', id='plan1', window='rec')
        self.do(5, 'dispatch', 'link_group', key='link-core', id='core', plan='plan1',
                required=True, minimums={'A': 10, 'B': 10}, requests=CORE_REQUESTS)
        self.do(5, 'dispatch', 'link_group', key='link-extra', id='extra', plan='plan1',
                required=False, minimums={'C': 10}, requests=EXTRA_REQUESTS)
        self.do(5, 'dispatch', 'link_scenario', key='link-s1', id='s1', plan='plan1',
                sealed=SCENARIO_1_SEALED)
        self.do(5, 'dispatch', 'link_scenario', key='link-s2', id='s2', plan='plan1',
                sealed=SCENARIO_2_SEALED)
        return self.do(6, 'dispatch', 'link_confirm', key='link-confirm', plan='plan1')

    def test_joint_per_scenario_reservation_accepts_optional_c(self):
        confirmation = self.seed_cli()
        self.assertEqual(confirmation['status'], 'confirmed')
        self.assertEqual(confirmation['mode'], 'all_groups')
        self.assertEqual(confirmation['accepted_groups'], ['core', 'extra'])
        self.assertEqual([s['id'] for s in confirmation['scenarios']], ['s1', 's2'])
        for scenario in confirmation['scenarios']:
            self.assertTrue(scenario['feasible'])
            flat = {district: request
                    for group_assignment in scenario['assignment'].values()
                    for district, request in group_assignment.items()}
            self.assertEqual(flat, EXPECTED_BY_SCENARIO[scenario['id']])

        view = self.query(6, 'link', plan='plan1')['plans'][0]
        self.assertEqual(view['status'], 'confirmed')
        self.assertEqual(view['accepted_group_ids'], ['core', 'extra'])
        extra = next(group for group in view['groups'] if group['id'] == 'extra')
        self.assertTrue(extra['accepted'])
        # C has a complete, distinct route basis in BOTH scenarios, so its
        # commitment is not based on partial-scenario slack.
        self.assertEqual(extra['scenario_assignments']['s1'], {'C': 'c-y-req'})
        self.assertEqual(extra['scenario_assignments']['s2'], {'C': 'c-x-req'})
        core = next(group for group in view['groups'] if group['id'] == 'core')
        self.assertEqual(core['scenario_assignments']['s1'],
                         {'A': 'a-req', 'B': 'b-x-req'})
        self.assertEqual(core['scenario_assignments']['s2'],
                         {'A': 'a-req', 'B': 'b-y-req'})

    def test_acceptance_bad_group_atomic_then_good_pair_and_reopen_retry(self):
        self.seed_cli()
        for index, branch in enumerate(SCENARIO_1_SEALED):
            self.do(10, 'field', 'hold', key=f'acc-seal-{index}-{branch}',
                    id=f'acc-seal-{branch}', branch=branch, reason='inspection-result')

        shift = self.query(10, 'shift', window='rec')
        groups = group_items(shift)
        core = groups['core']
        self.assertEqual(core['disposition'], 'crew')
        self.assertEqual(core['next_action'], 'group_execute')
        self.assertEqual({r['district']: r['request'] for r in core['routes']},
                         {'A': 'a-req', 'B': 'b-x-req'})
        self.assertNotIn('commitment', [item['kind'] for item in shift['items']])

        # First submission: B reports 9 < agreed minimum 10 -> whole group blocked.
        bad = self.do(10, 'field', 'group_execute', key='g-core-bad', group='core',
                      readings={'A': {'measured': 10, 'reference': 'voucher-A-bad'},
                                'B': {'measured': 9, 'reference': 'voucher-B-bad'}})
        self.assertEqual(bad['status'], 'blocked')
        by_district = {row['district']: row for row in bad['readings']}
        self.assertEqual(by_district['A']['blockers'], [])
        self.assertIn('below_group_minimum',
                      [block['code'] for block in by_district['B']['blockers']])
        for district in ('A', 'B'):
            window = self.query(10, 'meter', district=district, start=10, end=20)['windows'][0]
            self.assertEqual(window['deliveries'], [])

        # New command key, full readings: both records take effect together.
        good_data = {'group': 'core',
                     'readings': {'A': {'measured': 10, 'reference': 'voucher-A-10'},
                                  'B': {'measured': 10, 'reference': 'voucher-B-10'}}}
        good = self.do(10, 'field', 'group_execute', key='g-core-ok', **good_data)
        self.assertEqual(good['status'], 'running')
        self.assertEqual([(d['district'], d['request'], d['measured_kwh'], d['reference'])
                           for d in good['deliveries']],
                         [('A', 'a-req', 10, 'voucher-A-10'),
                          ('B', 'b-x-req', 10, 'voucher-B-10')])

        # The legacy single execute cannot bypass the group restriction.
        bypass = self.do(10, 'field', 'execute', key='old-exec-bypass',
                         request='b-x-req', measured=10, reference='old-route', status=2)
        self.assertEqual(bypass['error'], 'linked_group_dispatch_required')
        for district in ('A', 'B'):
            window = self.query(10, 'meter', district=district, start=10, end=20)['windows'][0]
            self.assertEqual(len(window['deliveries']), 1)

        # A new sealing on A's actually used branch after delivery does not
        # erase the records; close the window normally at minute 20.
        self.do(15, 'field', 'hold', key='hold-a-used', id='seal-a-used',
                branch='a-s', reason='post-delivery-new-isolation')
        self.do(20, 'dispatch', 'finalize', key='finalize-rec', window='rec')

        for district, request_id, reference in [('A', 'a-req', 'voucher-A-10'),
                                                ('B', 'b-x-req', 'voucher-B-10')]:
            window = self.query(20, 'meter', district=district, start=10, end=20)['windows'][0]
            self.assertTrue(window['finalized'])
            self.assertEqual(window['service']['measured_kwh'], 10)
            self.assertEqual(window['service']['effective_kwh'], 10)
            self.assertEqual([(d['request'], d['measured_kwh'], d['reference'])
                              for d in window['deliveries']],
                             [(request_id, 10, reference)])

        # Reopen the database and retry the successful command with the same
        # key: the journal returns the original result and adds no records.
        retry = self.do(10, 'field', 'group_execute', key='g-core-ok', **good_data)
        self.assertEqual(retry, good)
        with sqlite3.connect(self.db) as db:
            count = db.execute("SELECT COUNT(*) FROM journal WHERE command_id='g-core-ok'").fetchone()[0]
        self.assertEqual(count, 1)
        for district in ('A', 'B'):
            window = self.query(20, 'meter', district=district, start=10, end=20)['windows'][0]
            self.assertEqual(len(window['deliveries']), 1)
            self.assertEqual(window['deliveries'][0]['reference'],
                             f'voucher-{district}-10')


class IndependentSealingStates(unittest.TestCase):
    """Two fresh databases, each registering one inspection outcome."""

    def _state(self, seals, expected, execute_groups):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'state.db')
        emit, _confirm = seed_fixture(desk)
        register_seals(emit, seals)
        shift = desk.query(10, 'shift', window='rec')
        groups = group_items(shift)
        for gid, districts in (('core', ('A', 'B')), ('extra', ('C',))):
            self.assertEqual(groups[gid]['disposition'], 'crew',
                             f'{seals}: {gid} blockers={groups[gid]["blockers"]}')
            self.assertEqual(groups[gid]['next_action'], 'group_execute')
            self.assertEqual({r['district']: r['request'] for r in groups[gid]['routes']},
                             {district: expected[district] for district in districts})
        self.assertFalse([item for item in shift['items'] if item['kind'] == 'commitment'])

        for index, (gid, readings) in enumerate(execute_groups):
            result = desk.command(f'run-{gid}-{index}', 10, 'group_execute',
                                  role='field', group=gid, readings=readings)
            self.assertEqual(result['status'], 'running', result)
        return desk

    def test_scenario_one_routes_and_actual_deliveries(self):
        desk = self._state(
            SCENARIO_1_SEALED, EXPECTED_BY_SCENARIO['s1'],
            [('core', {'A': {'measured': 10, 'reference': 's1-A'},
                       'B': {'measured': 10, 'reference': 's1-B'}}),
             ('extra', {'C': {'measured': 10, 'reference': 's1-C'}})])
        expected = EXPECTED_BY_SCENARIO['s1']
        for district, reference in [('A', 's1-A'), ('B', 's1-B'), ('C', 's1-C')]:
            window = desk.query(10, 'meter', district=district, start=10, end=20)['windows'][0]
            delivery = window['deliveries'][0]
            self.assertEqual(delivery['request'], expected[district])
            self.assertEqual(delivery['reference'], reference)
            self.assertEqual(delivery['measured_kwh'], 10)

    def test_scenario_two_routes_and_actual_deliveries(self):
        desk = self._state(
            SCENARIO_2_SEALED, EXPECTED_BY_SCENARIO['s2'],
            [('core', {'A': {'measured': 10, 'reference': 's2-A'},
                       'B': {'measured': 10, 'reference': 's2-B'}}),
             ('extra', {'C': {'measured': 10, 'reference': 's2-C'}})])
        expected = EXPECTED_BY_SCENARIO['s2']
        for district, reference in [('A', 's2-A'), ('B', 's2-B'), ('C', 's2-C')]:
            window = desk.query(10, 'meter', district=district, start=10, end=20)['windows'][0]
            delivery = window['deliveries'][0]
            self.assertEqual(delivery['request'], expected[district])
            self.assertEqual(delivery['reference'], reference)

    def test_all_b_routes_sealed_blocks_whole_core_group(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'blocked.db')
        emit, _ = seed_fixture(desk)
        register_seals(emit, ['b-x', 'b-y'], prefix='block-seal')
        shift = desk.query(10, 'shift', window='rec')
        groups = group_items(shift)
        core = groups['core']
        self.assertEqual(core['disposition'], 'waiting')
        self.assertIsNone(core['next_action'])
        hold_blocks = [block for block in core['blockers'] if block['code'] == 'active_hold']
        self.assertEqual(len(hold_blocks), 2)
        self.assertEqual({block.get('branch') for block in hold_blocks}, {'b-x', 'b-y'})
        # A's own route is clear, but the group as a whole is not dispatchable.
        self.assertEqual(core['routes'], [])
        self.assertEqual(groups['extra']['disposition'], 'crew')

        result = desk.command('core-attempt-blocked', 10, 'group_execute', role='field',
                              group='core',
                              readings={'A': {'measured': 10, 'reference': 'x-A'},
                                        'B': {'measured': 10, 'reference': 'x-B'}})
        self.assertEqual(result['status'], 'blocked')
        b_row = next(row for row in result['readings'] if row['district'] == 'B')
        self.assertIn('active_hold', [block['code'] for block in b_row['blockers']])
        for district in ('A', 'B'):
            window = desk.query(10, 'meter', district=district, start=10, end=20)['windows'][0]
            self.assertEqual(window['deliveries'], [])


class ReservationProtectionTests(unittest.TestCase):
    def test_ordinary_commit_cannot_steal_link_capacity(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'protect.db')
        emit, _ = seed_fixture(desk, with_confirm=False)
        # Extra candidate routes that are NOT members of any accepted group:
        # a probe consuming X (fully reserved in every scenario) and a spare
        # route on a new source Z.
        emit(5, 'dispatch', 'source', 'src-Z', id='Z', effective=5, capacity=10, min_off=0,
             districts=['C'])
        emit(5, 'dispatch', 'branch', 'br-c-z', id='c-z', district='C')
        emit(5, 'dispatch', 'request', 'req-c-z', id='c-z-req', window='rec', branch='c-z',
             source='Z', heat=1, order=2)
        emit(5, 'dispatch', 'request', 'req-c-x-extra', id='c-x-extra-req', window='rec',
             branch='c-x', source='X', heat=1, order=2)
        emit(6, 'dispatch', 'link_confirm', 'link-confirm', plan='plan1')

        commit_result = desk.command('commit-rec', 7, 'commit', role='dispatch', window='rec')
        blockers = {decision['request']: [b['code'] for b in decision['blockers']]
                    for decision in commit_result['decisions']}
        for request_id in CORE_REQUESTS + EXTRA_REQUESTS:
            self.assertIn('linked_group_reserved', blockers[request_id], blockers)
        # The X probe cannot take capacity the confirmed scenarios need.
        self.assertIn('linked_arrangement_capacity', blockers['c-x-extra-req'], blockers)
        # The unrelated spare source still follows the ordinary flow.
        self.assertEqual(blockers['c-z-req'], [])

        field = desk.query(7, 'field', window='rec')
        statuses = {row['id']: row['status'] for row in field['requests']}
        for request_id in ROUTES:
            self.assertEqual(statuses[request_id], 'candidate')
        self.assertEqual(statuses['c-x-extra-req'], 'candidate')
        self.assertEqual(statuses['c-z-req'], 'committed')

        # The confirmed arrangement still resolves the same routes after the
        # unrelated Z commitment (Z is outside every scenario assignment).
        shift = desk.query(10, 'shift', window='rec')
        groups = group_items(shift)
        self.assertEqual({r['district']: r['request'] for r in groups['core']['routes']},
                         {'A': EXPECTED_BY_SCENARIO['s1']['A'],
                          'B': EXPECTED_BY_SCENARIO['s1']['B']})
        self.assertEqual({r['district']: r['request'] for r in groups['extra']['routes']},
                         {'C': EXPECTED_BY_SCENARIO['s1']['C']})
        self.assertEqual(groups['extra']['disposition'], 'crew')

    def test_joint_capacity_trap_rejects_all_required_groups(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'trap.db')

        def cmd(key, at, role, action, **data):
            return desk.command(key, at, action, role=role, **data)

        cmd('d-B', 0, 'dispatch', 'district', id='B', effective=0, critical=10, stored=0)
        cmd('d-C', 0, 'dispatch', 'district', id='C', effective=0, critical=10, stored=0)
        cmd('s-X', 0, 'dispatch', 'source', id='X', effective=0, capacity=10, min_off=0,
            districts=['B', 'C'])
        cmd('br-b', 0, 'dispatch', 'branch', id='b-x', district='B')
        cmd('br-c', 0, 'dispatch', 'branch', id='c-x', district='C')
        cmd('w-trap', 0, 'dispatch', 'window', id='trap', start=10, end=20,
            demand={'B': 10, 'C': 10}, damaged=[])
        cmd('r-b', 0, 'dispatch', 'request', id='b-req', window='trap', branch='b-x',
            source='X', heat=10, order=0)
        cmd('r-c', 0, 'dispatch', 'request', id='c-req', window='trap', branch='c-x',
            source='X', heat=10, order=0)
        cmd('p-b', 2, 'field', 'permit', id='p-b', window='trap', branch='b-x')
        cmd('p-c', 2, 'field', 'permit', id='p-c', window='trap', branch='c-x')
        cmd('lp', 5, 'dispatch', 'link_plan', id='trap-plan', window='trap')
        cmd('lg-b', 5, 'dispatch', 'link_group', id='gB', plan='trap-plan', required=True,
            minimums={'B': 10}, requests=['b-req'])
        cmd('lg-c', 5, 'dispatch', 'link_group', id='gC', plan='trap-plan', required=True,
            minimums={'C': 10}, requests=['c-req'])
        cmd('ls', 5, 'dispatch', 'link_scenario', id='clear', plan='trap-plan', sealed=[])
        with self.assertRaises(RuleError) as caught:
            cmd('lc', 6, 'dispatch', 'link_confirm', plan='trap-plan')
        self.assertEqual(caught.exception.args[0], 'link_confirmation_impossible')
        report = caught.exception.args[1]
        self.assertFalse(report['scenarios'][0]['feasible'])
        self.assertTrue(any(b['code'] == 'joint_source_capacity'
                            for b in report['scenarios'][0]['blockers']))
        link_view = desk.query(6, 'link', plan='trap-plan')['plans'][0]
        self.assertEqual(link_view['status'], 'draft')
        self.assertEqual(link_view['accepted_group_ids'], [])
        self.assertTrue(all(not g['accepted'] for g in link_view['groups']))

    def test_optional_group_without_every_scenario_basis_is_not_accepted(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'partial.db')

        def cmd(key, at, role, action, **data):
            return desk.command(key, at, action, role=role, **data)

        for district in ('A', 'B', 'C'):
            cmd(f'd-{district}', 0, 'dispatch', 'district', id=district, effective=0,
                critical=10, stored=0)
        cmd('s-S', 0, 'dispatch', 'source', id='S', effective=0, capacity=10, min_off=0,
            districts=['A'])
        cmd('s-X', 0, 'dispatch', 'source', id='X', effective=0, capacity=10, min_off=0,
            districts=['B', 'C'])
        for branch, district in [('a-s', 'A'), ('b-x', 'B'), ('c-x', 'C')]:
            cmd(f'br-{branch}', 0, 'dispatch', 'branch', id=branch, district=district)
        cmd('w', 0, 'dispatch', 'window', id='rec', start=10, end=20,
            demand={'A': 10, 'B': 10, 'C': 10}, damaged=[])
        cmd('r-a', 0, 'dispatch', 'request', id='a-req', window='rec', branch='a-s',
            source='S', heat=10, order=0)
        cmd('r-b', 0, 'dispatch', 'request', id='b-req', window='rec', branch='b-x',
            source='X', heat=10, order=0)
        cmd('r-c', 0, 'dispatch', 'request', id='c-req', window='rec', branch='c-x',
            source='X', heat=10, order=0)
        for branch in ('a-s', 'b-x', 'c-x'):
            cmd(f'p-{branch}', 2, 'field', 'permit', id=f'p-{branch}', window='rec',
                branch=branch)
        cmd('lp', 5, 'dispatch', 'link_plan', id='plan', window='rec')
        cmd('lg-core', 5, 'dispatch', 'link_group', id='core', plan='plan', required=True,
            minimums={'A': 10, 'B': 10}, requests=['a-req', 'b-req'])
        cmd('lg-opt', 5, 'dispatch', 'link_group', id='opt', plan='plan', required=False,
            minimums={'C': 10}, requests=['c-req'])
        cmd('ls1', 5, 'dispatch', 'link_scenario', id='s1', plan='plan', sealed=[])
        confirmation = cmd('lc', 6, 'dispatch', 'link_confirm', plan='plan')
        # Full set fails (B+C on X = 20 > 10); required core (A on S, B on X)
        # is feasible -> only the mandatory core is accepted.
        self.assertEqual(confirmation['mode'], 'required_groups_only')
        self.assertEqual(confirmation['accepted_groups'], ['core'])
        self.assertEqual(confirmation['rejected_groups'][0]['id'], 'opt')
        view = desk.query(6, 'link', plan='plan')['plans'][0]
        opt = next(g for g in view['groups'] if g['id'] == 'opt')
        self.assertFalse(opt['accepted'])
        self.assertIsNone(opt['scenario_assignments'])
        core = next(g for g in view['groups'] if g['id'] == 'core')
        self.assertEqual(core['scenario_assignments']['s1'],
                         {'A': 'a-req', 'B': 'b-req'})


class ShiftOccupancyTests(unittest.TestCase):
    def test_running_group_occupies_source_for_remaining_group(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'occupancy.db')
        emit, _ = seed_fixture(desk)
        # Only B's Y route is sealed: B must take X (10 kWh, full source);
        # C keeps both X and Y open but the joint plan must route C to Y.
        register_seals(emit, ['b-y'], prefix='occ-seal')

        shift = desk.query(10, 'shift', window='rec')
        groups = group_items(shift)
        self.assertEqual({r['district']: r['request'] for r in groups['core']['routes']},
                         {'A': 'a-req', 'B': 'b-x-req'})
        self.assertEqual({r['district']: r['request'] for r in groups['extra']['routes']},
                         {'C': 'c-y-req'})

        core = desk.command('occ-core', 10, 'group_execute', role='field', group='core',
                            readings={'A': {'measured': 10, 'reference': 'occ-A'},
                                      'B': {'measured': 10, 'reference': 'occ-B'}})
        self.assertEqual(core['status'], 'running', core)

        later = desk.query(11, 'shift', window='rec')
        later_groups = group_items(later)
        self.assertEqual(later_groups['core']['disposition'], 'running')
        self.assertEqual([d['reference'] for d in later_groups['core']['deliveries']],
                         ['occ-A', 'occ-B'])
        self.assertEqual(later_groups['extra']['disposition'], 'crew')
        # X is fully occupied by the running core's B route; C is sent to Y.
        self.assertEqual({r['district']: r['request'] for r in later_groups['extra']['routes']},
                         {'C': 'c-y-req'})

        # Pinning C onto the occupied X route is refused at handling time and
        # writes no C delivery.
        forced = desk.command('occ-extra-forced-x', 11, 'group_execute', role='field',
                              group='extra', routes={'C': 'c-x-req'},
                              readings={'C': {'measured': 10, 'reference': 'occ-C-bad'}})
        self.assertEqual(forced['status'], 'blocked')
        self.assertIn('source_capacity', [b['code'] for b in forced['blockers']])
        window_c = desk.query(11, 'meter', district='C', start=10, end=20)['windows'][0]
        self.assertEqual(window_c['deliveries'], [])

        # Auto resolution now picks the free Y route and succeeds.
        ok = desk.command('occ-extra-y', 11, 'group_execute', role='field', group='extra',
                          readings={'C': {'measured': 10, 'reference': 'occ-C'}})
        self.assertEqual(ok['status'], 'running', ok)
        self.assertEqual(ok['deliveries'][0]['request'], 'c-y-req')
        window_c = desk.query(11, 'meter', district='C', start=10, end=20)['windows'][0]
        self.assertEqual([(d['request'], d['reference']) for d in window_c['deliveries']],
                         [('c-y-req', 'occ-C')])


class GroupGateTests(unittest.TestCase):
    def test_trial_limit_blocks_whole_group_atomically(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'trial.db')
        emit, _ = seed_fixture(desk)
        register_seals(emit, SCENARIO_1_SEALED)
        # Partial trial on B's chosen X route caps measured delivery at 8.
        emit(10, 'field', 'trial', 'trial-bx', id='trial-bx', permit='p-b-x', deadline=18)
        emit(11, 'field', 'evidence', 'ev-bx', id='ev-bx', kind='trial', target='trial-bx',
             outcome='partial', limit=8, reference='trial-log')
        emit(12, 'meter', 'review', 'rev-bx', evidence='ev-bx', accepted=True,
             reference='signoff')
        result = desk.command('group-trial-blocked', 12, 'group_execute', role='field',
                              group='core',
                              readings={'A': {'measured': 10, 'reference': 'a'},
                                        'B': {'measured': 10, 'reference': 'b'}})
        self.assertEqual(result['status'], 'blocked')
        b_row = next(row for row in result['readings'] if row['district'] == 'B')
        self.assertIn('above_trial_limit', [b['code'] for b in b_row['blockers']])
        for district in ('A', 'B'):
            window = desk.query(12, 'meter', district=district, start=10, end=20)['windows'][0]
            self.assertEqual(window['deliveries'], [])

    def test_group_routes_must_be_candidates_of_the_group(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk = Workbench(Path(temp.name) / 'badroute.db')
        seed_fixture(desk)
        with self.assertRaises(RuleError) as caught:
            desk.command('bad-route', 10, 'group_execute', role='field', group='core',
                         readings={'A': {'measured': 10, 'reference': 'a'},
                                   'B': {'measured': 10, 'reference': 'b'}},
                         routes={'A': 'c-y-req', 'B': 'b-x-req'})
        self.assertEqual(caught.exception.args[0], 'group_route_not_candidate')


class RegressionScriptTest(unittest.TestCase):
    """The standalone CLI acceptance script stays green in the repo."""

    def test_script_runs_end_to_end_offline(self):
        script = ROOT / 'scripts' / 'linked_recovery_check.py'
        self.assertTrue(script.exists())
        completed = subprocess.run(
            [sys.executable, str(script)], cwd=str(ROOT), capture_output=True, text=True,
            timeout=180, env={**os.environ, 'PYTHONPATH': str(ROOT)})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn('LINKED RECOVERY REGRESSION OK', completed.stdout)


if __name__ == '__main__':
    unittest.main()
