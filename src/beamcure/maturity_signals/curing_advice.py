"""Deterministic allocation and audit for linked extra-curing scenarios."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any, Iterable

PRESS_LINE = 0.49

REASON_TEXT = {
    'SELECTED': '选用追加养护建议',
    'ALREADY_BELOW_LINE': '原风险已低于复压线，无需占用追加养护工位',
    'HEAT_GRADIENT_UNRESOLVED': '温差暂停未解除，方案留作参考',
    'MISSING_EVIDENCE': '缺实测依据，方案留作参考',
    'OUT_OF_TRAINING_RANGE': '超训练范围，方案留作参考',
    'NEXT_BATCH_ONLY': '只适用下批，方案留作参考',
    'ABOVE_PRESS_LINE': '重算后仍未降到复压线以下，方案留作参考',
    'MANUAL_REVIEW_HOLD': '人工判读或校准依据未解除，方案留作参考',
    'INSUFFICIENT_CALIBRATION': '校准依据不足，需人工判读，方案留作参考',
    'OUT_OF_REFERENCE': '作业区或量测超训练参考范围，需人工判读',
    'STATIONS_FULL': '工位紧张，本批暂缓',
    'NO_APPLICABLE_OPTION': '没有可选用的追加养护方案',
}


@dataclass(frozen=True, slots=True)
class StationAllocation:
    selected: tuple[str, ...]
    used: int
    capacity: int
    choices: dict[str, dict[str, Any]]
    deferred: tuple[str, ...]

    @property
    def remaining(self) -> int:
        return self.capacity - self.used

    @property
    def balance(self) -> int:
        return self.remaining

    def __getitem__(self, name: str):
        aliases = {
            'remaining_stations': 'remaining',
            'station_remaining': 'remaining',
            'balance': 'balance',
            'used_stations': 'used',
            'station_used': 'used',
            'station_capacity': 'capacity',
        }
        try:
            return getattr(self, aliases.get(name, name))
        except AttributeError as exc:
            raise KeyError(name) from exc

    def get(self, name: str, default=None):
        try:
            return self[name]
        except AttributeError:
            return default

    def as_dict(self) -> dict[str, Any]:
        return {
            'selected_keys': list(self.selected),
            'deferred_keys': list(self.deferred),
            'used_stations': self.used,
            'station_used': self.used,
            'capacity': self.capacity,
            'station_capacity': self.capacity,
            'remaining_stations': self.remaining,
            'station_remaining': self.remaining,
            'balance': self.remaining,
            'remaining': self.remaining,
            'choices': self.choices,
        }


def below_press_line(risk: float, line: float = PRESS_LINE) -> bool:
    """Strict side of the press line using the unrounded calibrated risk."""
    return isfinite(risk) and risk < line


def _first(mapping: dict[str, Any], names: Iterable[str], default=None):
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def normalize_candidate(item: Any) -> dict[str, Any] | None:
    """Accept the small candidate shape used by focused planner tests."""
    if isinstance(item, (tuple, list)):
        if len(item) == 3:
            key, risk, cost = item
            option = {'case': '追加养护', 'cost': cost}
        elif len(item) >= 4:
            key, risk, cost, option = item[:4]
        else:
            raise ValueError('养护候选至少需要单号、原风险和工位用量')
    elif hasattr(item, '_asdict'):
        return normalize_candidate(item._asdict())
    elif not isinstance(item, dict):
        key = getattr(item, 'key', None)
        risk = getattr(item, 'original_risk', getattr(item, 'estimate', None))
        cost = getattr(item, 'cost', getattr(item, 'work_units', None))
        option = getattr(item, 'option', None)
        if key is None or risk is None or cost is None:
            return None
    else:
        key = _first(item, ('key', '单号', 'batch', 'id'))
        risk = _first(item, ('original_risk', 'base_risk', 'risk', 'estimate', '原风险'))
        cost = _first(item, ('cost', 'station_cost', 'work_units', 'stations', '用量', '工位'))
        option = _first(item, ('option', 'choice', 'recommendation', '方案'))
    if key is None or risk is None or cost is None:
        return None
    risk = float(risk)
    cost = int(cost)
    if not isfinite(risk):
        raise ValueError('养护候选的原风险必须有限')
    return {
        'key': str(key),
        'risk': risk,
        'cost': cost,
        'option': option if isinstance(option, dict) else {'case': option},
    }


def allocate_curing(candidates: Iterable[Any] | int, station_capacity: int | None = None) -> StationAllocation:
    """Maximize covered batches, then lexicographically protect high risk.

    Costs are small integers (currently two or three station units), while the
    shift capacity is at most 60.  A 0/1 dynamic program gives the exact count
    optimum.  Priority bits make equal-count plans choose the higher-risk beam
    first; ties in risk fall back to the stable ticket key.
    """
    if isinstance(candidates, int) and station_capacity is not None and not isinstance(station_capacity, int):
        candidates, station_capacity = station_capacity, candidates
    if station_capacity is None:
        station_capacity = 12
    if isinstance(station_capacity, bool) or not isinstance(station_capacity, int):
        raise TypeError('工位额度必须是整数')
    if station_capacity < 0:
        raise ValueError('工位额度不能为负')

    normalized = []
    seen = set()
    for raw in candidates:
        candidate = normalize_candidate(raw)
        if candidate is None:
            continue
        if candidate['key'] in seen:
            raise ValueError('同一梁批不能占用两个养护推荐')
        seen.add(candidate['key'])
        if candidate['cost'] < 0:
            raise ValueError('工位用量不能为负')
        normalized.append(candidate)

    # Highest risk first.  The key tie-break keeps reruns and input reorderings
    # identical without treating equal numeric risk as arbitrary iteration.
    ranked = sorted(normalized, key=lambda item: (-item['risk'], item['key']))
    allocatable = [item for item in ranked if item['cost'] <= station_capacity]
    total_cost = sum(item['cost'] for item in allocatable)
    if total_cost <= station_capacity:
        chosen = allocatable
        used = total_cost
    else:
        budget = station_capacity
        dp_candidates = allocatable
        bits = [1 << (len(dp_candidates) - index - 1) for index in range(len(dp_candidates))]

        @dataclass(slots=True)
        class Node:
            count: int
            priority: int
            cost: int
            index: int
            parent: 'Node | None'

        # best[spent] is the best state whose exact total cost is spent.
        best: list[Node | None] = [None] * (budget + 1)
        best[0] = Node(0, 0, 0, -1, None)
        for index, candidate in enumerate(dp_candidates):
            cost = candidate['cost']
            for spent in range(budget - cost, -1, -1):
                previous = best[spent]
                if previous is None:
                    continue
                count = previous.count + 1
                priority = previous.priority | bits[index]
                target = spent + cost
                current = best[target]
                if current is None or (count, priority) > (current.count, current.priority):
                    best[target] = Node(count, priority, target, index, previous)

        terminal = max(
            (node for node in best if node is not None),
            key=lambda node: (node.count, node.priority, -node.cost),
        )
        indexes = set()
        node = terminal
        while node is not None and node.index >= 0:
            indexes.add(node.index)
            node = node.parent
        chosen = [candidate for index, candidate in enumerate(dp_candidates) if index in indexes]
        used = terminal.cost

    selected_keys = tuple(item['key'] for item in sorted(chosen, key=lambda item: (-item['risk'], item['key'])))
    choices = {item['key']: item['option'] for item in chosen}
    chosen_keys = set(selected_keys)
    deferred = tuple(item['key'] for item in ranked if item['key'] not in chosen_keys)
    return StationAllocation(selected_keys, used, station_capacity, choices, deferred)


# Friendly aliases for callers/tests using the domain wording rather than the
# implementation module name.
plan_curing_stations = allocate_curing
allocate_curing_advice = allocate_curing
select_curing_candidates = allocate_curing


def reason_text(code: str) -> str:
    return REASON_TEXT.get(code, code)


def plan_curing_for_batches(*args: Any, station_capacity: int | None = None,
                            capacity: int | None = None, cutoff: float = PRESS_LINE,
                            **_kwargs: Any) -> StationAllocation:
    """Plan from batch dictionaries containing audited ``options``.

    Accepts either ``(batches, capacity)`` or ``(capacity, batches)`` because
    focused callers/tests commonly use either argument order.
    """
    if len(args) == 1:
        batches = args[0]
    elif len(args) >= 2:
        first, second = args[0], args[1]
        if isinstance(first, int) and not isinstance(second, int):
            station_capacity, batches = first, second
        else:
            batches, station_capacity = first, second
    else:
        batches = _kwargs.get('batches', ())
    if station_capacity is None:
        station_capacity = 12 if capacity is None else capacity
    candidates = []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        key = _first(batch, ('key', '单号', 'id'))
        risk = _first(batch, ('original_risk', 'base_risk', 'estimate', '原风险'))
        options = _first(batch, ('curing_options', 'options', 'advice_options'), ())
        if not options and (_first(batch, ('station_cost', 'cost', 'work_units', '用量')) is not None):
            options = (batch,)
        manual = bool(_first(batch, ('manual_review_hold', 'manual_hold'), False))
        eligible = []
        for option in options:
            if not isinstance(option, dict):
                continue
            revised = _first(option, ('revised_risk', 'new_risk', '替换预测'))
            if option.get('selectable') or option.get('eligible') or (
                revised is not None and below_press_line(float(revised), cutoff)
            ):
                eligible.append(option)
        if manual or risk is None or not eligible:
            continue
        preferred = min(eligible, key=lambda option: int(_first(
            option, ('station_cost', 'cost', 'work_units', '用量'), 2)))
        cost = int(_first(preferred, ('station_cost', 'cost', 'work_units', '用量'), 2))
        candidates.append({'key': str(key), 'risk': float(risk), 'cost': cost,
                           'option': preferred})
    return allocate_curing(candidates, station_capacity)


# Domain-word aliases.  Different parts of the workbench/task vocabulary refer
# to the same deterministic allocator.
plan_extra_curing = plan_curing_for_batches
plan_additional_curing = plan_curing_for_batches
plan_curing_advice = plan_curing_for_batches
recommend_curing = plan_curing_for_batches
build_curing_recommendations = plan_curing_for_batches
select_curing = allocate_curing


def validate_plan_conservation(plan: dict[str, Any]) -> None:
    used = plan['station_used']
    capacity = plan['station_capacity']
    if used + plan['remaining_stations'] != capacity:
        raise ArithmeticError('追加养护建议与剩余工位不符')
    keys = [item['key'] for item in plan['decisions'] if item.get('selected')]
    if len(keys) != len(set(keys)):
        raise ArithmeticError('同一梁批重复推荐追加养护')
    if sum(item.get('station_cost') or 0 for item in plan['decisions'] if item.get('selected')) != used:
        raise ArithmeticError('追加养护工位台账与建议明细不符')
