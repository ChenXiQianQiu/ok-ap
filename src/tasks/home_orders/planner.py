"""Allocate inventory to whole orders, then assign immediately producible batches to buildings."""

from collections import Counter, defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class Recipe:
    ingredients: tuple[tuple[str, int], ...]
    buildings: tuple[str, ...]


@dataclass(frozen=True)
class Batch:
    building: str
    item: str
    quantity: int


def plan_orders(orders, stock, recipes, *, missing_recipes=None):
    """Consume a private copy per order. A failed branch releases every reservation."""
    best_orders, best_jobs = [], Counter()
    best_score = (-1, -1)

    def reserve(item, quantity, remaining, jobs, ancestors):
        used = min(quantity, remaining[item])
        remaining[item] -= used
        missing = quantity - used
        if not missing:
            return True
        recipe = recipes.get(item)
        if not recipe and missing_recipes is not None:
            missing_recipes.add(item)
        if item in ancestors or not recipe or not recipe.buildings or not recipe.ingredients:
            return False
        for material, cost in recipe.ingredients:
            if not reserve(material, missing * cost, remaining, jobs, ancestors | {item}):
                return False
        jobs[item] += missing
        return True

    def choose(index, available, production, accepted):
        nonlocal best_orders, best_jobs, best_score
        if len(accepted) + len(orders) - index < best_score[0]:
            return
        if index == len(orders):
            stations = {b for item in production for b in recipes[item].buildings}
            parallel = len(allocate_buildings(production, stock, recipes, stations))
            score = (len(accepted), parallel)
            if score > best_score:
                best_score, best_orders, best_jobs = score, accepted, production
            return
        order, item, quantity = orders[index]
        remaining = available.copy()
        jobs = production.copy()
        if quantity > 0 and reserve(item, quantity, remaining, jobs, set()):
            choose(index + 1, remaining, jobs, [*accepted, order])
        choose(index + 1, available, production, accepted)

    # A board has at most fifteen cards. Prefer more deliverable orders, then more
    # working buildings. Equal plans retain the game's display order.
    choose(0, Counter(stock), Counter(), [])
    return best_orders, best_jobs


def allocate_buildings(production, stock, recipes, idle):
    """Reserve inputs for one batch per idle building, sharing interchangeable producers."""
    materials = Counter(stock)
    unassigned = Counter(production)
    quantities = Counter()
    assignments = {}
    inputs_by_item = {}
    for item in production:
        costs = Counter()
        for material, cost in recipes[item].ingredients:
            costs[material] += cost
        inputs_by_item[item] = costs

    def can_start(item):
        return unassigned[item] > 0 and all(materials[m] >= cost for m, cost in inputs_by_item[item].items())

    def allocate(building, item, count):
        unassigned[item] -= count
        quantities[building] += count
        for material, cost in inputs_by_item[item].items():
            materials[material] -= count * cost

    # Give buildings with fewer choices first pick. Seed one unit before distributing
    # the rest, so a flexible producer cannot monopolize another building's inputs.
    free = set(idle)
    while free:
        choices = {b: [i for i in production if b in recipes[i].buildings and can_start(i)] for b in free}
        eligible = [b for b in free if choices[b]]
        if not eligible:
            break
        building = min(eligible, key=lambda b: (len(choices[b]), b))
        item = min(
            choices[building],
            key=lambda i: (
                sum(i in choices[b] for b in free),
                i in assignments.values(),
                -unassigned[i],
                i,
            ),
        )
        free.remove(building)
        assignments[building] = item
        allocate(building, item, 1)

    producers = defaultdict(list)
    for building, item in assignments.items():
        producers[item].append(building)
    for item, buildings in producers.items():
        inputs = inputs_by_item[item].items()
        extra = min(unassigned[item], *(materials[m] // cost for m, cost in inputs))
        # Keep intermediate goods flowing to the next buildings, even while their
        # current batches are running. Once their needs are covered, lift the cap.
        consumers = [
            (count, inputs_by_item[product][item], len(recipes[product].buildings))
            for product, count in production.items()
            if count > 0 and item in inputs_by_item[product]
        ]
        shortfall = sum(count * cost for count, cost, _ in consumers) - stock.get(item, 0)
        if shortfall > 0:
            tranche = sum(min(count, 2 * stations) * cost for count, cost, stations in consumers)
            extra = min(extra, max(0, min(shortfall, tranche) - len(buildings)))
        each, remainder = divmod(extra, len(buildings))
        for index, building in enumerate(buildings):
            allocate(building, item, each + (index < remainder))
    return [Batch(building, item, quantities[building]) for building, item in assignments.items()]
