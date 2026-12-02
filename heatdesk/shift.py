"""Open work derived from a replayed field snapshot."""


def _evidence_task(kind, record, evidence, **context):
    pending = any(item['review'] is None for item in evidence)
    return dict(kind=kind, id=record['id'], record=record, evidence=evidence,
                disposition='waiting' if pending else 'crew',
                role='meter' if pending else 'field',
                next_action='review' if pending else 'evidence', **context)


def open_items(at, snapshot, *, trials, permits, earlier_unfinalized,
               link_items=(), reserved_requests=()):
    window = snapshot['window']
    gate_map = snapshot['branch_blockers']
    reserved = set(reserved_requests)
    items = list(link_items)
    evidence_by_target = {}
    for evidence in snapshot['evidence']:
        evidence_by_target.setdefault((evidence['kind'], evidence['target']), []).append(evidence)

    def evidence_for(kind, identifier):
        return sorted(evidence_by_target.get((kind, identifier), ()),
                      key=lambda row: (row['submitted_at'], row['id']))

    affected = {}
    for branch, blockers in sorted(gate_map.items()):
        for block in blockers:
            for kind in ('hold', 'trial'):
                if kind in block:
                    affected.setdefault((kind, block[kind]), set()).add(branch)

    for hold in snapshot['holds']:
        if not hold['released']:
            identifier = hold['id']
            items.append(_evidence_task('hold', hold, evidence_for('hold', identifier),
                                        affected_branches=sorted(affected.get(('hold', identifier), ()))))

    trial_ids = {row['id'] for row in snapshot['trials']}
    trial_ids.update(identifier for kind, identifier in affected if kind == 'trial')
    for identifier in trial_ids:
        trial = trials[identifier]
        if trial['result'] is None:
            items.append(_evidence_task('trial_review', trial, evidence_for('trial', identifier),
                                        permit=permits[trial['permit']], overdue=at >= trial['deadline'],
                                        affected_branches=sorted(affected.get(('trial', identifier), ()))))

    for request in snapshot['requests']:
        if request['status'] not in ('committed', 'unfulfilled'):
            continue
        if request['id'] in reserved:
            # Linked groups dispatch as whole groups via link_group items;
            # a single commitment must never be dispatched on its own.
            continue
        branch = request['branch']
        blockers = list(gate_map[branch])
        if earlier_unfinalized:
            blockers.append(dict(code='earlier_windows_unfinalized', windows=earlier_unfinalized))
        if at < window['start']:
            blockers.append(dict(code='window_not_started'))
        expired = window['finalized'] or at >= window['end']
        if expired:
            blockers.append(dict(code='window_closed'))
        disposition = 'expired' if expired else ('waiting' if blockers else 'crew')
        trial_ids = {block['trial'] for block in blockers if 'trial' in block}
        current_trial = next((row for row in snapshot['trials'] if row['branch'] == branch), None)
        if current_trial is not None:
            trial_ids.add(current_trial['id'])
        items.append(dict(kind='commitment', id=request['id'], record=request,
                          blockers=blockers, disposition=disposition,
                          role=None if expired else 'field',
                          next_action='execute' if disposition == 'crew' else None,
                          permit=next((row for row in snapshot['permits'] if row['branch'] == branch), None),
                          trials=[dict(record=trials[key], evidence=evidence_for('trial', key))
                                  for key in sorted(trial_ids)]))

    if not window['finalized']:
        ready = at >= window['end'] and not earlier_unfinalized
        items.append(dict(kind='finalize', id=window['id'], role='dispatch', disposition='waiting',
                          next_action='finalize' if ready else None,
                          eligible_at=window['end'], earlier_unfinalized=earlier_unfinalized,
                          deliveries=[dict(request=row['id'], **row['delivery'])
                                      for row in sorted(snapshot['requests'], key=lambda row: row['id'])
                                      if 'delivery' in row]))

    return dict(at=at, window=window, items=sorted(items, key=lambda row: (row['kind'], row['id'])))
