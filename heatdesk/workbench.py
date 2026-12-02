"""District heating workbench. Times are integer minutes, heat is integer kWh."""
import json
import sqlite3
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


class State:
    commands = (
        'district', 'source', 'branch', 'window', 'request', 'withdraw', 'commit',
        'execute', 'group_execute', 'finalize', 'permit', 'hold', 'trial', 'evidence',
        'review', 'estimate', 'reconcile', 'promise', 'payout', 'dispute',
        'link_plan', 'link_group', 'link_scenario', 'link_confirm', 'link_cancel',
    )
    queries = ('configuration', 'field', 'meter', 'shift', 'supplement', 'link')
    roles = {
        'dispatch': ('district', 'source', 'branch', 'window', 'request', 'withdraw', 'commit',
                    'finalize', 'link_plan', 'link_group', 'link_scenario', 'link_confirm',
                    'link_cancel'),
        'field': ('execute', 'group_execute', 'permit', 'hold', 'trial', 'evidence',
                  'estimate', 'payout', 'dispute'),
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
        self.link_plans = {}
        self.link_groups = {}
        self.link_scenarios = {}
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
        link_plans = self._confirmed_links(window['id'])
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
            if link_plans:
                owner = self._linked_owner(row['id'], window['id'])
                if owner is not None:
                    blocks.append(dict(code='linked_group_reserved', plan=owner['plan'],
                                       group=owner['group']))
                else:
                    simulated = {key: item for key, item in occupied.items() if key != old}
                    simulated[row['id']] = row
                    blocks.extend(self._link_commit_blocks(window, simulated))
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

    # ------------------------------------------------------------------
    # Linked recovery arrangements: groups of districts that must be
    # restored together, checked jointly under explicit seal scenarios.
    # ------------------------------------------------------------------

    def link_plan(self, id, window):
        new(self.link_plans, id)
        row = self._window_action(window)
        require(not any(plan['window'] == window and not plan['cancelled']
                        for plan in self.link_plans.values()),
                'link_plan_exists', window=window)
        plan = dict(id=id, window=window, created_at=self.at, status='draft',
                    cancelled=False, group_ids=[], scenario_ids=[],
                    confirmed_at=None, accepted_group_ids=[], confirmation=None)
        self.link_plans[id] = plan
        return plan

    def link_group(self, id, plan, required, minimums, requests):
        new(self.link_groups, id)
        plan_row = get(self.link_plans, plan)
        require(not plan_row['cancelled'] and plan_row['status'] == 'draft',
                'link_plan_not_editable', plan=plan, status=plan_row['status'])
        require(type(required) is bool, 'invalid_flag', field='required')
        require(isinstance(minimums, dict) and bool(minimums), 'invalid_minimums')
        minimums = {name(district): number(heat, 1) for district, heat in minimums.items()}
        window_row = self._window_action(plan_row['window'])
        for district in minimums:
            version(self.districts, district, window_row['start'])
            require(district in window_row['demand'], 'district_outside_window', district=district)
        require(isinstance(requests, list) and bool(requests), 'invalid_group_requests')
        requests = list(dict.fromkeys(name(request_id) for request_id in requests))
        referenced = set()
        for request_id in requests:
            request = get(self.requests, request_id)
            require(request['window'] == plan_row['window'], 'request_window_mismatch',
                    request=request_id)
            require(request['status'] == 'candidate', 'request_not_uncommitted', request=request_id,
                    status=request['status'])
            require(request['district'] in minimums, 'group_district_mismatch',
                    request=request_id, district=request['district'])
            referenced.add(request['district'])
        require(referenced == set(minimums), 'group_district_route_missing',
                missing=sorted(set(minimums) - referenced))
        for other_id in plan_row['group_ids']:
            other = self.link_groups[other_id]
            overlap = set(other['minimums']) & set(minimums)
            require(not overlap, 'district_in_other_group', districts=sorted(overlap))
        for district in minimums:
            occupied = [item for item in self.requests.values()
                        if item['window'] == plan_row['window'] and item['district'] == district
                        and item['status'] in ('committed', 'running', 'completed')]
            require(not occupied, 'district_already_committed', district=district,
                    requests=[item['id'] for item in occupied])
        group = dict(id=id, plan=plan, window=plan_row['window'], required=required,
                     minimums=minimums, request_ids=list(requests), created_at=self.at,
                     accepted=False, accepted_at=None, scenario_assignments=None)
        self.link_groups[id] = group
        plan_row['group_ids'].append(id)
        return group

    def link_scenario(self, id, plan, sealed):
        new(self.link_scenarios, id)
        plan_row = get(self.link_plans, plan)
        require(not plan_row['cancelled'] and plan_row['status'] == 'draft',
                'link_plan_not_editable', plan=plan, status=plan_row['status'])
        require(isinstance(sealed, list), 'invalid_sealed_branches')
        branches = []
        for branch in sealed:
            row = get(self.branches, name(branch))
            branches.append(row['id'])
        scenario = dict(id=id, plan=plan, sealed=sorted(set(branches)), created_at=self.at)
        self.link_scenarios[id] = scenario
        plan_row['scenario_ids'].append(id)
        return scenario

    def _confirmed_links(self, window_id=None):
        result = []
        for plan in self.link_plans.values():
            if plan['cancelled'] or plan['status'] != 'confirmed':
                continue
            if window_id is not None and plan['window'] != window_id:
                continue
            groups = [self.link_groups[gid] for gid in plan['accepted_group_ids']]
            if groups:
                result.append((plan, groups))
        return result

    def _linked_owner(self, request_id, window_id=None):
        for plan, groups in self._confirmed_links(window_id):
            for group in groups:
                if request_id in group['request_ids']:
                    return dict(plan=plan['id'], group=group['id'])
        return None

    def _occupied_requests(self):
        return {rid: row for rid, row in self.requests.items()
                if row['status'] in ('committed', 'running', 'completed')}

    def _source_capacity(self, source_id, at_time):
        return version(self.sources, source_id, at_time)['capacity']

    def _option_blocks(self, window_row, option_request, sealed, occupied, minimum=None):
        """Gate, access, floor and cross-window downtime blocks for a route."""
        blocks, _trial = self._operating_blocks(window_row, option_request['branch'])
        source_version = version(self.sources, option_request['source'], window_row['start'])
        if option_request['district'] not in source_version['districts']:
            blocks.append(dict(code='source_not_connected', source=option_request['source']))
        if option_request['branch'] in sealed:
            blocks.append(dict(code='scenario_sealed', branch=option_request['branch']))
        if minimum is not None and option_request['heat'] < minimum:
            blocks.append(dict(code='below_group_minimum', minimum_kwh=minimum,
                               heat_kwh=option_request['heat']))
        other_windows = sorted({item['window'] for item in occupied.values()
                                if item['source'] == option_request['source']
                                and item['window'] != window_row['id']})
        for key in other_windows:
            other = self.windows[key]
            earlier, later = sorted((window_row, other), key=lambda item: item['start'])
            min_off = version(self.sources, option_request['source'], later['start'])['min_off']
            if later['start'] - earlier['end'] < min_off:
                blocks.append(dict(code='source_min_off', window=key, minutes=min_off))
        return blocks

    def _link_slots(self, window_row, groups, sealed, occupied):
        """One slot per (group, district) with its ordered candidate routes."""
        sealed = set(sealed)
        slots = []
        for group in groups:
            for district in sorted(group['minimums']):
                minimum = group['minimums'][district]
                options = []
                for request_id in group['request_ids']:
                    request = self.requests[request_id]
                    if request['district'] != district:
                        continue
                    blocks = self._option_blocks(window_row, request, sealed, occupied, minimum)
                    options.append(dict(request=request['id'], district=district,
                                        group=group['id'], branch=request['branch'],
                                        source=request['source'], heat=request['heat'],
                                        order=request['order'], blocks=blocks))
                options.sort(key=lambda option: (option['order'], option['request']))
                slots.append(dict(group=group['id'], district=district, minimum=minimum,
                                  options=options))
        return slots

    def _solve_link(self, window_row, groups, sealed=(), occupied=None):
        """Exact joint assignment: every slot picks one route and all source
        capacities (including existing commitments) and downtime rules hold."""
        occupied = self._occupied_requests() if occupied is None else occupied
        slots = self._link_slots(window_row, groups, sealed, occupied)
        baseline = {}
        for item in occupied.values():
            if item['window'] == window_row['id']:
                baseline[item['source']] = baseline.get(item['source'], 0) + item['heat']
        capacities = {source_id: version(self.sources, source_id, window_row['start'])['capacity']
                      for slot in slots for option in slot['options']
                      for source_id in (option['source'],)}
        assignment = {}
        chosen_usage = {}
        chosen_options = {}

        def search(index, usage):
            if index == len(slots):
                return True
            slot = slots[index]
            for option in slot['options']:
                if option['blocks']:
                    continue
                projected = baseline.get(option['source'], 0) + usage.get(option['source'], 0) \
                    + option['heat']
                if projected > capacities[option['source']]:
                    continue
                key = (slot['group'], slot['district'])
                assignment[key] = option['request']
                chosen_options[key] = option
                usage[option['source']] = usage.get(option['source'], 0) + option['heat']
                if search(index + 1, usage):
                    return True
                usage[option['source']] -= option['heat']
                assignment.pop(key, None)
                chosen_options.pop(key, None)
            return False

        feasible = search(0, {})
        by_group = {}
        if feasible:
            for (group_id, district), request_id in assignment.items():
                by_group.setdefault(group_id, {})[district] = request_id
            for option in chosen_options.values():
                chosen_usage[option['source']] = chosen_usage.get(option['source'], 0) + option['heat']
        gate_only = self._solve_gate_only(slots)
        total_usage = dict(baseline)
        for source, heat in chosen_usage.items():
            total_usage[source] = total_usage.get(source, 0) + heat
        static_blocks = []
        for slot in slots:
            for option in slot['options']:
                for block in option['blocks']:
                    static_blocks.append(dict(block, group=slot['group'], district=slot['district'],
                                              request=option['request']))
        resource_blocked = (not feasible and gate_only)
        return dict(feasible=feasible, assignment=by_group, chosen_usage=chosen_usage,
                    total_usage=total_usage, slots=slots, static_blocks=static_blocks,
                    resource_blocked=resource_blocked)

    @staticmethod
    def _solve_gate_only(slots):
        """Whether gate/floor/downtime constraints alone allow a joint
        assignment (source capacity ignored), attributing failure to capacity."""
        chosen = {}

        def search(index):
            if index == len(slots):
                return True
            slot = slots[index]
            for option in slot['options']:
                if option['blocks']:
                    continue
                chosen[(slot['group'], slot['district'])] = option['request']
                if search(index + 1):
                    return True
                chosen.pop((slot['group'], slot['district']), None)
            return False

        return search(0)

    def _serialize_scenario_result(self, scenario, result):
        blockers = []
        for block in result['static_blocks']:
            if block not in blockers:
                blockers.append(block)
        if not result['feasible'] and result['resource_blocked']:
            blockers.append(dict(code='joint_source_capacity',
                                 usage=result['total_usage']))
        return dict(id=scenario['id'], sealed=list(scenario['sealed']),
                    feasible=result['feasible'], assignment=result['assignment'],
                    chosen_usage_kwh=result['chosen_usage'],
                    total_usage_kwh=result['total_usage'], blockers=blockers)

    def _link_commit_blocks(self, window_row, simulated_occupied):
        blocks = []
        for plan, groups in self._confirmed_links(window_row['id']):
            for scenario_id in plan['scenario_ids']:
                scenario = self.link_scenarios[scenario_id]
                result = self._solve_link(window_row, groups, scenario['sealed'],
                                          simulated_occupied)
                if not result['feasible']:
                    blocks.append(dict(code='linked_arrangement_capacity', plan=plan['id'],
                                       scenario=scenario['id'], sealed=list(scenario['sealed']),
                                       resource_blocked=result['resource_blocked'],
                                       total_usage_kwh=result['total_usage']))
        return blocks

    def link_confirm(self, plan):
        plan_row = get(self.link_plans, plan)
        require(not plan_row['cancelled'], 'link_plan_cancelled', plan=plan)
        require(plan_row['status'] == 'draft', 'link_plan_already_confirmed', plan=plan,
                status=plan_row['status'])
        groups = [self.link_groups[gid] for gid in plan_row['group_ids']]
        scenarios = [self.link_scenarios[sid] for sid in plan_row['scenario_ids']]
        require(groups and scenarios, 'link_plan_incomplete',
                groups=len(groups), scenarios=len(scenarios))
        window_row = self._window_action(plan_row['window'])

        def evaluate(group_rows):
            return [(scenario, self._solve_link(window_row, group_rows, scenario['sealed']))
                    for scenario in scenarios]

        full_evaluation = evaluate(groups)
        full_report = [self._serialize_scenario_result(scenario, result)
                       for scenario, result in full_evaluation]
        if all(result['feasible'] for _scenario, result in full_evaluation):
            accepted = groups
            mode = 'all_groups'
            accepted_evaluation = full_evaluation
            rejected = []
        else:
            required = [group for group in groups if group['required']]
            required_evaluation = evaluate(required) if required else []
            required_report = [self._serialize_scenario_result(scenario, result)
                               for scenario, result in required_evaluation]
            if required and all(result['feasible'] for _s, result in required_evaluation):
                accepted = required
                mode = 'required_groups_only'
                accepted_evaluation = required_evaluation
                rejected = [dict(id=group['id'], required=group['required'],
                                 reason='optional_group_without_complete_scenario_basis')
                            for group in groups if not group['required']]
            else:
                raise RuleError('link_confirmation_impossible', dict(
                    plan=plan, window=window_row['id'], mode='none',
                    scenarios=full_report, required_scenarios=required_report))

        accepted_report = [self._serialize_scenario_result(scenario, result)
                           for scenario, result in accepted_evaluation]
        plan_row.update(status='confirmed', confirmed_at=self.at,
                        accepted_group_ids=[group['id'] for group in accepted],
                        confirmation=dict(mode=mode,
                                          accepted=[group['id'] for group in accepted],
                                          rejected=rejected, scenarios=accepted_report))
        for group in accepted:
            group['accepted'] = True
            group['accepted_at'] = self.at
            group['scenario_assignments'] = {
                scenario['id']: result['assignment'].get(group['id'], {})
                for scenario, result in accepted_evaluation}
        return dict(plan=plan, window=window_row['id'], status='confirmed', mode=mode,
                    accepted_groups=[group['id'] for group in accepted], rejected_groups=rejected,
                    scenarios=accepted_report)

    def link_cancel(self, plan):
        plan_row = get(self.link_plans, plan)
        require(not plan_row['cancelled'], 'link_plan_cancelled', plan=plan)
        window_row = self._window_action(plan_row['window'])
        for gid in plan_row['accepted_group_ids']:
            group = self.link_groups[gid]
            for request_id in group['request_ids']:
                request = self.requests[request_id]
                require(request['status'] not in ('running', 'completed'),
                        'link_already_executing', group=gid, request=request_id,
                        status=request['status'])
        plan_row.update(cancelled=True, status='cancelled', cancelled_at=self.at)
        for gid in plan_row['group_ids']:
            self.link_groups[gid]['accepted'] = False
        return plan_row

    def link(self, plan=None, window=None):
        plans = []
        for plan_row in sorted(self.link_plans.values(), key=lambda row: row['id']):
            if plan is not None and plan_row['id'] != plan:
                continue
            if window is not None and plan_row['window'] != window:
                continue
            window_row = self.windows[plan_row['window']]
            groups = []
            for gid in plan_row['group_ids']:
                group = self.link_groups[gid]
                candidates = []
                for request_id in group['request_ids']:
                    request = self.requests[request_id]
                    blocks, _trial = self._operating_blocks(window_row, request['branch'])
                    candidates.append(dict(request=request_id, district=request['district'],
                                           branch=request['branch'], source=request['source'],
                                           heat_kwh=request['heat'], status=request['status'],
                                           blockers=blocks))
                groups.append(dict(id=gid, required=group['required'], accepted=group['accepted'],
                                   minimums=group['minimums'], request_ids=group['request_ids'],
                                   scenario_assignments=group['scenario_assignments'],
                                   candidates=candidates))
            scenarios = [dict(id=self.link_scenarios[sid]['id'],
                              sealed=self.link_scenarios[sid]['sealed'])
                         for sid in plan_row['scenario_ids']]
            plans.append(dict(id=plan_row['id'], window=plan_row['window'],
                              status=plan_row['status'], cancelled=plan_row['cancelled'],
                              created_at=plan_row['created_at'],
                              confirmed_at=plan_row['confirmed_at'],
                              accepted_group_ids=list(plan_row['accepted_group_ids']),
                              confirmation=plan_row['confirmation'], groups=groups,
                              scenarios=scenarios))
        return dict(at=self.at, plans=plans)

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
        owner = self._linked_owner(row['id'])
        if owner is not None:
            raise RuleError('linked_group_dispatch_required',
                            dict(group=owner['group'], plan=owner['plan']))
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

    def _group_timing_blocks(self, window_row):
        blocks = []
        try:
            self._window_action(window_row['id'], executing=True)
        except RuleError as error:
            blocks.append(dict(code=error.args[0], **error.args[1]))
        return blocks

    def group_execute(self, group, readings, routes=None):
        """Commission one accepted linked group atomically.

        ``readings`` maps every district of the group to
        ``{measured, reference}``. ``routes`` optionally pins the chosen
        candidate request per district; otherwise the current inspection
        gates and actual source occupancy are solved jointly for the group.
        Any blocked district rejects the whole group: no delivery record is
        written for any member.
        """
        grow = get(self.link_groups, group)
        plan_row = get(self.link_plans, grow['plan'])
        require(plan_row['status'] == 'confirmed' and not plan_row['cancelled']
                and grow['accepted'], 'link_group_not_accepted', group=group)
        window_row = self.windows[grow['window']]
        minimums = grow['minimums']
        require(isinstance(readings, dict) and bool(readings), 'invalid_group_readings')
        require(set(readings) == set(minimums), 'group_readings_district_mismatch',
                expected=sorted(minimums), received=sorted(readings))
        parsed = {}
        for district, reading in readings.items():
            require(isinstance(reading, dict), 'invalid_group_reading', district=district)
            measured = number(reading.get('measured'), 0)
            reference = name(reading.get('reference'))
            parsed[district] = dict(measured=measured, reference=reference)
        assignment = {}
        if routes is not None:
            require(isinstance(routes, dict) and set(routes) == set(minimums),
                    'group_routes_district_mismatch', expected=sorted(minimums),
                    received=sorted(routes if isinstance(routes, dict) else []))
            for district, request_id in routes.items():
                request_id = name(request_id)
                require(request_id in grow['request_ids'], 'group_route_not_candidate',
                        group=group, district=district, request=request_id)
                request = self.requests[request_id]
                require(request['district'] == district, 'group_route_district_mismatch',
                        request=request_id, district=district)
                assignment[district] = request_id
        else:
            solved = self._solve_link(window_row, [grow], (), self._occupied_requests())
            if solved['feasible'] and grow['id'] in solved['assignment']:
                assignment = solved['assignment'][grow['id']]
            else:
                slots = self._link_slots(window_row, [grow], (), self._occupied_requests())
                assignment = {slot['district']: slot['options'][0]['request']
                              for slot in slots if slot['options']}

        timing_blocks = self._group_timing_blocks(window_row)
        occupied = self._occupied_requests()
        existing_delivery = {}
        for district in minimums:
            done = next((rid for rid in grow['request_ids']
                         if self.requests[rid]['district'] == district
                         and self.requests[rid]['status'] in ('running', 'completed')
                         and 'delivery' in self.requests[rid]), None)
            if done is not None:
                existing_delivery[district] = done

        results = []
        resource_blocks = []
        group_source_usage = {}
        for district in sorted(minimums):
            request_id = assignment[district]
            request = self.requests[request_id]
            measured = parsed[district]['measured']
            reference = parsed[district]['reference']
            blocks = list(timing_blocks)
            gate_blocks, trial = self._operating_blocks(window_row, request['branch'])
            blocks.extend(gate_blocks)
            if existing_delivery:
                blocks.append(dict(code='group_already_delivered',
                                   district=district, request=existing_delivery[district]))
            if measured < minimums[district]:
                blocks.append(dict(code='below_group_minimum', district=district,
                                   minimum_kwh=minimums[district], measured_kwh=measured))
            if not measured:
                blocks.append(dict(code='no_measured_delivery', district=district))
            if measured > request['heat']:
                blocks.append(dict(code='above_commitment', district=district,
                                   limit_kwh=request['heat']))
            if trial and trial['result'] and trial['result']['outcome'] == 'partial':
                limit = trial['result']['limit_kwh']
                if measured > limit:
                    blocks.append(dict(code='above_trial_limit', district=district,
                                       trial=trial['id'], limit_kwh=limit))
            group_source_usage[request['source']] = \
                group_source_usage.get(request['source'], 0) + request['heat']
            results.append(dict(district=district, request=request_id, branch=request['branch'],
                                source=request['source'], commitment_kwh=request['heat'],
                                minimum_kwh=minimums[district], measured_kwh=measured,
                                reference=reference, blockers=blocks))

        baseline_usage = {}
        for item in occupied.values():
            if item['window'] == window_row['id']:
                baseline_usage[item['source']] = baseline_usage.get(item['source'], 0) + item['heat']
        for source, heat in group_source_usage.items():
            capacity = self._source_capacity(source, window_row['start'])
            used = baseline_usage.get(source, 0) + heat
            if used > capacity:
                resource_blocks.append(dict(code='source_capacity', source=source,
                                            capacity_kwh=capacity, occupied_kwh=baseline_usage.get(source, 0),
                                            group_kwh=heat, available_kwh=max(0, capacity - baseline_usage.get(source, 0))))
        for district_result in results:
            request = self.requests[district_result['request']]
            for block in self._option_blocks(window_row, request, (), occupied):
                if block['code'] == 'source_min_off':
                    resource_blocks.append(block)

        blocked = bool(resource_blocks) or any(result['blockers'] for result in results)
        for result in results:
            result['blockers'].extend(resource_blocks)
            request = self.requests[result['request']]
            attempt = dict(at=self.at, measured_kwh=result['measured_kwh'],
                           reference=result['reference'], blockers=result['blockers'], group=group)
            request['attempts'].append(attempt)
            if not blocked:
                request.update(status='running', delivery=attempt)
        if blocked:
            group_blocks = []
            for result in results:
                for block in result['blockers']:
                    if block not in group_blocks:
                        group_blocks.append(block)
            return dict(group=group, plan=grow['plan'], window=window_row['id'], status='blocked',
                        assignment=assignment, readings=results, blockers=group_blocks)
        deliveries = [dict(district=result['district'], request=result['request'],
                           branch=result['branch'], source=result['source'],
                           measured_kwh=result['measured_kwh'], reference=result['reference'])
                      for result in results]
        return dict(group=group, plan=grow['plan'], window=window_row['id'], status='running',
                    assignment=assignment, readings=results, deliveries=deliveries)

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
        reserved = {request_id for _plan, groups in self._confirmed_links(window)
                    for group in groups for request_id in group['request_ids']}
        link_items = self._link_shift_items(snapshot['window'], earlier_unfinalized)
        return open_items(self.at, snapshot, trials=self.trials, permits=self.permits,
                          earlier_unfinalized=earlier_unfinalized,
                          link_items=link_items, reserved_requests=reserved)

    def _link_route_view(self, window_row, group, district, request_id):
        request = self.requests[request_id]
        blocks, trial = self._operating_blocks(window_row, request['branch'])
        permit = next((row for row in self.permits.values()
                       if row['window'] == window_row['id'] and row['branch'] == request['branch']), None)
        trial_view = None
        if trial is not None:
            trial_view = dict(id=trial['id'], branch=trial['branch'], deadline=trial['deadline'],
                              result=trial['result'])
        return dict(district=district, request=request_id, branch=request['branch'],
                    source=request['source'], heat_kwh=request['heat'],
                    minimum_kwh=group['minimums'][district], blockers=blocks,
                    permit=permit, trial=trial_view)

    def _link_delivered_item(self, plan_row, group, window_row, delivered):
        routes = []
        deliveries = []
        for district in sorted(group['minimums']):
            request_id = delivered[district]
            request = self.requests[request_id]
            delivery = request.get('delivery', {})
            routes.append(self._link_route_view(window_row, group, district, request_id))
            deliveries.append(dict(district=district, request=request_id, branch=request['branch'],
                                   source=request['source'], measured_kwh=delivery.get('measured_kwh'),
                                   reference=delivery.get('reference')))
        finalized = window_row['finalized']
        return dict(kind='link_group', id=group['id'], plan=plan_row['id'], window=window_row['id'],
                    record=group, disposition='completed' if finalized else 'running',
                    role=None, next_action=None, required=group['required'],
                    minimums=dict(group['minimums']), assignment=dict(delivered),
                    routes=routes, blockers=[], deliveries=deliveries, compatibility='executed')

    def _link_pending_item(self, plan_row, group, window_row, joint, occupied, earlier_unfinalized):
        timing = []
        if earlier_unfinalized:
            timing.append(dict(code='earlier_windows_unfinalized', windows=earlier_unfinalized))
        if self.at < window_row['start']:
            timing.append(dict(code='window_not_started'))
        expired = window_row['finalized'] or self.at >= window_row['end']
        if expired:
            timing.append(dict(code='window_closed'))

        assignment = None
        compatibility = None
        if not expired:
            if joint is not None and joint['feasible'] and group['id'] in joint['assignment']:
                assignment = joint['assignment'][group['id']]
                compatibility = 'joint'
            else:
                solo = self._solve_link(window_row, [group], (), occupied)
                if solo['feasible'] and group['id'] in solo['assignment']:
                    assignment = solo['assignment'][group['id']]
                    compatibility = 'solo'
                else:
                    joint = solo

        slots = self._link_slots(window_row, [group], (), occupied)
        route_checks = []
        gate_blocks = []
        for slot in slots:
            checks = []
            for option in slot['options']:
                entry = dict(request=option['request'], branch=option['branch'],
                             source=option['source'], heat_kwh=option['heat'],
                             blockers=option['blocks'])
                checks.append(entry)
                for block in option['blocks']:
                    if block not in gate_blocks:
                        gate_blocks.append(block)
            route_checks.append(dict(district=slot['district'], minimum_kwh=slot['minimum'],
                                     options=checks))

        if assignment is not None and not timing:
            disposition = 'crew'
            next_action = 'group_execute'
            blockers = []
            routes = [self._link_route_view(window_row, group, district, request_id)
                      for district, request_id in sorted(assignment.items())]
        elif assignment is not None:
            disposition = 'waiting'
            next_action = None
            blockers = timing
            routes = [self._link_route_view(window_row, group, district, request_id)
                      for district, request_id in sorted(assignment.items())]
        else:
            disposition = 'expired' if expired else 'waiting'
            next_action = None
            blockers = list(timing)
            for block in gate_blocks:
                if block not in blockers:
                    blockers.append(block)
            if not expired and isinstance(joint, dict) and joint.get('resource_blocked'):
                blockers.append(dict(code='all_combinations_exceed_capacity',
                                    total_usage_kwh=joint.get('total_usage')))
            routes = []

        return dict(kind='link_group', id=group['id'], plan=plan_row['id'], window=window_row['id'],
                    record=group, disposition=disposition,
                    role=None if disposition == 'expired' else 'field',
                    next_action=next_action, required=group['required'],
                    minimums=dict(group['minimums']), assignment=assignment or {},
                    compatibility=compatibility, routes=routes, blockers=blockers,
                    route_checks=route_checks, deliveries=[])

    def _link_shift_items(self, window_row, earlier_unfinalized):
        items = []
        occupied = self._occupied_requests()
        for plan_row, groups in self._confirmed_links(window_row['id']):
            pending = []
            delivered = {}
            for group in groups:
                done = {}
                for district in group['minimums']:
                    request_id = next((rid for rid in group['request_ids']
                                       if self.requests[rid]['district'] == district
                                       and self.requests[rid]['status'] in ('running', 'completed')
                                       and 'delivery' in self.requests[rid]), None)
                    done[district] = request_id
                if all(done.values()):
                    delivered[group['id']] = done
                    items.append(self._link_delivered_item(plan_row, group, window_row, done))
                else:
                    pending.append(group)
            joint = self._solve_link(window_row, pending, (), occupied) if pending else None
            for group in pending:
                items.append(self._link_pending_item(plan_row, group, window_row, joint,
                                                     occupied, earlier_unfinalized))
        return items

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
