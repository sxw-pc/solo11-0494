"""District heating workbench. Times are integer minutes, heat is integer kWh."""
import json
import sqlite3
from contextlib import closing

from .shift import open_items
from .supplement import delivery_table
from .reschedule import (
    ScheduleError,
    extract_submission,
    solve as solve_reschedule,
)


class RuleError(ValueError):
    pass


# Alternative action names accepted on the ``do`` entry point; every alias is
# served by the same batch reschedule implementation.
RESCHEDULE_ALIASES = {
    'reschedule': 'reschedule',
    'reschedule_windows': 'reschedule',
    'reschedule_batch': 'reschedule',
    'reschedule_slots': 'reschedule',
    'move_windows': 'reschedule',
    'move_window': 'reschedule',
    'move': 'reschedule',
    'replan': 'reschedule',
    'replan_windows': 'reschedule',
}


def require(condition, code, **details):
    if not condition:
        raise RuleError(code, details)


def number(value, minimum=0):
    require(type(value) is int and value >= minimum, 'invalid_integer', value=value)
    return value


def name(value):
    require(isinstance(value, str) and bool(value.strip()), 'invalid_identifier')
    return value


def new(mapping, key):
    name(key)
    require(key not in mapping, 'already_exists', id=key)


def get(mapping, key):
    name(key)
    require(key in mapping, 'unknown_record', id=key)
    return mapping[key]


def version(history, key, time):
    versions = [item for item in history.get(key, ()) if item['effective'] <= time]
    require(bool(versions), 'configuration_unavailable', id=key, at=time)
    return max(versions, key=lambda item: item['effective'])


def overlaps(a, b):
    return a['start'] < b['end'] and b['start'] < a['end']


class State:
    commands = (
        'district', 'source', 'branch', 'window', 'request', 'withdraw', 'commit',
        'execute', 'finalize', 'permit', 'hold', 'trial', 'evidence', 'review',
        'estimate', 'reconcile', 'promise', 'payout', 'dispute',
        'reschedule', 'reschedule_windows', 'reschedule_batch', 'reschedule_slots',
        'move_windows', 'move_window', 'move', 'replan', 'replan_windows',
    )
    queries = ('configuration', 'field', 'meter', 'shift', 'supplement')
    roles = {
        'dispatch': ('district', 'source', 'branch', 'window', 'request', 'withdraw', 'commit',
                     'finalize', 'reschedule', 'reschedule_windows', 'reschedule_batch',
                     'reschedule_slots', 'move_windows', 'move_window', 'move', 'replan',
                     'replan_windows'),
        'field': ('execute', 'permit', 'hold', 'trial', 'evidence', 'estimate', 'payout', 'dispute'),
        'meter': ('review', 'reconcile', 'promise'),
    }

    def __init__(self):
        self.districts = {}
        self.sources = {}
        self.branches = {}
        self.windows = {}
        self.requests = {}
        self.permits = {}
        self.holds = {}
        self.trials = {}
        self.evidences = {}
        self.accounts = {}
        self.receipts = {}
        self.reschedules = []
        self.reschedule_principle = None
        self.at = 0

    def _version(self, history, identifier, effective, **data):
        name(identifier)
        number(effective, self.at)
        rows = history.setdefault(identifier, [])
        require(all(row['effective'] != effective for row in rows), 'effective_time_exists')
        row = dict(id=identifier, effective=effective, **data)
        rows.append(row)
        return row

    def district(self, id, effective, critical, stored):
        number(effective, self.at)
        require(not any(row['start'] >= effective and id in row['demand'] for row in self.windows.values()),
                'district_configuration_in_use')
        return self._version(self.districts, id, effective, critical=number(critical), stored=number(stored))

    def source(self, id, effective, capacity, min_off, districts):
        number(effective, self.at)
        require(not any(row['source'] == id and self.windows[row['window']]['start'] >= effective
                        for row in self.requests.values() if row['status'] in ('committed', 'running')),
                'source_configuration_in_use')
        require(isinstance(districts, list) and bool(districts), 'invalid_districts')
        for district in districts:
            version(self.districts, name(district), effective)
        return self._version(self.sources, id, effective, capacity=number(capacity),
                             min_off=number(min_off), districts=sorted(set(districts)))

    def branch(self, id, district, boundary=None):
        new(self.branches, id)
        get(self.districts, district)
        if boundary is not None:
            name(boundary)
        row = dict(id=id, district=district, boundary=boundary)
        self.branches[id] = row
        return row

    def configuration(self):
        def effective_rows(history):
            return [version(history, key, self.at) for key, rows in sorted(history.items())
                    if any(row['effective'] <= self.at for row in rows)]
        return dict(districts=effective_rows(self.districts), sources=effective_rows(self.sources),
                    branches=list(self.branches.values()))

    def window(self, id, start, end, demand, damaged):
        new(self.windows, id)
        number(start, self.at)
        number(end, start + 1)
        require(isinstance(demand, dict) and bool(demand), 'invalid_demand')
        for district, heat in demand.items():
            number(heat, version(self.districts, district, start)['critical'])
        require(isinstance(damaged, list), 'invalid_damaged_branches')
        for branch in damaged:
            get(self.branches, branch)
        row = dict(id=id, start=start, end=end, demand=demand, damaged=sorted(set(damaged)),
                   finalized=False, plan_rev=0)
        require(not any(overlaps(row, other) for other in self.windows.values()), 'window_overlap')
        self.windows[id] = row
        return row

    def _window_action(self, window, executing=False):
        row = get(self.windows, window)
        require(not row['finalized'] and self.at < row['end'], 'window_closed')
        if executing:
            require(self.at >= row['start'], 'window_not_started')
            previous = [other['id'] for other in self.windows.values()
                        if other['end'] <= row['start'] and not other['finalized']]
            require(not previous, 'earlier_windows_unfinalized', windows=previous)
        return row

    def _stored(self, window, district):
        config = version(self.districts, district, window['start'])
        previous = sorted(self.windows.values(), key=lambda row: row['start'])
        remaining = config['stored']
        for row in previous:
            if (config['effective'] <= row['start'] < window['start'] and district in row['demand']):
                result = row.get('service', {}).get(district)
                if result is None:
                    remaining = 0
                else:
                    remaining -= min(remaining, result['storage_used'])
        return remaining

    def request(self, id, window, branch, source, heat, order, replaces=None):
        new(self.requests, id)
        row = self._window_action(window)
        district = get(self.branches, branch)['district']
        require(district in row['demand'], 'district_outside_window')
        require(district in version(self.sources, source, row['start'])['districts'], 'source_not_connected')
        if replaces is not None:
            old = get(self.requests, replaces)
            require(old['window'] == window and old['district'] == district and old['status'] == 'committed',
                    'invalid_replacement')
        item = dict(id=id, window=window, branch=branch, district=district, source=source,
                    heat=number(heat, 1), order=number(order), replaces=replaces, status='candidate', attempts=[])
        self.requests[id] = item
        return item

    def withdraw(self, request):
        row = get(self.requests, request)
        self._window_action(row['window'])
        require(row['status'] == 'candidate', 'request_not_withdrawable')
        row['status'] = 'withdrawn'
        return row

    def _candidates(self, window):
        def ranking(row):
            config = version(self.districts, row['district'], window['start'])
            critical_need = max(0, config['critical'] - self._stored(window, row['district']))
            return (row['order'], -min(row['heat'], critical_need), row['id'])
        return sorted((row for row in self.requests.values()
                       if row['window'] == window['id'] and row['status'] == 'candidate'), key=ranking)

    def _allocation(self, window):
        occupied = {row['id']: row for row in self.requests.values()
                    if row['status'] in ('committed', 'running', 'completed')}
        decisions = []
        for row in self._candidates(window):
            source = version(self.sources, row['source'], window['start'])
            blocks = []
            old = row['replaces']
            if old is not None and (old not in occupied or occupied[old]['status'] != 'committed'):
                blocks.append(dict(code='replacement_unavailable', request=old))
            active = [item for key, item in occupied.items() if key != old]
            same_window = [item for item in active if item['window'] == window['id']]
            if any(item['district'] == row['district'] for item in same_window):
                blocks.append(dict(code='district_already_committed'))
            used = sum(item['heat'] for item in same_window if item['source'] == row['source'])
            available = source['capacity'] - used
            if row['district'] not in source['districts']:
                blocks.append(dict(code='source_not_connected'))
            if row['heat'] > available:
                blocks.append(dict(code='source_capacity', available_kwh=max(0, available)))
            other_windows = sorted({item['window'] for item in active if item['source'] == row['source']
                                    and item['window'] != window['id']})
            for key in other_windows:
                other = self.windows[key]
                earlier, later = sorted((window, other), key=lambda item: item['start'])
                min_off = version(self.sources, row['source'], later['start'])['min_off']
                if later['start'] - earlier['end'] < min_off:
                    blocks.append(dict(code='source_min_off', window=key, minutes=min_off))
            decisions.append(dict(request=row['id'], district=row['district'], blockers=blocks))
            if not blocks:
                occupied.pop(old, None)
                occupied[row['id']] = row
        return decisions, occupied

    def commit(self, window):
        row = self._window_action(window)
        decisions, _ = self._allocation(row)
        for decision in decisions:
            if decision['blockers']:
                continue
            request = self.requests[decision['request']]
            if request['replaces'] is not None:
                self.requests[request['replaces']]['status'] = 'superseded'
            request.update(status='committed', committed_at=self.at)
        return dict(window=window, decisions=decisions)

    def reschedule(self, **data):
        """Submit several unstarted windows with candidate starts; choose the
        globally feasible assignment under the selected principle and apply it
        atomically.  A failed solve mutates nothing (the journal only records
        successful commands)."""
        try:
            principle, raw_batch = extract_submission(data, self.reschedule_principle)
            batch, best, feasible_count, combination_count = solve_reschedule(
                self, raw_batch, principle)
        except ScheduleError as error:
            raise RuleError(error.code, error.details) from error

        choice = best['choice']
        batch_ids = [wid for wid, _ in batch]
        windows_out = []
        moved_count = 0
        total_move = 0
        max_move = 0
        for wid in batch_ids:
            row = self.windows[wid]
            old_start = row['start']
            new_start = choice[wid]
            duration = row['end'] - old_start
            move = abs(new_start - old_start)
            moved = new_start != old_start
            # Every actual move opens a new schedule generation: permits
            # stamped with an older generation stop being valid and never
            # regain validity, even if the window later returns to its slot.
            if moved:
                row['plan_rev'] = row.get('plan_rev', 0) + 1
                moved_count += 1
            row['start'] = new_start
            row['end'] = new_start + duration
            total_move += move
            max_move = max(max_move, move)
            current_permit = next((permit for permit in self.permits.values()
                                   if permit['window'] == wid
                                   and permit.get('plan_rev', 0) == row['plan_rev']), None)
            old_permit_ids = [permit['id'] for permit in self.permits.values()
                              if permit['window'] == wid and permit is not current_permit]
            windows_out.append(dict(
                id=wid, old_start=old_start, new_start=new_start,
                start=new_start, end=row['end'], duration=duration,
                move_minutes=move, moved=moved, plan_rev=row['plan_rev'],
                permit_id=current_permit['id'] if current_permit else None,
                permit_valid=current_permit is not None,
                requires_new_permit=moved,
                previous_permit_ids=sorted(old_permit_ids),
            ))
        self.reschedule_principle = principle
        record = dict(at=self.at, principle=principle, order=batch_ids,
                      schedule=[dict(window=wid, start=choice[wid], end=self.windows[wid]['end'])
                                for wid in batch_ids],
                      changed_windows=moved_count, total_move_minutes=total_move,
                      max_move_minutes=max_move)
        self.reschedules.append(record)
        return dict(action='reschedule', principle=principle, at=self.at,
                    order=batch_ids, schedule=record['schedule'], windows=windows_out,
                    changed_windows=moved_count, total_move_minutes=total_move,
                    max_move_minutes=max_move, feasible_schedules=feasible_count,
                    considered_combinations=combination_count)

    def _shared(self, left, right):
        a = self.branches[left]
        b = self.branches[right]
        return left == right or (a['boundary'] is not None and a['boundary'] == b['boundary'])

    def _current_permits(self, window, branch):
        """Permits bound to this window/branch AND to its current schedule
        generation.  A permit issued before a reschedule carries the older
        ``plan_rev`` and stays on record but no longer authorises work."""
        return [row for row in self.permits.values()
                if row['window'] == window['id'] and row['branch'] == branch
                and row.get('plan_rev', 0) == window.get('plan_rev', 0)]

    def _permit_blocks(self, window, branch):
        blocks = [dict(code='active_hold', hold=row['id'], branch=row['branch'])
                  for row in self.holds.values() if not row['released'] and self._shared(branch, row['branch'])]
        if not self._current_permits(window, branch):
            blocks.append(dict(code='permit_required', branch=branch, window=window['id']))
        for row in self.trials.values():
            prior = self.windows[row['window']]
            if (prior['end'] <= window['start'] and row['result'] is None
                    and self._shared(branch, row['branch'])):
                code = 'trial_result_overdue' if self.at >= row['deadline'] else 'trial_result_pending'
                blocks.append(dict(code=code, trial=row['id'], branch=row['branch'], deadline=row['deadline']))
        return blocks

    def permit(self, id, window, branch):
        new(self.permits, id)
        row = self._window_action(window)
        require(get(self.branches, branch)['district'] in row['demand'], 'district_outside_window')
        require(not any(item['window'] == window and item['branch'] == branch
                        and item.get('plan_rev', 0) == row.get('plan_rev', 0)
                        for item in self.permits.values()),
                'permit_exists')
        item = dict(id=id, window=window, branch=branch, issued_at=self.at,
                    plan_rev=row.get('plan_rev', 0))
        self.permits[id] = item
        return item

    def hold(self, id, branch, reason):
        new(self.holds, id)
        get(self.branches, branch)
        row = dict(id=id, branch=branch, reason=name(reason), released=False)
        self.holds[id] = row
        return row

    def trial(self, id, permit, deadline):
        new(self.trials, id)
        permit_row = get(self.permits, permit)
        permit_window = get(self.windows, permit_row['window'])
        require(permit_row.get('plan_rev', 0) == permit_window.get('plan_rev', 0),
                'permit_not_current', permit=permit, window=permit_window['id'],
                permit_revision=permit_row.get('plan_rev', 0),
                schedule_revision=permit_window.get('plan_rev', 0))
        window = self._window_action(permit_row['window'], executing=True)
        branch = permit_row['branch']
        blocks = self._permit_blocks(window, branch)
        require(not blocks, 'trial_blocked', blockers=blocks)
        require(not any(row['permit'] == permit for row in self.trials.values()), 'trial_exists')
        row = dict(id=id, permit=permit, window=window['id'], branch=branch, started_at=self.at,
                   deadline=number(deadline, self.at + 1), result=None)
        self.trials[id] = row
        return row

    def evidence(self, id, kind, target, reference, outcome, limit=None):
        new(self.evidences, id)
        if kind == 'trial':
            row = get(self.trials, target)
            require(row['result'] is None, 'trial_already_resolved')
            require(outcome in ('pass', 'partial', 'fail'), 'invalid_trial_outcome')
            if outcome == 'partial':
                number(limit, 1)
            else:
                require(limit is None, 'unexpected_trial_limit')
        else:
            require(kind == 'hold' and outcome == 'clear' and limit is None, 'invalid_evidence')
            require(not get(self.holds, target)['released'], 'hold_already_released')
        row = dict(id=id, kind=kind, target=target, reference=name(reference), outcome=outcome,
                   limit_kwh=limit, submitted_at=self.at, review=None)
        self.evidences[id] = row
        return row

    def review(self, evidence, accepted, reference):
        row = get(self.evidences, evidence)
        require(row['review'] is None and type(accepted) is bool, 'invalid_review')
        review = dict(accepted=accepted, reference=name(reference), at=self.at)
        if accepted and row['kind'] == 'trial':
            trial = self.trials[row['target']]
            require(trial['result'] is None, 'trial_already_resolved')
            trial['result'] = dict(outcome=row['outcome'], limit_kwh=row['limit_kwh'], evidence=evidence,
                                   reviewed_at=self.at, late=self.at >= trial['deadline'])
        if accepted and row['kind'] == 'hold':
            hold = self.holds[row['target']]
            require(not hold['released'], 'hold_already_released')
            hold.update(released=True, release_evidence=evidence)
        row['review'] = review
        return row

    def _operating_blocks(self, window, branch):
        blocks = self._permit_blocks(window, branch)
        current = next((row for row in self.trials.values()
                        if row['window'] == window['id'] and row['branch'] == branch), None)
        if current is None:
            prior = [row for row in self.trials.values() if row['branch'] == branch and row['result']
                     and self.windows[row['window']]['end'] <= window['start']]
            latest = max(prior, key=lambda row: self.windows[row['window']]['start'], default=None)
            if latest and latest['result']['outcome'] == 'fail':
                blocks.append(dict(code='prior_trial_failed', trial=latest['id']))
            if branch in window['damaged']:
                blocks.append(dict(code='trial_required', branch=branch))
        elif current['result'] is None:
            code = 'trial_result_overdue' if self.at >= current['deadline'] else 'trial_result_pending'
            blocks.append(dict(code=code, trial=current['id'], deadline=current['deadline']))
        elif current['result']['outcome'] == 'fail':
            blocks.append(dict(code='trial_failed', trial=current['id']))
        return blocks, current

    def execute(self, request, measured, reference):
        row = get(self.requests, request)
        window = self.windows[row['window']]
        require(row['status'] == 'committed', 'request_not_committed')
        number(measured)
        name(reference)
        try:
            self._window_action(row['window'], executing=True)
        except RuleError as error:
            blocks = [dict(code=error.args[0], **error.args[1])]
            trial = None
        else:
            blocks, trial = self._operating_blocks(window, row['branch'])
        if not measured:
            blocks.append(dict(code='no_measured_delivery'))
        if measured > row['heat']:
            blocks.append(dict(code='above_commitment', limit_kwh=row['heat']))
        if trial and trial['result'] and trial['result']['outcome'] == 'partial':
            limit = trial['result']['limit_kwh']
            if measured > limit:
                blocks.append(dict(code='above_trial_limit', trial=trial['id'], limit_kwh=limit))
        attempt = dict(at=self.at, measured_kwh=measured, reference=reference, blockers=blocks)
        row['attempts'].append(attempt)
        if not blocks:
            row.update(status='running', delivery=attempt)
        return dict(request=request, status=row['status'], attempt=attempt)

    def _service(self, window, requests):
        service = {}
        for district, demand in window['demand'].items():
            config = version(self.districts, district, window['start'])
            actual = sum(row['delivery']['measured_kwh'] for row in requests
                         if row['district'] == district and 'delivery' in row)
            stored = self._stored(window, district)
            storage_used = min(stored, max(0, demand - actual))
            effective = actual + storage_used
            service[district] = dict(demand_kwh=demand, critical_kwh=config['critical'], measured_kwh=actual,
                                     storage_used=storage_used, stored_remaining_kwh=stored - storage_used,
                                     effective_kwh=effective, shortage_kwh=max(0, demand - effective),
                                     critical_shortage_kwh=max(0, config['critical'] - effective))
        return service

    def finalize(self, window):
        row = get(self.windows, window)
        require(self.at >= row['end'] and not row['finalized'], 'window_cannot_finalize')
        require(all(other['finalized'] for other in self.windows.values() if other['end'] <= row['start']),
                'earlier_windows_unfinalized')
        requests = [item for item in self.requests.values() if item['window'] == window]
        row.update(finalized=True, service=self._service(row, requests))
        for item in requests:
            if item['status'] == 'running':
                item.update(status='completed', stopped_at=row['end'])
            elif item['status'] in ('candidate', 'committed'):
                item['closed_unfulfilled'] = True
                item['status'] = 'expired' if item['status'] == 'candidate' else 'unfulfilled'
        return row

    def field(self, window):
        row = get(self.windows, window)
        requests = [item for item in self.requests.values() if item['window'] == window]
        decisions, occupied = ([], {}) if row['finalized'] or self.at >= row['end'] else self._allocation(row)
        relevant = sorted((branch for branch in self.branches.values() if branch['district'] in row['demand']),
                          key=lambda item: item['id'])
        gates = {branch['id']: self._operating_blocks(row, branch['id'])[0] for branch in relevant}
        service = dict(row.get('service') or self._service(row, requests))
        for district, result in service.items():
            planned = next((item for item in occupied.values()
                            if item['district'] == district and item['window'] == window), None)
            plan_kwh = 0
            if planned and (planned['status'] == 'running' or not gates[planned['branch']]):
                if planned['status'] == 'running':
                    plan_kwh = planned['delivery']['measured_kwh']
                else:
                    _, trial = self._operating_blocks(row, planned['branch'])
                    limit = trial['result']['limit_kwh'] if trial and trial['result'] else None
                    plan_kwh = planned['heat'] if limit is None else min(planned['heat'], limit)
            if row['finalized'] or self.at >= row['end']:
                plan_kwh = result['measured_kwh']
            available = plan_kwh + self._stored(row, district)
            service[district] = dict(result, recoverable=available >= result['critical_kwh'],
                                     planned_delivery_kwh=plan_kwh,
                                     planned_shortage_kwh=max(0, result['demand_kwh'] - available),
                                     planned_critical_shortage_kwh=max(0, result['critical_kwh'] - available))
        permits = [item for item in self.permits.values() if item['window'] == window]
        trials = [item for item in self.trials.values() if item['window'] == window]
        holds = [item for item in self.holds.values()
                 if any(self._shared(branch['id'], item['branch']) for branch in relevant)]
        trial_ids = {item['id'] for item in trials}
        trial_ids.update(block['trial'] for blocks in gates.values() for block in blocks if 'trial' in block)
        hold_ids = {item['id'] for item in holds}
        evidence = [item for item in self.evidences.values()
                    if item['target'] in (trial_ids if item['kind'] == 'trial' else hold_ids)]
        return dict(window=row, service=service, decisions=decisions, requests=requests,
                    permits=permits, trials=trials, holds=holds, evidence=evidence, branch_blockers=gates,
                    trial_blockers={branch['id']: self._permit_blocks(row, branch['id']) for branch in relevant})

    def shift(self, window):
        snapshot = self.field(window)
        earlier_unfinalized = [row['id'] for row in sorted(self.windows.values(), key=lambda row: row['start'])
                               if row['end'] <= snapshot['window']['start'] and not row['finalized']]
        return open_items(self.at, snapshot, trials=self.trials, permits=self.permits,
                          earlier_unfinalized=earlier_unfinalized)

    def supplement(self, district, start, end):
        return delivery_table(self.at, district, start, end, self.meter(district, start, end))

    def _append_revision(self, account, heat, kind, reference, windows=()):
        revision = dict(number=len(account['revisions']) + 1, shortage_kwh=heat,
                        kind=kind, reference=name(reference), at=self.at, windows=list(windows))
        account['revisions'].append(revision)

    def estimate(self, id, district, start, end, households, shortage, reference):
        new(self.accounts, id)
        number(start)
        number(end, start + 1)
        require(start <= self.at, 'outage_not_started')
        version(self.districts, district, start)
        require(isinstance(households, list) and bool(households), 'invalid_households')
        households = sorted(name(item) for item in households)
        require(len(set(households)) == len(households), 'duplicate_household')
        row = dict(id=id, district=district, start=start, end=end, households=households,
                   revisions=[], promises=[], receipts=[], disputes=[])
        require(not any(other['district'] == district and overlaps(row, other)
                        for other in self.accounts.values()), 'compensation_period_overlap')
        self._append_revision(row, number(shortage), 'field_estimate', reference)
        self.accounts[id] = row
        return self._balance(row)

    def dispute(self, account, id, reference):
        row = get(self.accounts, account)
        name(id)
        require(all(item['id'] != id for item in row['disputes']), 'already_exists', id=id)
        require(not any(item['resolution'] is None for item in row['disputes']), 'dispute_pending')
        item = dict(id=id, reference=name(reference), at=self.at, resolution=None)
        row['disputes'].append(item)
        return self._balance(row)

    def reconcile(self, account, reference, windows=None, shortage=None, dispute=None):
        row = get(self.accounts, account)
        pending = next((item for item in row['disputes'] if item['resolution'] is None), None)
        require(dispute == (pending['id'] if pending else None), 'dispute_reference_mismatch')
        if windows is None:
            require(row['revisions'][-1]['kind'] != 'metered', 'metered_evidence_required')
            self._append_revision(row, number(shortage), 'estimate_review', reference)
        else:
            require(shortage is None and isinstance(windows, list) and bool(windows), 'invalid_meter_windows')
            periods = sorted((get(self.windows, key) for key in windows), key=lambda item: item['start'])
            cursor = row['start']
            heat = 0
            for period in periods:
                require(period['finalized'] and period['start'] == cursor and row['district'] in period['demand'],
                        'meter_coverage_gap', window=period['id'], expected_start=cursor)
                cursor = period['end']
                heat += period['service'][row['district']]['shortage_kwh']
            require(cursor == row['end'], 'meter_coverage_gap', expected_end=row['end'], actual_end=cursor)
            self._append_revision(row, heat, 'metered', reference, [period['id'] for period in periods])
        if pending:
            pending['resolution'] = row['revisions'][-1]['number']
        return self._balance(row)

    def _balance(self, account):
        households = account['households']
        quota, remainder = divmod(account['revisions'][-1]['shortage_kwh'], len(households))
        balances = {}
        for index, household in enumerate(households):
            entitlement = quota + (index < remainder)
            promised = sum(item['heat_kwh'] for item in account['promises'] if item['household'] == household)
            paid = sum(item['heat_kwh'] for item in account['receipts'] if item['household'] == household)
            remaining = max(0, entitlement - paid)
            balances[household] = dict(entitlement_kwh=entitlement, promised_kwh=promised, paid_kwh=paid,
                                       balance_kwh=remaining, excess_paid_kwh=max(0, paid - entitlement),
                                       claimable_kwh=max(0, min(remaining, promised - paid)))
        if any(item['resolution'] is None for item in account['disputes']):
            status = 'under_review'
        elif all(item['balance_kwh'] == 0 for item in balances.values()) and account['receipts']:
            status = 'supplied'
        elif account['receipts']:
            status = 'partly_supplied'
        elif account['promises']:
            status = 'promised'
        else:
            status = 'assessed'
        return dict(account, status=status, covered_households=len(households), balances=balances,
                    balance_kwh=sum(item['balance_kwh'] for item in balances.values()))

    def promise(self, account, household, heat, reference):
        row = get(self.accounts, account)
        balance = get(self._balance(row)['balances'], household)
        require(number(heat, 1) <= max(0, balance['entitlement_kwh'] - balance['promised_kwh']),
                'above_unpromised_balance')
        row['promises'].append(dict(household=household, heat_kwh=heat, reference=name(reference), at=self.at))
        return self._balance(row)

    def payout(self, account, household, heat, receipt):
        new(self.receipts, receipt)
        row = get(self.accounts, account)
        book = self._balance(row)
        require(book['status'] != 'under_review', 'dispute_pending')
        balance = get(book['balances'], household)
        require(number(heat, 1) <= balance['claimable_kwh'], 'above_claimable_balance',
                claimable_kwh=balance['claimable_kwh'])
        item = dict(id=receipt, household=household, heat_kwh=heat, at=self.at,
                    revision=row['revisions'][-1]['number'])
        self.receipts[receipt] = item
        row['receipts'].append(item)
        return self._balance(row)

    def meter(self, district, start, end):
        get(self.districts, district)
        number(start)
        number(end, start + 1)
        period = dict(start=start, end=end)
        windows = []
        for row in sorted(self.windows.values(), key=lambda item: item['start']):
            if district not in row['demand'] or not overlaps(row, period):
                continue
            deliveries = [dict(request=item['id'], source=item['source'], branch=item['branch'], **item['delivery'])
                          for item in self.requests.values()
                          if item['window'] == row['id'] and item['district'] == district and 'delivery' in item]
            windows.append(dict(id=row['id'], start=row['start'], end=row['end'], finalized=row['finalized'],
                                usable_for_review=row['finalized'] and start <= row['start'] and row['end'] <= end,
                                service=row.get('service', {}).get(district), deliveries=deliveries))
        accounts = [self._balance(row) for row in self.accounts.values()
                    if row['district'] == district and overlaps(row, period)]
        return dict(district=district, windows=windows, accounts=accounts)


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class Workbench:
    """SQLite journal. Successful commands and logged execution attempts replay in order."""

    def __init__(self, database):
        self.database = database

    def _session(self):
        return sqlite3.connect(self.database, timeout=10)

    @staticmethod
    def _apply(state, at, action, data):
        state.at = at
        target = RESCHEDULE_ALIASES.get(action, action)
        return getattr(state, target)(**data)

    def _run(self, commands=(), query=None):
        with closing(self._session()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS journal ('
                       'seq INTEGER PRIMARY KEY, command_id TEXT UNIQUE NOT NULL, '
                       'at INTEGER NOT NULL, action TEXT NOT NULL, input TEXT NOT NULL, output TEXT NOT NULL)')
            db.execute('BEGIN' if query else 'BEGIN IMMEDIATE')
            state = State()
            if query:
                at, action, data = query
                records = db.execute('SELECT at, action, input FROM journal WHERE at <= ? ORDER BY seq', (at,))
            else:
                records = db.execute('SELECT at, action, input FROM journal ORDER BY seq')
            for time, operation, payload in records:
                self._apply(state, time, operation, json.loads(payload))
            if query:
                return self._apply(state, at, action, data)
            results = []
            for command_id, at, action, data in commands:
                name(command_id)
                number(at)
                require(action in State.commands, 'unknown_command')
                payload = encode(data)
                previous = db.execute('SELECT at, action, input, output FROM journal WHERE command_id = ?',
                                      (command_id,)).fetchone()
                if previous:
                    require(previous[:3] == (at, action, payload), 'command_id_conflict', id=command_id)
                    results.append(json.loads(previous[3]))
                    continue
                require(at >= state.at, 'time_before_last_command', last_at=state.at)
                output = encode(self._apply(state, at, action, json.loads(payload)))
                db.execute('INSERT INTO journal (command_id, at, action, input, output) VALUES (?, ?, ?, ?, ?)',
                           (command_id, at, action, payload, output))
                results.append(json.loads(output))
            return results

    def command(self, command_id, at, action, *, role, **data):
        require(action in State.roles.get(role, ()), 'role_not_authorized')
        return self._run([(command_id, at, action, data)])[0]

    def query(self, at, action, **data):
        number(at)
        require(action in State.queries, 'unknown_query')
        return self._run(query=(at, action, data))

    def demo(self):
        commands = [
            ('district', dict(id='clinic', effective=0, critical=45, stored=10)),
            ('district', dict(id='homes', effective=0, critical=15, stored=5)),
            ('source', dict(id='central', effective=0, capacity=65, min_off=5, districts=['clinic', 'homes'])),
            ('branch', dict(id='clinic-loop', district='clinic')),
            ('branch', dict(id='homes-loop', district='homes')),
            ('window', dict(id='morning', start=10, end=20, demand={'clinic': 60, 'homes': 40}, damaged=[])),
            ('permit', dict(id='clinic-morning', window='morning', branch='clinic-loop')),
            ('permit', dict(id='homes-morning', window='morning', branch='homes-loop')),
            ('request', dict(id='clinic-heat', window='morning', branch='clinic-loop', source='central', heat=45, order=0)),
            ('request', dict(id='homes-heat', window='morning', branch='homes-loop', source='central', heat=20, order=0)),
            ('commit', dict(window='morning')),
        ]
        return self._run([(f'demo/{index}', 0, action, data) for index, (action, data) in enumerate(commands)])
