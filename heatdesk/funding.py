"""Eligibility and allocation of dedicated supplement funds.

A fund has an integer kWh cap and a set of registered households.  Households
are addressed as ``(account, household)`` pairs so that the same household in
two accounts is tracked separately.  Promise acceptance checks whether *all*
outstanding promises can be covered at the same time (a max-flow feasibility
test, i.e. Hall's condition in capacity form).  Payouts choose the exact fund
units with a min-cost flow: earlier funds in ``order`` are preferred for the
paying household, but only subject to the whole outstanding book still being
coverable.  That is what lets a payout step aside from a fund that is needed by
another household's promise.
"""
from collections import deque

SOURCE = ('source',)
SINK = ('sink',)
INFINITE = 1 << 60


class Network:
    def __init__(self):
        self.adjacency = {}

    def add(self, left, right, capacity, cost=0):
        if capacity <= 0:
            return
        self.adjacency.setdefault(left, [])
        self.adjacency.setdefault(right, [])
        forward = [right, capacity, cost, len(self.adjacency[right]), capacity]
        backward = [left, 0, -cost, len(self.adjacency[left]), 0]
        self.adjacency[left].append(forward)
        self.adjacency[right].append(backward)

    def send(self, source, sink, limit):
        total = 0
        while total < limit:
            distance = {source: 0}
            previous = {}
            queue = deque([source])
            queued = {source}
            while queue:
                node = queue.popleft()
                queued.discard(node)
                base = distance[node]
                for index, edge in enumerate(self.adjacency.get(node, ())):
                    target, capacity, cost, _, _ = edge
                    if capacity <= 0:
                        continue
                    candidate = base + cost
                    if candidate < distance.get(target, INFINITE):
                        distance[target] = candidate
                        previous[target] = (node, index)
                        if target not in queued:
                            queued.add(target)
                            queue.append(target)
            if sink not in distance:
                break
            pushed = limit - total
            node = sink
            while node != source:
                parent, index = previous[node]
                pushed = min(pushed, self.adjacency[parent][index][1])
                node = parent
            node = sink
            while node != source:
                parent, index = previous[node]
                edge = self.adjacency[parent][index]
                edge[1] -= pushed
                self.adjacency[node][edge[3]][1] += pushed
                node = parent
            total += pushed
        return total

    def flow(self, left, right):
        return sum(edge[4] - edge[1] for edge in self.adjacency.get(left, ())
                   if edge[0] == right and edge[4] > 0)


def _network(demand, capacity, eligible, *, weighted=None, weights=None):
    network = Network()
    for fund in sorted(capacity):
        network.add(SOURCE, ('fund', fund), capacity[fund])
    for node in sorted(demand):
        amount = demand[node]
        if amount <= 0:
            continue
        target = ('need',) + tuple(node)
        network.add(target, SINK, amount)
        for fund in sorted(capacity):
            if node not in eligible.get(fund, ()):
                continue
            cost = weights.get(fund, 0) if weighted is not None and node == weighted else 0
            network.add(('fund', fund), target, amount, cost)
    return network


def feasible(demand, capacity, eligible):
    """True when every household's outstanding promise can be covered at once."""
    total = sum(amount for amount in demand.values() if amount > 0)
    if total == 0:
        return True
    network = _network(demand, capacity, eligible)
    return network.send(SOURCE, SINK, total) == total


def choose_funds(demand, capacity, eligible, node, heat, order):
    """Pick fund units for one payout while keeping the whole book coverable.

    ``order`` lists fund identifiers from most to least preferred.  The result
    is a list of ``{id, heat_kwh}`` records summing to ``heat``, or ``None`` when
    no complete arrangement exists.
    """
    if heat <= 0:
        return []
    total = sum(amount for amount in demand.values() if amount > 0)
    if total <= 0:
        return None
    weights = {fund: index for index, fund in enumerate(order)}
    network = _network(demand, capacity, eligible, weighted=node, weights=weights)
    if network.send(SOURCE, SINK, total) != total:
        return None
    target = ('need',) + tuple(node)
    inflow = {fund: network.flow(('fund', fund), target) for fund in order}
    plan = []
    remaining = heat
    for fund in order:
        take = min(remaining, inflow.get(fund, 0))
        if take > 0:
            plan.append(dict(id=fund, heat_kwh=take))
            remaining -= take
        if remaining == 0:
            break
    if remaining:
        return None
    return plan
