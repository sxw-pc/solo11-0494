"""Batch window rescheduling for the heat workbench.

A dispatcher submits, in one command, several not-yet-started windows and the
integer-minute start candidates available for each.  This module enumerates
the Cartesian product of those candidates and selects the best assignment
among *all* feasible schedules under one of two principles:

* ``min_changes``  - minimise the number of windows whose start actually
  moves, then the total absolute move in minutes, then the lexicographically
  smallest vector of new starts in the original window order;
* ``min_max_move`` - minimise the largest single-window absolute move, then
  the total absolute move, then the same lexicographic tie-break.

Feasibility mirrors the rules already used by ``State._allocation``:

* every window keeps its duration and the batch keeps its original
  chronological order; the resulting intervals never overlap fixed windows
  left in place or each other;
* the district configuration effective at each *new* start still covers the
  registered demand;
* every existing committed/running/completed request keeps its branch district
  connected to its source under the source version effective at the new
  window start, and the per-window source capacity is respected;
* between every pair of windows that occupy the same source there is enough
  off-time, using the source ``min_off`` from the version effective at the
  later window's *new* start.  Completed occupancies count.

The module is pure logic: it reads a ``State``-like object and raises
:class:`ScheduleError` for input or no-solution problems.  ``workbench``
converts those into its own ``RuleError``.
"""
from itertools import product

MIN_CHANGES = 'min_changes'
MIN_MAX_MOVE = 'min_max_move'

PRINCIPLE_ALIASES = {
    'min_changes': MIN_CHANGES,
    'min-change': MIN_CHANGES,
    'minchanges': MIN_CHANGES,
    'least_changes': MIN_CHANGES,
    'minimum_changes': MIN_CHANGES,
    'fewest_changes': MIN_CHANGES,
    'min_changed_windows': MIN_CHANGES,
    'minimum_changed_windows': MIN_CHANGES,
    'fewest_changed': MIN_CHANGES,
    'changed_windows': MIN_CHANGES,
    'changes': MIN_CHANGES,
    'min_moved': MIN_CHANGES,
    'minimum_moved': MIN_CHANGES,
    'fewest_moved': MIN_CHANGES,
    'least_moved': MIN_CHANGES,
    'min_moves': MIN_CHANGES,
    'fewest_moves': MIN_CHANGES,
    'least_moves': MIN_CHANGES,
    'move_count': MIN_CHANGES,
    'fewest_move_count': MIN_CHANGES,
    'least_disruption': MIN_CHANGES,
    'minimum_disruption': MIN_CHANGES,
    'keep_original': MIN_CHANGES,
    'stay_put': MIN_CHANGES,
    'min_max_move': MIN_MAX_MOVE,
    'min-max-move': MIN_MAX_MOVE,
    'minmax_move': MIN_MAX_MOVE,
    'max_move': MIN_MAX_MOVE,
    'maximum_move': MIN_MAX_MOVE,
    'minimize_max_move': MIN_MAX_MOVE,
    'minimise_max_move': MIN_MAX_MOVE,
    'minimum_max_move': MIN_MAX_MOVE,
    'min_max_displacement': MIN_MAX_MOVE,
    'minimize_max_displacement': MIN_MAX_MOVE,
    'control_max_move': MIN_MAX_MOVE,
    'control_max_displacement': MIN_MAX_MOVE,
    'max_displacement': MIN_MAX_MOVE,
    'smallest_max_move': MIN_MAX_MOVE,
    'smallest_max_shift': MIN_MAX_MOVE,
    'minimax': MIN_MAX_MOVE,
    'balanced': MIN_MAX_MOVE,
    'balance': MIN_MAX_MOVE,
    'control': MIN_MAX_MOVE,
}

PRINCIPLE_KEYS = ('principle', 'policy', 'strategy', 'rule', 'preference',
                  'objective', 'mode', 'criterion')

BATCH_KEYS = ('windows', 'schedule', 'moves', 'reschedule', 'reschedules',
              'items', 'plan', 'changes', 'submissions', 'window_moves')

WINDOW_ID_KEYS = ('id', 'window', 'window_id', 'wid', 'name', 'windowId',
                  'windowid')

START_KEYS = ('starts', 'start_options', 'start_options_list', 'start_times',
              'available_starts', 'available_start_times', 'candidates',
              'candidate_starts', 'options', 'choices', 'possible_starts',
              'new_starts', 'new_start', 'times', 'start_candidates',
              'start', 'from')


class ScheduleError(ValueError):
    """A reschedule input or feasibility failure carrying a rule code."""

    def __init__(self, code, details=None):
        super().__init__(code)
        self.code = code
        self.details = details or {}


def normalize_principle(value):
    """Map a caller-supplied principle label to a canonical code."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ScheduleError('invalid_principle', {'value': value})
    if isinstance(value, str):
        key = value.strip().lower().replace('-', '_').replace(' ', '_')
        if key in PRINCIPLE_ALIASES:
            return PRINCIPLE_ALIASES[key]
        if any(token in value for token in ('少动', '最少改', '少改', '改动窗口', '改动班', '少挪')):
            return MIN_CHANGES
        if any(token in value for token in ('最大移动', '最大挪动', '挪动幅度', '移动幅度',
                                            '控制任何', '最大幅度', '单班最大')):
            return MIN_MAX_MOVE
    raise ScheduleError('invalid_principle', {'value': value})


def _integer_list(value):
    """Coerce an int or a non-empty list of strict ints into a list."""
    if type(value) is int:
        return [value]
    if isinstance(value, list) and value:
        result = []
        for item in value:
            if type(item) is not int:
                raise ScheduleError('invalid_integer', {'value': item})
            result.append(item)
        return result
    raise ScheduleError('invalid_candidate_starts', {'value': value})


def _entry_id(entry):
    for key in WINDOW_ID_KEYS:
        if key in entry and entry[key] is not None:
            identifier = entry[key]
            if not isinstance(identifier, str) or not identifier.strip():
                raise ScheduleError('invalid_identifier', {'value': identifier})
            return identifier
    raise ScheduleError('reschedule_window_id_required', {'entry': entry})


def _entry_starts(entry):
    for key in START_KEYS:
        if key in entry and entry[key] is not None:
            return _integer_list(entry[key])
    raise ScheduleError('reschedule_candidates_required', {'window': _entry_id(entry)})


def _coerce_entry(item):
    if isinstance(item, dict):
        # A plain {window_id: [starts]} mapping is handled by the caller; here
        # we only accept explicit entry objects.
        return (_entry_id(item), _entry_starts(item))
    if isinstance(item, (list, tuple)) and len(item) == 2:
        identifier, starts = item
        if not isinstance(identifier, str) or not identifier.strip():
            raise ScheduleError('invalid_identifier', {'value': identifier})
        return identifier, _integer_list(starts)
    raise ScheduleError('invalid_reschedule_entry', {'entry': item})


def _coerce_batch(value):
    if isinstance(value, dict):
        # Mapping form: {"A": [7, 10], "B": [17, 24]} (scalar ints allowed).
        if value and all(isinstance(key, str) and key.strip()
                         and (type(raw) is int or isinstance(raw, list))
                         for key, raw in value.items()):
            try:
                return [(key, _integer_list(raw)) for key, raw in value.items()]
            except ScheduleError:
                pass
        # Otherwise treat the dict as a single explicit entry.
        return [_coerce_entry(value)]
    if isinstance(value, list):
        return [_coerce_entry(item) for item in value]
    raise ScheduleError('invalid_reschedule_windows', {'value': value})


def extract_submission(data, remembered_principle=None):
    """Normalise the ``reschedule`` data payload.

    Returns ``(principle, raw_batch)`` where ``raw_batch`` is an ordered list
    of ``(window_id, [candidate_start, ...])`` pairs in submission order.
    """
    if not isinstance(data, dict):
        raise ScheduleError('expected_json_object', {})
    principle_value = None
    for key in PRINCIPLE_KEYS:
        if key in data and data[key] is not None:
            principle_value = data[key]
            break
    principle = normalize_principle(principle_value)
    if principle is None:
        principle = normalize_principle(remembered_principle) or MIN_CHANGES

    batch_value = None
    for key in BATCH_KEYS:
        if key in data and data[key] is not None:
            batch_value = data[key]
            break
    if batch_value is None:
        ids = next((data[key] for key in ('window_ids', 'ids', 'window_id_list')
                    if key in data and data[key] is not None), None)
        options = next((data[key] for key in ('start_options', 'candidate_starts',
                                              'starts_by_window', 'start_lists')
                        if key in data and data[key] is not None), None)
        if ids is not None and options is not None:
            if isinstance(options, dict):
                batch_value = [(wid, options[wid]) for wid in ids]
            elif isinstance(options, list) and len(options) == len(ids):
                batch_value = list(zip(ids, options))
    if batch_value is None:
        raise ScheduleError('reschedule_windows_required', {})
    batch = _coerce_batch(batch_value)
    if not batch:
        raise ScheduleError('reschedule_windows_required', {})
    seen = set()
    for wid, starts in batch:
        if wid in seen:
            raise ScheduleError('duplicate_reschedule_window', {'window': wid})
        seen.add(wid)
        if not starts:
            raise ScheduleError('reschedule_candidates_required', {'window': wid})
    return principle, batch


def version_of(history, key, time):
    """Same effective-version lookup as ``workbench.version`` (None if absent)."""
    rows = [item for item in history.get(key, ()) if item['effective'] <= time]
    if not rows:
        return None
    return max(rows, key=lambda item: item['effective'])


def prepare_batch(state, raw_batch):
    """Validate window eligibility and candidates; canonicalise original order."""
    prepared = []
    for wid, options in raw_batch:
        window = state.windows.get(wid)
        if window is None:
            raise ScheduleError('unknown_record', {'id': wid})
        if window.get('finalized') or state.at >= window['end']:
            raise ScheduleError('window_closed', {'window': wid})
        if state.at >= window['start']:
            raise ScheduleError('window_started',
                                {'window': wid, 'at': state.at, 'start': window['start']})
        clean = []
        for start in options:
            if type(start) is not int or start < 0:
                raise ScheduleError('invalid_integer', {'value': start})
            if start < state.at:
                raise ScheduleError('candidate_before_handling',
                                    {'window': wid, 'start': start, 'at': state.at})
            if start not in clean:
                clean.append(start)
        prepared.append((wid, clean))
    # Original window order = chronological order of the registered slots.
    prepared.sort(key=lambda item: (state.windows[item[0]]['start'], item[0]))
    return prepared


def evaluate(state, batch, choice):
    """Return the list of feasibility blockers for one assignment (empty = ok)."""
    windows = state.windows
    batch_ids = [wid for wid, _ in batch]
    batch_set = set(batch_ids)
    intervals = {}
    for wid in batch_ids:
        window = windows[wid]
        start = choice[wid]
        duration = window['end'] - window['start']
        intervals[wid] = (start, start + duration)

    blockers = []

    # Preserve the original relative order of the batch and keep its slots
    # non-overlapping (touching endpoints are allowed, as elsewhere).
    for earlier, later in zip(batch_ids, batch_ids[1:]):
        earlier_end = intervals[earlier][1]
        later_start = intervals[later][0]
        if earlier_end > later_start:
            blockers.append(dict(code='window_order_changed', windows=[earlier, later],
                                 earlier_end=earlier_end, later_start=later_start))

    # The new positions must avoid every window left in place.
    for wid in batch_ids:
        start, end = intervals[wid]
        for other_id, other in windows.items():
            if other_id in batch_set:
                continue
            other_start, other_end = other['start'], other['end']
            if start < other_end and other_start < end:
                blockers.append(dict(code='window_overlap', window=wid, other=other_id,
                                     start=start, end=end,
                                     other_start=other_start, other_end=other_end))

    # District configuration effective at the new start must still support the
    # registered demand (the same invariant enforced when a window is born).
    for wid in batch_ids:
        window = windows[wid]
        start = choice[wid]
        for district, demand in window['demand'].items():
            config = version_of(state.districts, district, start)
            if config is None:
                blockers.append(dict(code='configuration_unavailable', kind='district',
                                     id=district, at=start))
            elif demand < config['critical']:
                blockers.append(dict(code='district_demand_below_critical', district=district,
                                     demand_kwh=demand, critical_kwh=config['critical'], at=start))

    occupied = [request for request in state.requests.values()
                if request['status'] in ('committed', 'running', 'completed')]

    # Original commitments keep their ids, branches and kWh; re-check the
    # source connection and the per-window capacity at the new start.
    for wid in batch_ids:
        start = choice[wid]
        window_requests = [request for request in occupied if request['window'] == wid]
        by_source = {}
        for request in window_requests:
            by_source.setdefault(request['source'], []).append(request)
        for source_id, requests in by_source.items():
            config = version_of(state.sources, source_id, start)
            if config is None:
                blockers.append(dict(code='configuration_unavailable', kind='source',
                                     id=source_id, at=start))
                continue
            for request in requests:
                if request['district'] not in config['districts']:
                    blockers.append(dict(code='source_not_connected', request=request['id'],
                                         source=source_id, district=request['district'], at=start))
            used = sum(request['heat'] for request in requests)
            if used > config['capacity']:
                blockers.append(dict(code='source_capacity', source=source_id, window=wid,
                                      used_kwh=used, capacity_kwh=config['capacity']))

    # Minimum off-time between every pair of occupied windows on one source,
    # evaluated with the version effective at the later new start.  Completed
    # occupancies are part of ``occupied`` and therefore count.
    for source_id in sorted({request['source'] for request in occupied}):
        window_ids = sorted({request['window'] for request in occupied
                              if request['source'] == source_id})

        def interval_of(window_id):
            if window_id in batch_set:
                return intervals[window_id]
            window = windows[window_id]
            return window['start'], window['end']

        for index in range(len(window_ids)):
            for offset in range(index + 1, len(window_ids)):
                first, second = window_ids[index], window_ids[offset]
                first_start, _ = interval_of(first)
                second_start, _ = interval_of(second)
                if first_start <= second_start:
                    earlier_id, later_id = first, second
                    earlier_end = interval_of(first)[1]
                else:
                    earlier_id, later_id = second, first
                    earlier_end = interval_of(second)[1]
                later_start = interval_of(later_id)[0]
                config = version_of(state.sources, source_id, later_start)
                if config is None:
                    blockers.append(dict(code='configuration_unavailable', kind='source',
                                         id=source_id, at=later_start))
                    continue
                min_off = config['min_off']
                gap = later_start - earlier_end
                if gap < min_off:
                    blockers.append(dict(code='source_min_off', source=source_id,
                                         windows=[earlier_id, later_id], minutes=min_off,
                                         gap_minutes=gap, at=later_start))
    return blockers


def score_assignment(principle, old_starts, batch_ids, choice, moves):
    starts = [choice[wid] for wid in batch_ids]
    if principle == MIN_CHANGES:
        return (sum(1 for move in moves if move > 0), sum(moves), starts)
    return (max(moves, default=0), sum(moves), starts)


def solve(state, raw_batch, principle):
    """Return ``(batch, best, feasible_count, combination_count)``.

    Raises :class:`ScheduleError('no_feasible_schedule')` when the whole
    candidate product contains no feasible assignment.
    """
    batch = prepare_batch(state, raw_batch)
    batch_ids = [wid for wid, _ in batch]
    old_starts = {wid: state.windows[wid]['start'] for wid in batch_ids}

    best = None
    feasible_count = 0
    combination_count = 0
    for values in product(*(options for _, options in batch)):
        combination_count += 1
        choice = dict(zip(batch_ids, values))
        if evaluate(state, batch, choice):
            continue
        feasible_count += 1
        moves = [abs(choice[wid] - old_starts[wid]) for wid in batch_ids]
        score = score_assignment(principle, old_starts, batch_ids, choice, moves)
        candidate = dict(choice=choice, moves=moves, score=score)
        if best is None or score < best['score']:
            best = candidate
    if best is None:
        raise ScheduleError('no_feasible_schedule', {
            'principle': principle, 'windows': batch_ids,
            'combinations': combination_count,
        })
    return batch, best, feasible_count, combination_count
