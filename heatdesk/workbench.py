"""District heating workbench. Times are integer minutes, heat is integer kWh."""
import json
import sqlite3
from collections import deque
from contextlib import closing

from .shift import open_items
from .supplement import delivery_table


class RuleError(ValueError):
    pass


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


class IntegerFlow:
    """Tiny integer-capacity max-flow network with inspectable arc usage.

    Edges are mutable lists ``[target, reverse_index, residual_capacity,
    initial_capacity]`` so the amount that actually traversed an arc can be
    read back for the batch-level deduction records.
    """

    def __init__(self):
        self.graph = {}

    def add_edge(self, source, target, capacity):
        if capacity <= 0:
            return None
        forward = [target, len(self.graph.setdefault(target, [])), capacity, capacity]
        backward = [source, len(self.graph.setdefault(source, [])), 0, 0]
        self.graph.setdefault(source, []).append(forward)
        self.graph[target].append(backward)
        return forward

    def max_flow(self, source, sink, limit):
        total = 0
        while total < limit:
            parent = {}
            queue = deque([source])
            while queue and sink not in parent:
                node = queue.popleft()
                for index, edge in enumerate(self.graph.get(node, ())):
                    target, _reverse, capacity, _initial = edge
                    if capacity > 0 and target not in parent:
                        parent[target] = (node, index)
                        queue.append(target)
            if sink not in parent:
                break
            pushed = limit - total
            node = sink
            while node != source:
                parent_node, index = parent[node]
                pushed = min(pushed, self.graph[parent_node][index][2])
                node = parent_node
            node = sink
            while node != source:
                parent_node, index = parent[node]
                edge = self.graph[parent_node][index]
                edge[2] -= pushed
                self.graph[node][edge[1]][2] += pushed
                node = parent_node
            total += pushed
        return total

    @staticmethod
    def used(edge):
        return edge[3] - edge[2]


def batch_allocation(demand_lines, batch_capacity):
    """Cover integer demand lines with mutually disjoint batch stock.

    ``demand_lines`` is a sequence of ``(line_id, amount_kwh, eligible_batch_ids)``
    and ``batch_capacity`` maps batch id to its remaining kWh.  Returns
    ``{line_id: {batch_id: kwh}}`` for a complete arrangement, or ``None`` when
    the lines cannot all be covered at once (the capacity form of Hall's
    condition, solved as a max flow).
    """
    lines = [(line_id, int(amount), tuple(eligible))
             for line_id, amount, eligible in demand_lines]
    assignment = {line_id: {} for line_id, _amount, _eligible in lines}
    total = sum(amount for _id, amount, _eligible in lines if amount > 0)
    if total == 0:
        return assignment
    network = IntegerFlow()
    source, sink = ('flow-source',), ('flow-sink',)
    batch_nodes = {batch_id: ('batch', batch_id) for batch_id in batch_capacity}
    line_nodes = {line_id: ('demand', line_id) for line_id, _amount, _eligible in lines}
    for batch_id, capacity in batch_capacity.items():
        if capacity > 0:
            network.add_edge(source, batch_nodes[batch_id], capacity)
    arcs = []
    for line_id, amount, eligible in lines:
        if amount <= 0:
            continue
        line_node = line_nodes[line_id]
        network.add_edge(line_node, sink, amount)
        for batch_id in eligible:
            if batch_id in batch_nodes and batch_capacity.get(batch_id, 0) > 0:
                edge = network.add_edge(batch_nodes[batch_id], line_node, amount)
                if edge is not None:
                    arcs.append((line_id, batch_id, edge))
    if network.max_flow(source, sink, total) != total:
        return None
    for line_id, batch_id, edge in arcs:
        taken = IntegerFlow.used(edge)
        if taken:
            assignment[line_id][batch_id] = taken
    return assignment


class State:
    commands = (
        'district', 'source', 'branch', 'window', 'request', 'withdraw', 'commit',
        'execute', 'finalize', 'permit', 'hold', 'trial', 'evidence', 'review',
        'estimate', 'reconcile', 'promise', 'payout', 'dispute',
        'batch_enable', 'batch', 'reserve',
        # Accepted alternative spellings for the batch-inventory actions.
        'enable_batches', 'enable_batch', 'batch_account', 'batch_mode',
        'batches', 'register_batch', 'add_batch',
        'reservation', 'reserve_heat',
    )
    queries = ('configuration', 'field', 'meter', 'shift', 'supplement')
    roles = {
        'dispatch': ('district', 'source', 'branch', 'window', 'request', 'withdraw', 'commit',
                     'finalize', 'batch_enable', 'batch', 'reserve'),
        'field': ('execute', 'permit', 'hold', 'trial', 'evidence', 'estimate', 'payout', 'dispute'),
        'meter': ('review', 'reconcile', 'promise'),
    }
    # Alternative action names -> canonical handler name.
    action_aliases = {
        'enable_batches': 'batch_enable',
        'enable_batch': 'batch_enable',
        'batch_account': 'batch_enable',
        'batch_mode': 'batch_enable',
        'batches': 'batch',
        'register_batch': 'batch',
        'add_batch': 'batch',
        'reservation': 'reserve',
        'reserve_heat': 'reserve',
    }
    # Alternative payload field names -> canonical handler parameter.
    field_aliases = {
        'batch_enable': {'id': 'district', 'district_id': 'district'},
        'batch': {
            'kwh': 'heat', 'heat_kwh': 'heat', 'amount_kwh': 'heat', 'amount': 'heat',
            'earliest': 'available_from', 'earliest_minute': 'available_from',
            'available_start': 'available_from', 'available_from_minute': 'available_from',
            'from_minute': 'available_from', 'start_minute': 'available_from',
            'start': 'available_from',
            'expiry': 'available_until', 'expires': 'available_until', 'expire_at': 'available_until',
            'available_end': 'available_until', 'available_to': 'available_until',
            'until_minute': 'available_until', 'to_minute': 'available_until',
            'end_minute': 'available_until', 'end': 'available_until',
        },
        'reserve': {'kwh': 'heat', 'heat_kwh': 'heat', 'amount_kwh': 'heat',
                    'reserve_kwh': 'heat', 'amount': 'heat', 'window_id': 'window',
                    'district_id': 'district'},
        'finalize': {'batch_usage': 'extra', 'extra_usage': 'extra', 'usage': 'extra',
                     'storage_usage': 'extra', 'batch_extra': 'extra', 'storage': 'extra',
                     'storage_kwh': 'extra', 'extra_kwh': 'extra', 'usage_kwh': 'extra',
                     'batch_kwh': 'extra'},
    }

    @classmethod
    def canonical_action(cls, action):
        return cls.action_aliases.get(action, action)

    @classmethod
    def normalize_input(cls, action, data):
        aliases = cls.field_aliases.get(cls.canonical_action(action))
        if not aliases or not isinstance(data, dict):
            return data
        normalized = dict(data)
        for alias, canonical in aliases.items():
            if alias in normalized:
                if canonical not in normalized:
                    normalized[canonical] = normalized[alias]
                del normalized[alias]
        return normalized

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
        self.batches = {}
        self.reservations = {}
        self.batch_districts = {}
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
                    branches=list(self.branches.values()),
                    batch_districts=sorted(self.batch_districts),
                    batches=[self._batch_view(row)
                             for row in sorted(self.batches.values(), key=lambda item: item['id'])],
                    reservations=[self._reservation_view(row)
                                  for row in sorted(self.reservations.values(), key=lambda item: item['id'])])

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
        row = dict(id=id, start=start, end=end, demand=demand, damaged=sorted(set(damaged)), finalized=False)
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
        if district in self.batch_districts:
            return sum(row['heat_kwh'] - row['used_kwh']
                       for row in self.batches.values() if row['district'] == district)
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

    # ---- Registered heat batches and future-window reservations ----

    def _batch_view(self, row):
        return dict(id=row['id'], district=row['district'], heat_kwh=row['heat_kwh'],
                    used_kwh=row['used_kwh'], remaining_kwh=row['heat_kwh'] - row['used_kwh'],
                    available_from=row['available_from'], available_until=row['available_until'],
                    created_at=row['created_at'])

    def _reservation_view(self, row):
        return dict(id=row['id'], district=row['district'], window=row['window'],
                    heat_kwh=row['heat_kwh'], status=row['status'], applied_kwh=row['applied_kwh'],
                    created_at=row['created_at'], settled_at=row['settled_at'])

    def batch_enable(self, district):
        """Explicitly switch a district onto numbered, batch-managed inventory."""
        name(district)
        get(self.districts, district)
        require(district not in self.batch_districts, 'batch_already_enabled', district=district)
        row = dict(district=district, enabled_at=self.at)
        self.batch_districts[district] = row
        return row

    def batch(self, id, district, heat, available_from, available_until):
        """Register one confirmed numbered heat batch for a batch-managed district."""
        new(self.batches, id)
        name(district)
        get(self.districts, district)
        require(district in self.batch_districts, 'batch_management_disabled', district=district)
        heat = number(heat, 1)
        available_from = number(available_from)
        require(type(available_until) is int and available_until >= available_from + 1,
                'invalid_batch_interval', available_from=available_from,
                available_until=available_until)
        row = dict(id=id, district=district, heat_kwh=heat,
                   available_from=available_from, available_until=available_until,
                   used_kwh=0, created_at=self.at)
        self.batches[id] = row
        return self._batch_view(row)

    @staticmethod
    def _batch_covers(batch, window):
        # Windows are half-open [start, end); the batch span is the boundary
        # interval [available_from, available_until] and the whole window must
        # lie inside it.
        return (batch['available_from'] <= window['start']
                and window['end'] <= batch['available_until'])

    def _district_batches(self, district):
        return sorted((row for row in self.batches.values() if row['district'] == district),
                      key=lambda row: (row['available_from'], row['id']))

    def _active_reservations(self, district=None, window=None):
        return [row for row in self.reservations.values()
                if row['status'] == 'active'
                and (district is None or row['district'] == district)
                and (window is None or row['window'] == window)]

    def _reservation_lines(self, district, extra=None):
        lines = []
        reservations = self._active_reservations(district)
        if extra is not None:
            reservations = reservations + [extra]
        batches = self._district_batches(district)
        for reservation in reservations:
            window = self.windows[reservation['window']]
            eligible = [batch['id'] for batch in batches
                        if self._batch_covers(batch, window)]
            lines.append((('reservation', reservation['id']), reservation['heat_kwh'], eligible))
        return lines

    def _reservation_plan(self, district, extra=None):
        """Feasible disjoint cover of every outstanding reservation (plus extra)."""
        capacity = {batch['id']: batch['heat_kwh'] - batch['used_kwh']
                    for batch in self._district_batches(district)}
        return batch_allocation(self._reservation_lines(district, extra), capacity)

    def reserve(self, id, district, window, heat):
        """Reserve a backstop amount for a registered future window.

        Acceptance is atomic: with the new reservation included, ALL outstanding
        reservations of the district must be simultaneously coverable by
        mutually disjoint batch stock.  Reservations promise deliverable heat
        only; concrete batches are re-allocated at finalize time, so a later
        registered qualified batch may take over an existing reservation.
        """
        new(self.reservations, id)
        name(district)
        get(self.districts, district)
        require(district in self.batch_districts, 'batch_management_disabled', district=district)
        win = self._window_action(window)
        require(district in win['demand'], 'district_outside_window', district=district)
        config = version(self.districts, district, win['start'])
        heat = number(heat, 1)
        critical = config['critical']
        require(heat <= critical, 'reservation_above_critical',
                heat_kwh=heat, critical_kwh=critical)
        already = sum(row['heat_kwh'] for row in self._active_reservations(district, window))
        require(already + heat <= critical, 'reservation_over_critical',
                reserved_kwh=already, heat_kwh=heat, critical_kwh=critical)
        item = dict(id=id, district=district, window=window, heat_kwh=heat,
                    status='active', applied_kwh=0, created_at=self.at, settled_at=None)
        available = sum(batch['heat_kwh'] - batch['used_kwh']
                        for batch in self._district_batches(district))
        require(self._reservation_plan(district, item) is not None, 'reservation_uncoverable',
                district=district, requested_kwh=already + heat, available_kwh=available)
        self.reservations[id] = item
        return self._reservation_view(item)

    def _finalize_batch_plan(self, window_row, district, window_qty):
        """Joint arrangement for this window's storage draw and all reservations
        still targeting later windows.  The current window's own reservations are
        cashed into ``window_qty`` (automatic backstop plus dispatcher extra)."""
        batches = self._district_batches(district)
        capacity = {batch['id']: batch['heat_kwh'] - batch['used_kwh'] for batch in batches}
        window_eligible = [batch['id'] for batch in batches
                           if self._batch_covers(batch, window_row)]
        lines = [(('window', window_row['id'], district), window_qty, window_eligible)]
        for reservation in self._active_reservations(district):
            if reservation['window'] == window_row['id']:
                continue
            future_window = self.windows[reservation['window']]
            eligible = [batch['id'] for batch in batches
                        if self._batch_covers(batch, future_window)]
            lines.append((('reservation', reservation['id']), reservation['heat_kwh'], eligible))
        return batch_allocation(lines, capacity)

    def _finalizable_now(self, row):
        return (not row['finalized'] and self.at >= row['end']
                and all(other['finalized'] for other in self.windows.values()
                        if other['end'] <= row['start']))

    def _batch_decision(self, row, district, actual=None):
        """The automatic backstop draw and the dispatcher's extra-usage ceiling."""
        config = version(self.districts, district, row['start'])
        if actual is None:
            actual = self._measured_delivery(row, district)
        here = self._active_reservations(district, row['id'])
        reserved = sum(item['heat_kwh'] for item in here)
        critical_gap = max(0, config['critical'] - actual)
        backstop = min(reserved, critical_gap)
        max_extra = None
        if self._finalizable_now(row):
            eligible = [batch for batch in self._district_batches(district)
                        if self._batch_covers(batch, row)]
            ceiling = sum(batch['heat_kwh'] - batch['used_kwh'] for batch in eligible) - backstop
            best = 0
            if ceiling >= 0 and self._finalize_batch_plan(row, district, backstop) is not None:
                low, high = 0, ceiling
                while low <= high:
                    mid = (low + high) // 2
                    if self._finalize_batch_plan(row, district, backstop + mid) is not None:
                        best = mid
                        low = mid + 1
                    else:
                        high = mid - 1
            max_extra = best
        return dict(district=district, batch_managed=True,
                    critical_kwh=config['critical'], demand_kwh=row['demand'][district],
                    measured_kwh=actual, reserved_kwh=reserved, backstop_kwh=backstop,
                    critical_gap_kwh=critical_gap, extra_min_kwh=0, extra_max_kwh=max_extra,
                    requires_decision=bool(max_extra and max_extra > 0),
                    finalizable=self._finalizable_now(row),
                    batches=[self._batch_view(batch) for batch in self._district_batches(district)],
                    reservations=[self._reservation_view(item)
                                  for item in sorted(self._active_reservations(district),
                                                     key=lambda item: item['id'])])

    def _normalize_extra(self, row, extra):
        if extra is None:
            return None
        managed = [district for district in row['demand'] if district in self.batch_districts]
        if type(extra) is int:
            require(len(managed) == 1, 'invalid_extra_usage', extra_kwh=extra)
            return {managed[0]: number(extra)}
        if isinstance(extra, dict):
            result = {}
            for district, value in extra.items():
                name(district)
                require(district in row['demand'] and district in self.batch_districts,
                        'invalid_extra_district', district=district)
                result[district] = number(value)
            return result
        if isinstance(extra, list):
            result = {}
            for item in extra:
                require(isinstance(item, dict), 'invalid_extra_usage')
                district = item.get('district') or item.get('id')
                value = item.get('heat', item.get('heat_kwh', item.get('kwh')))
                name(district)
                require(district in row['demand'] and district in self.batch_districts,
                        'invalid_extra_district', district=district)
                result[district] = number(value)
            return result
        raise RuleError('invalid_extra_usage', {})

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

    def _shared(self, left, right):
        a = self.branches[left]
        b = self.branches[right]
        return left == right or (a['boundary'] is not None and a['boundary'] == b['boundary'])

    def _permit_blocks(self, window, branch):
        blocks = [dict(code='active_hold', hold=row['id'], branch=row['branch'])
                  for row in self.holds.values() if not row['released'] and self._shared(branch, row['branch'])]
        if not any(row['window'] == window['id'] and row['branch'] == branch for row in self.permits.values()):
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
        require(not any(item['window'] == window and item['branch'] == branch for item in self.permits.values()),
                'permit_exists')
        item = dict(id=id, window=window, branch=branch, issued_at=self.at)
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

    def _measured_delivery(self, window, district, requests=None):
        if requests is None:
            requests = [item for item in self.requests.values() if item['window'] == window['id']]
        return sum(item['delivery']['measured_kwh'] for item in requests
                   if item['district'] == district and 'delivery' in item)

    def _legacy_service(self, window, district, config, actual):
        stored = self._stored(window, district)
        storage_used = min(stored, max(0, window['demand'][district] - actual))
        effective = actual + storage_used
        return dict(demand_kwh=window['demand'][district], critical_kwh=config['critical'],
                    measured_kwh=actual, storage_used=storage_used,
                    stored_remaining_kwh=stored - storage_used,
                    effective_kwh=effective, shortage_kwh=max(0, window['demand'][district] - effective),
                    critical_shortage_kwh=max(0, config['critical'] - effective))

    def _batch_preview_service(self, window, district, config, actual):
        decision = self._batch_decision(window, district, actual)
        # Before the dispatcher confirms extra usage the preview only counts the
        # automatic backstop draw; the optional extra is reported as a ceiling.
        storage_used = decision['backstop_kwh']
        remaining = sum(batch['remaining_kwh'] for batch in decision['batches'])
        effective = actual + storage_used
        service = dict(demand_kwh=window['demand'][district], critical_kwh=config['critical'],
                       measured_kwh=actual, storage_used=storage_used,
                       stored_remaining_kwh=remaining, effective_kwh=effective,
                       shortage_kwh=max(0, window['demand'][district] - effective),
                       critical_shortage_kwh=max(0, config['critical'] - effective),
                       batch_managed=True, backstop_kwh=decision['backstop_kwh'],
                       extra_kwh=0, extra_max_kwh=decision['extra_max_kwh'],
                       batch_allocations=[],
                       batch_remaining_kwh={batch['id']: batch['remaining_kwh']
                                            for batch in decision['batches']})
        return service

    def _service(self, window, requests):
        service = {}
        for district, demand in window['demand'].items():
            config = version(self.districts, district, window['start'])
            actual = self._measured_delivery(window, district, requests)
            if district in self.batch_districts:
                service[district] = self._batch_preview_service(window, district, config, actual)
            else:
                service[district] = self._legacy_service(window, district, config, actual)
        return service

    def finalize(self, window, extra=None):
        row = get(self.windows, window)
        require(self.at >= row['end'] and not row['finalized'], 'window_cannot_finalize')
        require(all(other['finalized'] for other in self.windows.values() if other['end'] <= row['start']),
                'earlier_windows_unfinalized')
        requests = [item for item in self.requests.values() if item['window'] == window]
        managed = [district for district in row['demand'] if district in self.batch_districts]
        decisions = {district: self._batch_decision(row, district) for district in managed}

        extra_map = self._normalize_extra(row, extra)
        if extra_map is None:
            choices = [decisions[district] for district in managed
                       if decisions[district]['requires_decision']]
            require(not choices, 'extra_decision_required',
                    options=[dict(district=item['district'], min_kwh=0,
                                 max_kwh=item['extra_max_kwh'],
                                 automatic_kwh=item['backstop_kwh']) for item in choices])
            extra_map = {district: 0 for district in managed}
        else:
            for district in managed:
                extra_map.setdefault(district, 0)

        # Validate the complete allocation for every batch district BEFORE any
        # deduction: an unallocatable extra request is returned as one whole
        # failed command, leaving the window pending and every batch untouched.
        plans = {}
        settlement = []
        for district in managed:
            decision = decisions[district]
            extra_kwh = extra_map[district]
            qty = decision['backstop_kwh'] + extra_kwh
            plan = self._finalize_batch_plan(row, district, qty)
            if plan is None:
                require(False, 'extra_usage_unallocatable', district=district,
                        requested_extra_kwh=extra_kwh, required_storage_kwh=qty,
                        max_extra_kwh=decision['extra_max_kwh'] if decision['extra_max_kwh'] is not None else 0)
            window_alloc = plan.get(('window', row['id'], district), {})
            plans[district] = (qty, window_alloc)
            settlement.append(dict(
                district=district, demand_kwh=row['demand'][district],
                measured_kwh=decision['measured_kwh'], reserved_kwh=decision['reserved_kwh'],
                backstop_kwh=decision['backstop_kwh'], extra_kwh=extra_kwh, storage_kwh=qty,
                allocations=[dict(batch=batch_id, used_kwh=taken)
                            for batch_id, taken in sorted(window_alloc.items())]))

        service = {}
        for district, demand in row['demand'].items():
            config = version(self.districts, district, row['start'])
            actual = self._measured_delivery(row, district, requests)
            if district not in self.batch_districts:
                service[district] = self._legacy_service(row, district, config, actual)
                continue
            qty, window_alloc = plans[district]
            for batch_id, taken in window_alloc.items():
                self.batches[batch_id]['used_kwh'] += taken
            decision = decisions[district]
            remaining = {batch['id']: batch['heat_kwh'] - batch['used_kwh']
                         for batch in self._district_batches(district)}
            effective = actual + qty
            reservation_settlements = []
            pool = decision['backstop_kwh']
            for reservation in sorted(self._active_reservations(district, row['id']),
                                        key=lambda item: item['id']):
                applied = min(pool, reservation['heat_kwh'])
                pool -= applied
                reservation['applied_kwh'] = applied
                reservation['status'] = 'fulfilled' if applied == reservation['heat_kwh'] else 'released'
                reservation['settled_at'] = self.at
                reservation_settlements.append(dict(
                    id=reservation['id'], heat_kwh=reservation['heat_kwh'],
                    applied_kwh=applied, status=reservation['status']))
            service[district] = dict(
                demand_kwh=demand, critical_kwh=config['critical'], measured_kwh=actual,
                storage_used=qty, stored_remaining_kwh=sum(remaining.values()),
                effective_kwh=effective, shortage_kwh=max(0, demand - effective),
                critical_shortage_kwh=max(0, config['critical'] - effective),
                batch_managed=True, reserved_kwh=decision['reserved_kwh'],
                backstop_used_kwh=decision['backstop_kwh'],
                extra_used_kwh=extra_map[district],
                reservation_settlements=reservation_settlements,
                batch_allocations=[dict(batch=batch_id, used_kwh=taken)
                                   for batch_id, taken in sorted(window_alloc.items())],
                batch_remaining_kwh=remaining)

        row.update(finalized=True, service=service, batch_settlement=settlement)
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
        batch_decisions = [self._batch_decision(row, district)
                           for district in sorted(row['demand'])
                           if district in self.batch_districts]
        return dict(window=row, service=service, decisions=decisions, requests=requests,
                    permits=permits, trials=trials, holds=holds, evidence=evidence, branch_blockers=gates,
                    trial_blockers={branch['id']: self._permit_blocks(row, branch['id']) for branch in relevant},
                    batch_decisions=batch_decisions)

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
        return dict(district=district, windows=windows, accounts=accounts,
                     batch_managed=district in self.batch_districts,
                     batches=[self._batch_view(batch) for batch in self._district_batches(district)],
                     reservations=[self._reservation_view(item)
                                   for item in sorted(self.reservations.values(),
                                                      key=lambda item: item['id'])
                                   if item['district'] == district])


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
        action = State.canonical_action(action)
        data = State.normalize_input(action, data)
        return getattr(state, action)(**data)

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
                canonical = State.canonical_action(action)
                require(canonical in State.commands, 'unknown_command')
                payload = encode(data)
                previous = db.execute('SELECT at, action, input, output FROM journal WHERE command_id = ?',
                                      (command_id,)).fetchone()
                if previous:
                    require(previous[0] == at and previous[1] == canonical and previous[2] == payload,
                            'command_id_conflict', id=command_id)
                    results.append(json.loads(previous[3]))
                    continue
                require(at >= state.at, 'time_before_last_command', last_at=state.at)
                output = encode(self._apply(state, at, canonical, json.loads(payload)))
                db.execute('INSERT INTO journal (command_id, at, action, input, output) VALUES (?, ?, ?, ?, ?)',
                           (command_id, at, canonical, payload, output))
                results.append(json.loads(output))
            return results

    def command(self, command_id, at, action, *, role, **data):
        canonical = State.canonical_action(action)
        require(canonical in State.roles.get(role, ()), 'role_not_authorized')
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
