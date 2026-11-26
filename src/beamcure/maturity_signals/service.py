from dataclasses import replace
from hashlib import sha256
from math import fsum, sqrt, isfinite
from statistics import median, quantiles

from .measurement_bands import evaluate_shift
from .contracts import PreparedRuns, FeatureState, FeatureVector, FEATURE_KEYS, RAW_KEYS
from .curing_advice import PRESS_LINE, below_press_line, reason_text
from .joint import JOINT_SPECS


def spread(samples):
    refs = sorted(samples)
    if len(refs) < 5:
        center=fsum(refs)/len(refs)
        width=sqrt(fsum((value-center)**2 for value in refs)/len(refs)) or 1.
        return center,width
    q1,_,q3=quantiles(refs,n=4,method='inclusive')
    return median(refs),max(1e-8,(q3-q1)/1.349) if q3>q1 else 1.


def derive(values):
    cure_min, chamber_c, binder_kg, water_pct, probe_gap, age_hours = values
    heat_degree = cure_min * max(0,chamber_c - 15) / 600
    water_load = water_pct / binder_kg
    gap_rate = probe_gap / age_hours
    bound_water = binder_kg * (1-water_pct/100)
    maturity_age = age_hours * chamber_c / 100
    return heat_degree, water_load, gap_rate, bound_water, maturity_age


def fill_contract(items):
    defaults = {}
    for name in RAW_KEYS:
        reads = [getattr(row,name) for row in items]
        measured = [reading for reading in reads if reading is not None]
        if not measured:
            raise ValueError(f'{name} 没有可用检测值')
        defaults[name] = median(measured)
    return defaults


def layer_digits(row, reference):
    lookup=tuple(getattr(row,name) for name in RAW_KEYS)
    unknown=tuple(RAW_KEYS[index] for index,value in enumerate(lookup) if value is None)
    values=tuple(reference[index] if current is None else current for index,current in enumerate(lookup))
    return values,unknown


def fit_features(training):
    snapshots=sorted(training,key=lambda sample:(sample.day,sample.received,sample.key))
    default_map=fill_contract(snapshots)
    keys=tuple(default_map[name] for name in RAW_KEYS)
    computed=tuple(derive(layer_digits(note,keys)[0]) for note in snapshots)
    bounds=tuple((min(column),max(column),spread(column)) for column in zip(*computed,strict=True))
    descriptions=(keys,FEATURE_KEYS,bounds,tuple(rec.signature() for rec in snapshots))
    stamp=sha256(repr(descriptions).encode()).hexdigest()[-16:]
    return FeatureState(keys,tuple(band[2][0] for band in bounds),tuple(band[2][1] for band in bounds),
                        tuple(band[0] for band in bounds),tuple(band[1] for band in bounds),stamp)


def numeric_fields(values, reference):
    actual=derive(values)
    data=[]
    warnings=[]
    for position,name in enumerate(FEATURE_KEYS):
        reading=actual[position]
        center=reference.offsets[position]
        ratio=reference.scales[position]
        scale=(reading-center)/ratio
        if not isfinite(scale):
            raise ValueError('分位规范值无效')
        data.append(scale)
        if reading < reference.floor[position]-.7*ratio or reading > reference.ceil[position]+.7*ratio:
            warnings.append(name)
    return tuple(data),actual,tuple(warnings)


def transform(measurement, reference):
    actual, lost=layer_digits(measurement,reference.fill)
    vector, physical, warnings=numeric_fields(actual,reference)
    return FeatureVector(measurement.key,measurement.cohort,measurement.day,vector,physical,lost,warnings,
                         measurement.outcome,measurement.observed,actual)


def transform_all(observations, reference):
    current=[transform(sample,reference) for sample in observations]
    return tuple(current)


def transform_windows(windows, reference):
    return PreparedRuns(*(transform_all(records, reference) for _, records in windows.partitions()))


def feature_evidence(reference):
    return [{'特征': name,'中心':round(center,3),'尺度':round(scale,3),'训练最小':round(low,3),'训练最大':round(high,3)}
            for name,center,scale,low,high in zip(FEATURE_KEYS,reference.offsets,reference.scales,reference.floor,reference.ceil,strict=True)]


def render_interventions(vector, reference, score):
    from .interventions import propose_retest_press

    records = []
    estimate = score(vector)
    for adjustment in propose_retest_press(vector.input_values, vector.missing):
        position=RAW_KEYS.index(adjustment.field)
        modified=tuple(adjustment.after if position==slot else part for slot,part in enumerate(vector.input_values))
        values, factors, flags = numeric_fields(modified,reference)
        alternative=replace(vector,values=values,factors=factors,input_values=modified,excursions=flags)
        revised=score(alternative)
        records.append({**adjustment.evidence(),'原预测':round(estimate,4),'替换预测':round(revised,4),
                        '预测变化':round(revised-estimate,4),'超训练域':bool(flags)})
    return records


def business_factors(vector):
    from .interventions import measure_maturity_signals

    return measure_maturity_signals(vector.input_values).explain()


def measure_review(features):
    return evaluate_shift(features.train, features.live)


def render_joint_experiments(vector, reference, score):
    from .joint import options

    raw = vector.input_values
    base = score(vector)
    replies=[]
    for action in options(raw,vector.missing):
        adjusted = tuple(action.changes[key][1] if key in action.changes else value for key,value in zip(RAW_KEYS,raw,strict=True))
        normalized, measured, signals=numeric_fields(adjusted,reference)
        scenario=replace(vector,values=normalized,input_values=adjusted,factors=measured,excursions=signals)
        replies.append(action.evidence(base,score(scenario),signals))
    return replies


def evaluate_curing_options(vector, reference, score, cutoff=PRESS_LINE):
    """Score every linked action without discarding audit reasons.

    The risk values returned here are unrounded.  Rounded evidence is useful
    for display but must never decide whether a scenario is strictly below the
    press line.
    """
    raw = vector.input_values
    base = float(score(vector))
    reviews = []
    for spec in JOINT_SPECS:
        missing_required = tuple(name for name in spec['required'] if name in vector.missing)
        common = {
            'key': spec['key'], 'case': spec['case'], 'cost': spec['work_units'],
            'station_cost': spec['work_units'], 'next_batch_only': spec['next_batch'],
            'original_risk': base, 'base_risk': base,
            'original_risk_display': round(base, 4),
        }
        if missing_required:
            codes = ('MISSING_EVIDENCE',)
            reviews.append({
                **common, 'available': False, 'applicable': False, 'selectable': False,
                'reference_only': True, 'missing_fields': list(missing_required),
                'reason_codes': list(codes), 'reasons': [reason_text(code) for code in codes],
                'reason': reason_text(codes[0]), 'revised_risk': None,
                'revised_risk_display': None, 'below_press_line': False,
                'heat_gradient_hold': None, 'out_of_training_range': False,
            })
            continue

        action = spec['build'](raw, frozenset(vector.missing))
        if action is None:
            reviews.append({
                **common, 'available': False, 'applicable': False, 'selectable': False,
                'reference_only': False, 'missing_fields': [],
                'reason_codes': ['NOT_APPLICABLE'], 'reasons': [reason_text('NO_APPLICABLE_OPTION')],
                'reason': '当前量测不满足该推演条件', 'revised_risk': None,
                'revised_risk_display': None, 'below_press_line': False,
                'heat_gradient_hold': None, 'out_of_training_range': False,
            })
            continue

        adjusted = tuple(action.changes[key][1] if key in action.changes else value
                        for key, value in zip(RAW_KEYS, raw, strict=True))
        normalized, measured, flags = numeric_fields(adjusted, reference)
        scenario = replace(vector, values=normalized, input_values=adjusted,
                           factors=measured, excursions=flags)
        revised = float(score(scenario))
        codes = []
        if spec['next_batch'] or '下一批' in action.notes:
            codes.append('NEXT_BATCH_ONLY')
        if flags:
            codes.extend(('OUT_OF_TRAINING_RANGE', 'OUT_OF_REFERENCE'))
        rule_missing = tuple(name for name in ('chamber_c', 'probe_gap') if name in vector.missing)
        if rule_missing:
            codes.append('MISSING_EVIDENCE')
        heat_hold = False
        if not rule_missing:
            from ..retest_press.service import signals as press_signals

            heat_hold = any(item.rule_id == 'HEAT_GRADIENT' and item.hard
                            for item in press_signals(adjusted, revised, ()))
            if heat_hold:
                codes.extend(('HEAT_GRADIENT_UNRESOLVED', 'HEAT_GRADIENT'))
        passes_line = below_press_line(revised, cutoff)
        if not passes_line:
            codes.append('ABOVE_PRESS_LINE')
        selectable = not codes
        if not selectable and not any(code == 'ABOVE_PRESS_LINE' for code in codes):
            reference_only = True
        elif not selectable:
            reference_only = True
        else:
            reference_only = False
        primary = codes[0] if codes else 'SELECTED'
        evidence = action.evidence(base, revised, flags)
        reviews.append({
            **common, 'cost': action.work_units, 'station_cost': action.work_units,
            'available': True, 'applicable': True, 'selectable': selectable,
            'eligible': selectable, 'reference_only': reference_only,
            'missing_fields': list(rule_missing), 'reason_codes': codes,
            'reasons': [reason_text(code) for code in codes], 'reason': reason_text(primary),
            'primary_reason': primary, 'revised_risk': revised,
            'new_risk': revised, 'revised_risk_display': round(revised, 4),
            'below_press_line': passes_line, 'heat_gradient_hold': heat_hold,
            'heat_hold_resolved': not heat_hold,
            'out_of_training_range': bool(flags), 'training_flags': list(flags),
            'evidence': evidence,
        })
    return reviews
