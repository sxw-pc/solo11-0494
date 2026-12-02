#!/usr/bin/env python3
"""Offline end-to-end regression for linked recovery arrangements.

Runs entirely against a temporary SQLite database through the documented
CLI entry point (``python3 -m heatdesk``). It reproduces the task's
10..20 minute A/B/C reservation boundary and the final acceptance flow:

* joint per-scenario reservation accepts the mandatory core (A+B) and the
  optional C with a complete route basis under both inspection outcomes;
* two independent databases register the two sealings and the shift group
  routes match the routes the field team actually delivers;
* under outcome one, the core group is rejected atomically when B reports
  9 kWh (< 10 minimum), then accepted as one pair at 10 kWh each;
* the legacy single execute is refused for linked group routes;
* a post-delivery hold on A's branch does not affect the sealed accounts;
* reopening the database and retrying the successful command key adds no
  metering records.

Exit code 0 means every check passed.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DISTRICTS = {'A': 10, 'B': 10, 'C': 10}
SOURCES = {
    'S': (10, 0, ['A']),
    'X': (10, 0, ['B', 'C']),
    'Y': (10, 0, ['B', 'C']),
}
BRANCHES = ['a-s', 'b-x', 'b-y', 'c-x', 'c-y']
BRANCH_DISTRICT = {'a-s': 'A', 'b-x': 'B', 'b-y': 'B', 'c-x': 'C', 'c-y': 'C'}
ROUTES = [
    ('a-req', 'a-s', 'S'),
    ('b-x-req', 'b-x', 'X'),
    ('b-y-req', 'b-y', 'Y'),
    ('c-x-req', 'c-x', 'X'),
    ('c-y-req', 'c-y', 'Y'),
]
CORE_REQUESTS = ['a-req', 'b-x-req', 'b-y-req']
EXTRA_REQUESTS = ['c-x-req', 'c-y-req']
SCENARIO_1 = ['b-y', 'c-x']
SCENARIO_2 = ['b-x', 'c-y']
EXPECTED = {
    's1': {'A': 'a-req', 'B': 'b-x-req', 'C': 'c-y-req'},
    's2': {'A': 'a-req', 'B': 'b-y-req', 'C': 'c-x-req'},
}

CHECKS = []


def check(label, condition, detail=''):
    if condition:
        CHECKS.append(label)
        print(f'  ok  {label}')
    else:
        print(f'FAIL  {label}  {detail}')
        raise SystemExit(1)


class Cli:
    def __init__(self, db):
        self.db = Path(db)
        self.seq = 0

    def run(self, mode, action, at, data, *, role=None, key=None, expect=0):
        self.seq += 1
        args = [sys.executable, '-m', 'heatdesk', '--db', str(self.db), mode, action,
                '--at', str(at), '--data', json.dumps(data, sort_keys=True)]
        if mode == 'do':
            args += ['--role', role, '--key', key or f'cli-{self.seq}']
        proc = subprocess.run(args, cwd=str(ROOT), capture_output=True, text=True)
        if proc.returncode != expect:
            print(f'command failed: {mode} {action} at {at} data={data}')
            print('stdout:', proc.stdout)
            print('stderr:', proc.stderr)
            raise SystemExit(2)
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            print('non-JSON output:', proc.stdout, proc.stderr)
            raise SystemExit(2)

    def do(self, at, role, action, data, *, key=None, expect=0):
        return self.run('do', action, at, data, role=role, key=key, expect=expect)

    def query(self, at, action, data=None):
        return self.run('query', action, at, data or {})

    def seed(self):
        for district, critical in DISTRICTS.items():
            self.do(0, 'dispatch', 'district',
                    {'id': district, 'effective': 0, 'critical': critical, 'stored': 0},
                    key=f'dist-{district}')
        for source, (capacity, min_off, districts) in SOURCES.items():
            self.do(0, 'dispatch', 'source',
                    {'id': source, 'effective': 0, 'capacity': capacity,
                     'min_off': min_off, 'districts': districts},
                    key=f'src-{source}')
        for branch in BRANCHES:
            self.do(0, 'dispatch', 'branch',
                    {'id': branch, 'district': BRANCH_DISTRICT[branch]}, key=f'br-{branch}')
        self.do(0, 'dispatch', 'window',
                {'id': 'rec', 'start': 10, 'end': 20,
                 'demand': {'A': 10, 'B': 10, 'C': 10}, 'damaged': []}, key='win-rec')
        for request_id, branch, source in ROUTES:
            self.do(0, 'dispatch', 'request',
                    {'id': request_id, 'window': 'rec', 'branch': branch,
                     'source': source, 'heat': 10, 'order': 0}, key=f'req-{request_id}')
        for branch in BRANCHES:
            self.do(2, 'field', 'permit',
                    {'id': f'p-{branch}', 'window': 'rec', 'branch': branch},
                    key=f'perm-{branch}')
        self.do(5, 'dispatch', 'link_plan', {'id': 'plan1', 'window': 'rec'}, key='link-plan')
        self.do(5, 'dispatch', 'link_group',
                {'id': 'core', 'plan': 'plan1', 'required': True,
                 'minimums': {'A': 10, 'B': 10}, 'requests': CORE_REQUESTS}, key='link-core')
        self.do(5, 'dispatch', 'link_group',
                {'id': 'extra', 'plan': 'plan1', 'required': False,
                 'minimums': {'C': 10}, 'requests': EXTRA_REQUESTS}, key='link-extra')
        self.do(5, 'dispatch', 'link_scenario',
                {'id': 's1', 'plan': 'plan1', 'sealed': SCENARIO_1}, key='link-s1')
        self.do(5, 'dispatch', 'link_scenario',
                {'id': 's2', 'plan': 'plan1', 'sealed': SCENARIO_2}, key='link-s2')
        return self.do(6, 'dispatch', 'link_confirm', {'plan': 'plan1'}, key='link-confirm')

    def seal(self, branches, prefix):
        for index, branch in enumerate(branches):
            self.do(10, 'field', 'hold',
                    {'id': f'{prefix}-{branch}', 'branch': branch, 'reason': 'inspection'},
                    key=f'{prefix}-key-{index}-{branch}')

    def link_groups(self, at=10):
        shift = self.query(at, 'shift', {'window': 'rec'})
        return {item['id']: item for item in shift['items'] if item['kind'] == 'link_group'}

    def deliveries(self, district, at=20):
        window = self.query(at, 'meter',
                            {'district': district, 'start': 10, 'end': 20})['windows'][0]
        return window['deliveries'], window


def check_confirmation(conf):
    print('stage: linked arrangement confirmation (joint per-scenario reservation)')
    check('all three groups accepted', conf['accepted_groups'] == ['core', 'extra'], conf)
    for scenario in conf['scenarios']:
        flat = {d: rid for assignment in scenario['assignment'].values()
                for d, rid in assignment.items()}
        check(f'{scenario["id"]} joint assignment', flat == EXPECTED[scenario['id']], flat)


def check_independent_state(root, name, sealed, scenario_id, deliver_all):
    print(f'stage: independent state {name} -> seals {sealed}')
    db = Path(root) / f'{name}.sqlite3'
    cli = Cli(db)
    conf = cli.seed()
    check_confirmation(conf)
    cli.seal(sealed, prefix=name)
    groups = cli.link_groups(10)
    for gid, districts in (('core', ('A', 'B')), ('extra', ('C',))):
        item = groups[gid]
        check(f'{name}/{gid} crew', item['disposition'] == 'crew'
              and item['next_action'] == 'group_execute', item)
        routes = {r['district']: r['request'] for r in item['routes']}
        check(f'{name}/{gid} routes match {scenario_id}',
              routes == {d: EXPECTED[scenario_id][d] for d in districts}, routes)
    if deliver_all:
        readings = {
            'core': {'A': {'measured': 10, 'reference': f'{name}-A'},
                     'B': {'measured': 10, 'reference': f'{name}-B'}},
            'extra': {'C': {'measured': 10, 'reference': f'{name}-C'}},
        }
        for gid in ('core', 'extra'):
            result = cli.do(10, 'field', 'group_execute',
                            {'group': gid, 'readings': readings[gid]},
                            key=f'{name}-exec-{gid}')
            check(f'{name}/{gid} group running', result['status'] == 'running', result)
        for district in ('A', 'B', 'C'):
            deliveries, _ = cli.deliveries(district, at=10)
            check(f'{name}/{district} delivered on shift route',
                  len(deliveries) == 1
                  and deliveries[0]['request'] == EXPECTED[scenario_id][district]
                  and deliveries[0]['reference'] == f'{name}-{district}', deliveries)


def main():
    workdir = tempfile.mkdtemp(prefix='heat-link-regression-')
    print(f'workdir: {workdir}')

    # ---- Two independent inspection states --------------------------------
    check_independent_state(workdir, 'state-scenario-1', SCENARIO_1, 's1', deliver_all=True)
    check_independent_state(workdir, 'state-scenario-2', SCENARIO_2, 's2', deliver_all=True)

    # ---- Canonical acceptance flow on its own database --------------------
    print('stage: acceptance walkthrough under inspection result one')
    cli = Cli(Path(workdir) / 'acceptance.sqlite3')
    conf = cli.seed()
    check_confirmation(conf)
    view = cli.query(6, 'link', {'plan': 'plan1'})['plans'][0]
    extra = next(g for g in view['groups'] if g['id'] == 'extra')
    check('C committed with basis in both scenarios',
          extra['accepted']
          and extra['scenario_assignments']['s1'] == {'C': 'c-y-req'}
          and extra['scenario_assignments']['s2'] == {'C': 'c-x-req'}, extra)

    cli.seal(SCENARIO_1, prefix='acc')
    groups = cli.link_groups(10)
    check('acceptance/core routes',
          {r['district']: r['request'] for r in groups['core']['routes']}
          == {'A': 'a-req', 'B': 'b-x-req'}, groups['core'])

    bad = cli.do(10, 'field', 'group_execute',
                 {'group': 'core',
                  'readings': {'A': {'measured': 10, 'reference': 'voucher-A-bad'},
                               'B': {'measured': 9, 'reference': 'voucher-B-bad'}}},
                 key='g-core-bad')
    check('bad group submission blocked', bad['status'] == 'blocked', bad)
    b_blocks = [b['code'] for b in next(r for r in bad['readings'] if r['district'] == 'B')['blockers']]
    check('B below minimum reported', 'below_group_minimum' in b_blocks, b_blocks)
    for district in ('A', 'B'):
        deliveries, _ = cli.deliveries(district, at=10)
        check(f'no new delivery for {district} after rejected group', deliveries == [], deliveries)

    good_data = {'group': 'core',
                 'readings': {'A': {'measured': 10, 'reference': 'voucher-A-10'},
                              'B': {'measured': 10, 'reference': 'voucher-B-10'}}}
    good = cli.do(10, 'field', 'group_execute', good_data, key='g-core-ok')
    check('good pair submitted together',
          good['status'] == 'running'
          and [(d['district'], d['request'], d['measured_kwh'], d['reference'])
               for d in good['deliveries']]
          == [('A', 'a-req', 10, 'voucher-A-10'),
              ('B', 'b-x-req', 10, 'voucher-B-10')], good)

    bypass = cli.do(10, 'field', 'execute',
                    {'request': 'b-x-req', 'measured': 10, 'reference': 'old-route'},
                    key='old-exec-bypass', expect=2)
    check('legacy execute refused for linked route',
          bypass.get('error') == 'linked_group_dispatch_required', bypass)

    cli.do(15, 'field', 'hold',
           {'id': 'seal-a-used', 'branch': 'a-s', 'reason': 'post-delivery isolation'},
           key='hold-a-used')
    cli.do(20, 'dispatch', 'finalize', {'window': 'rec'}, key='finalize-rec')

    for district, request_id, reference in [('A', 'a-req', 'voucher-A-10'),
                                            ('B', 'b-x-req', 'voucher-B-10')]:
        deliveries, window = cli.deliveries(district, at=20)
        check(f'meter {district} keeps 10 kWh and original voucher',
              window['finalized'] and window['service']['effective_kwh'] == 10
              and deliveries == [{'request': request_id, 'source':
                                 ('S' if district == 'A' else 'X'), 'branch':
                                 ('a-s' if district == 'A' else 'b-x'),
                                 'at': 10, 'measured_kwh': 10, 'reference': reference,
                                 'blockers': [], 'group': 'core'}],
              deliveries)

    # Reopen the database (new subprocess, same file) and retry the key.
    retry = Cli(cli.db).do(10, 'field', 'group_execute', good_data, key='g-core-ok')
    check('retry with same key returns original result', retry == good, retry)
    for district in ('A', 'B'):
        deliveries, _ = cli.deliveries(district, at=20)
        check(f'no extra metering record for {district} after reopen retry',
              len(deliveries) == 1 and deliveries[0]['reference'] == f'voucher-{district}-10',
              deliveries)

    print(f'\n{len(CHECKS)} checks passed.')
    print('LINKED RECOVERY REGRESSION OK')


if __name__ == '__main__':
    main()
