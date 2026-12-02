"""Meter-confirmed household delivery handoff from replayed ledger records."""


def delivery_table(at, district, start, end, meter_snapshot):
    rows = []
    accounts = []
    for account in sorted(meter_snapshot['accounts'], key=lambda row: (row['start'], row['end'], row['id'])):
        revision = account['revisions'][-1]
        confirmed = revision if revision['kind'] in ('estimate_review', 'metered') else None
        disputes = [item for item in account['disputes'] if item['resolution'] is None]
        accounts.append(dict(id=account['id'], start=account['start'], end=account['end'],
                             status=account['status'], confirmed_revision=confirmed,
                             revisions=account['revisions'], disputes=account['disputes']))
        revisions = {item['number']: item for item in account['revisions']}
        for household, balance in sorted(account['balances'].items()):
            promises = [item for item in account['promises'] if item['household'] == household]
            receipts = [dict(item, revision_record=revisions[item['revision']])
                        for item in account['receipts'] if item['household'] == household]
            receipts.sort(key=lambda item: (item['at'], item['id']))
            outstanding = max(0, balance['promised_kwh'] - balance['paid_kwh'])
            blockers = []
            if confirmed is None:
                blockers.append('meter_confirmation_missing')
            if disputes:
                blockers.append('dispute_pending')
            if not promises:
                blockers.append('promise_missing')
            elif not outstanding:
                blockers.append('promise_fulfilled')
            if confirmed is not None and not balance['balance_kwh']:
                blockers.append('confirmed_balance_exhausted')
            rows.append(dict(account=account['id'], household=household,
                             confirmed_entitlement_kwh=balance['entitlement_kwh'] if confirmed else None,
                             confirmed_balance_kwh=balance['balance_kwh'] if confirmed else None,
                             excess_paid_kwh=balance['excess_paid_kwh'] if confirmed else None,
                             promised_kwh=balance['promised_kwh'], paid_kwh=balance['paid_kwh'],
                             outstanding_promised_kwh=outstanding,
                             deliverable_kwh=0 if blockers else balance['claimable_kwh'],
                             blockers=blockers, promises=promises, receipts=receipts))
    return dict(at=at, district=district, start=start, end=end, accounts=accounts, rows=rows,
                status='available' if accounts else 'no_account',
                windows=meter_snapshot['windows'])
