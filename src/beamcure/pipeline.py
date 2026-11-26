from dataclasses import replace
import json
from pathlib import Path

from .beam_register import service as intake_service
from .curing_windows import service as cohort_service
from .maturity_signals import service as feature_service
from .strength_classifier import service as model_service
from .cube_validation import service as calibration_service
from .recipe_shift import service as monitor_service
from .retest_press import service as dispatch_service
from .retest_press.contracts import RISK_CUTOFF
from .casting_release import service as audit_service
from .curing_windows import contracts as window_contract
from .maturity_signals.curing_advice import allocate_curing, reason_text, validate_plan_conservation

PRESET = Path(__file__).resolve().parents[2] / 'sample_data' / 'beam_register_sample.json'
MODULES = (('beam_register', '梁批登记'),
 ('curing_windows', '养护分窗'),
 ('maturity_signals', '成熟度特征'),
 ('strength_classifier', '强度分类'),
 ('cube_validation', '试块核验'),
 ('recipe_shift', '配比变化'),
 ('retest_press', '压机复检'),
 ('casting_release', '拆模凭证'))
DISPLAY = {'title': '预制梁试块复核',
 'object_name': '预制梁批',
 'unit': '概率',
 'role': '构件厂试验员',
 'endpoint': 'beamcure',
 'identity': 'CURE / QA',
 'location': '构件二厂 · 蒸养质检室',
 'visual': '保温组风险对照',
 'queue': '试块复压批次',
 'resource': '压力机工位',
 'action': '安排试块复压',
 'lane': 'L2',
 'field_title': '试块见证排组'}


def open_fixture(path=PRESET):
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict) or not isinstance(document.get('records'), list):
        raise ValueError('样例必须包含 records 数组')
    if len(document['records']) > 2500:
        raise ValueError('单次导入最多处理 2500 条单据')
    return document


def stage_at(index, details, records, issues=()):
    code, title = MODULES[index]
    return {'key': code, 'title': title, 'summary': details, 'records': list(records), 'errors': list(issues)}


def rows_for(plan, scored, vectors):
    by_key = {item.key: item for item in scored}
    factor_names = ('有效温时积', '胶材水负荷', '单位龄期梯度', '等效胶材量', '龄期温时代理')
    order = []
    for job in plan.jobs:
        point = by_key[job.key]
        if len(point.contributions) == len(factor_names):
            reasons = sorted(zip(factor_names, point.contributions, strict=True), key=lambda val: (-abs(val[1]), val[0]))
            driver = ' · '.join(f'{key} {amount:+.2f}' for key, amount in reasons[:2])
        else:
            driver = ' · '.join(f'{amount:+.2f}' for amount in point.contributions)
        interval = ('–' if job.lower is None else f'{job.lower:.2f}–{job.upper:.2f}')
        order.append({'key': job.key, 'zone': job.cohort, 'estimate': job.estimate, 'interval': interval,
                      'state': job.state, 'cost': job.cost, 'reason': job.reason, 'evidence': job.summary,
                      'drivers': driver, 'missing': len(point.missing), 'hits': list(job.rule_hits),
                      'measurements': dict(zip(('cure_min', 'chamber_c', 'binder_kg', 'water_pct', 'probe_gap', 'age_hours'), point.input_values, strict=True)),
                      'unmeasured': list(point.missing), 'operations': feature_service.business_factors(vectors[job.key])})
    return order


def comparison_rows(predictions):
    return [{'单号': point.key, '分组': point.cohort, '原始估计': round(point.score, 4),
             '补值字段': len(point.missing), '偏离特征': '、'.join(point.excursions) or '—'}
            for point in predictions[:14]]


def _compact_curing_option(option):
    if option is None:
        return None
    return {
        'key': option['key'], 'case': option['case'], 'station_cost': option['station_cost'],
        'cost': option['station_cost'], 'revised_risk': option['revised_risk'],
        'revised_risk_display': option['revised_risk_display'],
        'below_press_line': option['below_press_line'], 'selectable': option['selectable'],
        'reference_only': option['reference_only'], 'reason_codes': list(option['reason_codes']),
        'reason': option['reason'], 'reasons': list(option['reasons']),
        'next_batch_only': option['next_batch_only'],
        'out_of_training_range': option['out_of_training_range'],
        'heat_gradient_hold': option['heat_gradient_hold'],
        'missing_fields': list(option.get('missing_fields', ())),
        'training_flags': list(option.get('training_flags', ())),
    }


def build_curing_advice(row_list, vectors, feature_state, score, calibration,
                        station_capacity, press_balance):
    """Build the linked what-if curing ledger without changing press tickets."""
    reviews_by_key = {}
    candidates = []
    required_candidates = []
    base_risk_by_key = {}
    heat_active_by_key = {}
    manual_hold_by_key = {}

    for row in row_list:
        key = row['key']
        vector = vectors[key]
        reviews = feature_service.evaluate_curing_options(
            vector, feature_state, score, RISK_CUTOFF,
        )
        reviews_by_key[key] = reviews
        base_risk = float(score(vector))
        base_risk_by_key[key] = base_risk
        heat_active = row.get('reason') == 'HEAT_GRADIENT' or 'HEAT_GRADIENT' in row.get('hits', ())
        manual_hold = (
            row.get('state') == '人工判读'
            or row.get('reason') in {'OUT_OF_REFERENCE', 'INSUFFICIENT_CALIBRATION'}
        )
        calibration_hold = not getattr(calibration, 'parameters', ())
        heat_active_by_key[key] = heat_active
        manual_hold_by_key[key] = manual_hold or calibration_hold

        advice_required = base_risk >= RISK_CUTOFF or heat_active
        eligible = [option for option in reviews if option.get('selectable')]
        available = [option for option in reviews if option.get('available') and option.get('revised_risk') is not None]
        # Reviews are in stable business order; min() keeps the first option on
        # equal station cost, so the preferred action is deterministic.
        preferred = min(eligible, key=lambda option: option['station_cost'], default=None)
        reference = min(available, key=lambda option: option['revised_risk'], default=None)
        best_overall = preferred or reference
        if preferred is not None and not manual_hold_by_key[key]:
            candidate = {
                'key': key, 'risk': base_risk, 'cost': preferred['station_cost'],
                'option': _compact_curing_option(preferred),
            }
            candidates.append(candidate)
            if advice_required:
                required_candidates.append(candidate)

    allocation = allocate_curing(candidates, station_capacity)
    coverage_allocation = allocation
    required_allocation = allocate_curing(required_candidates, station_capacity)
    # Compatibility ledger for the interpretation that extra curing may only
    # spend stations left idle by the original press allocation.
    spare_allocation = allocate_curing(candidates, max(0, press_balance))
    spare_coverage_allocation = spare_allocation
    spare_required_allocation = allocate_curing(required_candidates, max(0, press_balance))
    required_selected_keys = set(required_allocation.selected)
    coverage_selected_keys = set(coverage_allocation.selected)
    spare_required_selected_keys = set(spare_required_allocation.selected)
    spare_coverage_selected_keys = set(spare_coverage_allocation.selected)
    decisions = []
    for row in row_list:
        key = row['key']
        reviews = reviews_by_key[key]
        base_risk = base_risk_by_key[key]
        heat_active = heat_active_by_key[key]
        manual_hold = manual_hold_by_key[key]
        advice_required = base_risk >= RISK_CUTOFF or heat_active
        eligible = [option for option in reviews if option.get('selectable')]
        available = [option for option in reviews if option.get('available') and option.get('revised_risk') is not None]
        preferred = min(eligible, key=lambda option: option['station_cost'], default=None)
        reference = min(available, key=lambda option: option['revised_risk'], default=None)
        best_overall = preferred or reference
        chosen = allocation.choices.get(key)
        selected = chosen is not None
        spare_chosen = spare_allocation.choices.get(key)
        spare_selected = spare_chosen is not None
        required_selected = key in required_selected_keys
        coverage_selected = key in coverage_selected_keys
        spare_required_selected = key in spare_required_selected_keys
        spare_coverage_selected = key in spare_coverage_selected_keys

        if selected:
            code = 'SELECTED'
            status = '已选用'
            reason = f"{reason_text(code)}：{chosen['case']}"
        elif manual_hold:
            code = ('INSUFFICIENT_CALIBRATION' if not getattr(calibration, 'parameters', ())
                    else 'OUT_OF_REFERENCE')
            status = '人工判读'
            reason = reason_text(code)
        elif preferred is None:
            available = [option for option in reviews if option.get('available')]
            only_above = [option for option in available
                          if option.get('reason_codes') == ['ABOVE_PRESS_LINE']]
            if only_above:
                code = 'ABOVE_PRESS_LINE'
            elif any('HEAT_GRADIENT_UNRESOLVED' in option.get('reason_codes', ()) for option in available):
                code = 'HEAT_GRADIENT_UNRESOLVED'
            elif any(option.get('out_of_training_range') for option in available):
                code = 'OUT_OF_TRAINING_RANGE'
            elif any(option.get('missing_fields') for option in reviews):
                code = 'MISSING_EVIDENCE'
            elif any(option.get('next_batch_only') for option in available):
                code = 'NEXT_BATCH_ONLY'
            else:
                code = 'NO_APPLICABLE_OPTION'
            status = '留作参考'
            reason = reason_text(code)
        else:
            code = 'CAPACITY_REACHED'
            status = '暂缓'
            reason = reason_text('STATIONS_FULL')

        decision = {
            'key': key,
            'zone': row.get('zone'),
            'case': (chosen or best_overall or {}).get('case'),
            '情形': (chosen or best_overall or {}).get('case'),
            'action': chosen or preferred,
            'selected': selected,
            'recommended': selected,
            'adopted': selected,
            'spare_station_selected': spare_selected,
            'shared_station_selected': spare_selected,
            'crossing_selected': required_selected,
            'required_selected': required_selected,
            'coverage_selected': coverage_selected,
            'all_below_line_selected': coverage_selected,
            'shared_crossing_selected': spare_required_selected,
            'shared_coverage_selected': spare_coverage_selected,
            'status': status,
            'state': status,
            'status_code': code,
            'reason_code': code,
            'code': code,
            'advice_code': 'STATIONS_FULL' if code == 'CAPACITY_REACHED' else code,
            'reason_codes': [code, 'STATIONS_FULL'] if code == 'CAPACITY_REACHED' else [code],
            'reason': reason,
            'message': reason,
            'original_risk': base_risk,
            'base_risk': base_risk,
            'estimate': round(base_risk, 4),
            'work_units': chosen['station_cost'] if chosen else (
                preferred['station_cost'] if preferred else None),
            'revised_risk': (chosen or preferred or {}).get('revised_risk'),
            'new_risk': (chosen or preferred or {}).get('revised_risk'),
            '替换预测': (chosen or preferred or {}).get('revised_risk_display'),
            'press_line': RISK_CUTOFF,
            'advice_required': advice_required,
            'risk_crossed': bool(selected and base_risk >= RISK_CUTOFF
                                 and chosen.get('revised_risk', RISK_CUTOFF) < RISK_CUTOFF),
            'pause_cleared': bool(heat_active and selected and not chosen.get('heat_gradient_hold', True)),
            'heat_gradient_hold': heat_active,
            'manual_review_hold': manual_hold,
            'unmeasured_fields': list(row.get('unmeasured', ())),
            'station_cost': chosen['station_cost'] if chosen else (
                preferred['station_cost'] if preferred else None),
            'cost': chosen['station_cost'] if chosen else (
                preferred['station_cost'] if preferred else None),
            'remaining_stations': allocation.remaining,
            'spare_station_remaining': spare_allocation.remaining,
            'shared_station_remaining': spare_allocation.remaining,
            'preferred_option': _compact_curing_option(preferred),
            'reference_option': _compact_curing_option(reference),
            'best_option': _compact_curing_option(best_overall),
            'selected_option': chosen,
            'recommendation': chosen if selected else None,
            'options': [_compact_curing_option(option) for option in reviews],
        }
        decisions.append(decision)

    decisions_by_key = {item['key']: item for item in decisions}
    selected_decisions = [decisions_by_key[key] for key in allocation.selected]
    workbench_rows = []
    for decision in sorted(decisions, key=lambda item: (not item['selected'], -item['original_risk'], item['key'])):
        shown_option = decision['selected_option'] or decision['preferred_option'] or decision['reference_option']
        workbench_rows.append({
            '单号': decision['key'],
            '作业区': decision['zone'],
            '建议状态': decision['status'],
            '追加养护项': shown_option['case'] if shown_option else '—',
            '工位': shown_option['station_cost'] if shown_option else '—',
            '原风险': round(decision['original_risk'], 4),
            '重算风险': shown_option['revised_risk_display'] if shown_option else '—',
            '原因码': decision['reason_code'],
            '原因': decision['reason'],
        })

    plan = {
        'title': '追加养护建议',
        'press_line': RISK_CUTOFF,
        'station_capacity': station_capacity,
        'capacity': station_capacity,
        'used': allocation.used,
        'stations_used': allocation.used,
        'station_used': allocation.used,
        'used_stations': allocation.used,
        'remaining_stations': allocation.remaining,
        'stations_remaining': allocation.remaining,
        'station_remaining': allocation.remaining,
        'balance': allocation.remaining,
        'remaining': allocation.remaining,
        'selected_count': len(allocation.selected),
        'crossing_selected_keys': list(required_allocation.selected),
        'crossing_used_stations': required_allocation.used,
        'crossing_remaining_stations': station_capacity - required_allocation.used,
        'coverage_selected_keys': list(coverage_allocation.selected),
        'coverage_used_stations': coverage_allocation.used,
        'coverage_remaining_stations': coverage_allocation.remaining,
        'decision_count': len(decisions),
        'selected_keys': list(allocation.selected),
        'deferred_keys': [item['key'] for item in decisions if not item['selected']],
        'items': sorted(decisions, key=lambda item: item['key']),
        'decisions': sorted(decisions, key=lambda item: item['key']),
        'advice': selected_decisions,
        'recommendations': selected_decisions,
        'by_key': decisions_by_key,
        'records': workbench_rows,
        'rows': workbench_rows,
        'workbench_rows': workbench_rows,
        'press_capacity': station_capacity,
        'press_used': station_capacity - press_balance,
        'press_balance': press_balance,
        'spare_station_capacity': press_balance,
        'spare_station_used': spare_allocation.used,
        'spare_remaining_stations': spare_allocation.remaining,
        'shared_station_capacity': press_balance,
        'shared_station_used': spare_allocation.used,
        'shared_remaining_stations': spare_allocation.remaining,
        'shared_crossing_selected_keys': list(spare_required_allocation.selected),
        'shared_crossing_used_stations': spare_required_allocation.used,
        'shared_crossing_remaining_stations': spare_required_allocation.remaining,
        'shared_coverage_selected_keys': list(spare_coverage_allocation.selected),
        'shared_coverage_used_stations': spare_coverage_allocation.used,
        'shared_coverage_remaining_stations': spare_coverage_allocation.remaining,
        'spare_station_plan': spare_allocation.as_dict(),
        'spare_coverage_plan': spare_coverage_allocation.as_dict(),
        'ledger': [
            {'核对项': '追加养护选用批数', '数量': len(allocation.selected)},
            {'核对项': '追加养护用工位', '数量': allocation.used},
            {'核对项': '追加养护剩余工位', '数量': allocation.remaining},
            {'核对项': '原复压单结余工位', '数量': press_balance},
            {'核对项': '结余工位可容纳养护后剩余', '数量': spare_allocation.remaining},
        ],
    }
    validate_plan_conservation({
        **plan,
        'decisions': [item for item in decisions if item['selected']],
    })
    return plan


def replay_metrics(report):
    result = [{'label': '回放实绩样本', 'value': report.count}, {'label': '回放绝对误差', 'value': report.mae}]
    return result


class ShiftDossier:
    def __init__(self, request, as_of):
        self.raw_forms = request
        self.calendar = replace(window_contract.WindowRule.standard(allow_censor=False),as_of=as_of)
        self.accepted = intake_service.load_samples(request,as_of)
        self.history = cohort_service.build_windows(self.accepted.entries,self.calendar)
        cohort_service.model_inputs(self.history)
        self.feature_stamp = feature_service.fit_features(self.history.train)
        self.prepared = feature_service.transform_windows(self.history,self.feature_stamp)
        self.forecaster = model_service.fit_model(self.prepared.train,self.feature_stamp.fingerprint)

    def grading(self):
        predictions = {}
        for name, points in self.prepared.segments():
            if name != 'train':
                predictions[name] = model_service.predict(self.forecaster,points,self.feature_stamp.fingerprint)
        checked = calibration_service.prepare_verification(predictions['calibration'])
        return checked, predictions

    def verification(self, observed, calibration):
        holdout = calibration_service.validate_predictions(observed['replay'],calibration)
        assignment = calibration_service.validate_predictions(observed['live'],calibration)
        prepared = self.prepared
        baseline = monitor_service.fit_baseline(prepared.train,self.feature_stamp.fingerprint)
        detection = monitor_service.scan_current(baseline,prepared.live,self.feature_stamp.fingerprint)
        return holdout, assignment, detection

    def seal(self, plan, mode):
        return audit_service.close_batch(self.raw_forms,self.accepted,self.history,plan,self.feature_stamp.fingerprint,self.forecaster.name,mode)


def execute(documents, capacity=12, mode='balanced', *, as_of=96, curing_station_capacity=None):
    if type(as_of) is not int or as_of not in range(91,3651):
        raise ValueError('截至工日超出当前排班表')
    if not isinstance(documents,(tuple,list)) or not 1<=len(documents)<=2500:
        raise ValueError('需要 1 至 2500 份可识别单据')
    dossier = ShiftDossier(documents,as_of)
    fitted_calibration, estimates = dossier.grading()
    evaluated, checked_live, drift = dossier.verification(estimates,fitted_calibration)
    allocation = dispatch_service.plan_jobs(checked_live,drift.domain,capacity,mode)
    closed = dossier.seal(allocation,mode)
    intake,windows,state,features,kernel = dossier.accepted,dossier.history,dossier.feature_stamp,dossier.prepared,dossier.forecaster
    scored = estimates['live']
    performance = calibration_service.performance(evaluated)
    coverage = monitor_service.coverage_by_group(features.calibration,features.live)
    states = dict(closed.totals.states)
    overview = [
        {'label': '当班预制梁批', 'value': len(allocation.jobs)},
        {'label': '已分派', 'value': states.get('已分派', 0)},
        {'label': '候补', 'value': states.get('候补', 0)},
        {'label': '暂停及人工判读', 'value': states.get('暂停', 0) + states.get('人工判读', 0)},
        {'label': '额度结余', 'value': allocation.balance},
    ]
    vectors = {item.key: item for item in features.live}
    row_list = rows_for(allocation, scored, vectors)
    operating_rows = dispatch_service.operating_ledger(row_list)
    overtime = calibration_service.boundary_diagnostics(evaluated, 0.49)
    sector = calibration_service.sector_replay(evaluated, 0.49)
    operating_shift = monitor_service.shop_floor_shift(features.train, features.live)
    field_evidence = audit_service.sign_field_evidence(row_list, allocation)
    features_glance = feature_service.feature_evidence(state) + feature_service.measure_review(features)
    weight_rows = [{'量测': key, '取值': value} for key, value in kernel.evidence]
    ignored = [issue.evidence() for issue in intake.issues]
    details = [
        stage_at(0, f'接收 {intake.source_rows} 条，采用 {len(intake.entries)} 条', intake_service.preliminary_evidence(intake), ignored),
        stage_at(1, f'拟合 {len(windows.train)} 条，校准 {len(windows.calibration)} 条，回放 {len(windows.replay)} 条', cohort_service.window_evidence(windows) + cohort_service.readiness_evidence(windows, as_of)),
        stage_at(2, '特征转换版本 ' + state.fingerprint, features_glance),
        stage_at(3, kernel.name, weight_rows + model_service.inspection_rows(kernel, features) + comparison_rows(scored)),
        stage_at(4, f'{fitted_calibration.method} · {performance.status} · {performance.count} 条回放实绩', calibration_service.calibration_evidence(performance) + [overtime] + sector),
        stage_at(5, f'{drift.status} · {len(drift.domain)} 张单据需外推判读', monitor_service.shift_evidence(drift, coverage) + operating_shift),
        stage_at(6, f'本班占用 {allocation.capacity-allocation.balance} / {allocation.capacity} 个工位单位', dispatch_service.action_evidence(allocation) + dispatch_service.operating_group(checked_live, allocation)),
        stage_at(7, f'处置凭证 {closed.stamp} · 额度守恒', audit_service.reconciliation_evidence(closed) + field_evidence['执行业务单']),
    ]
    details[6]['operating_rows'] = operating_rows
    details[6]['operating_title'] = '试块见证排组'
    points = [{'label': row['key'], 'value': row['estimate'], 'state': row['state'], 'zone': row['zone'],
               'upper': row['interval'], 'cost': row['cost']} for row in sorted(row_list, key=lambda row: row['key'])]
    def estimate(vector):
        return calibration_service.check_point(model_service.predict_one(kernel, vector), fitted_calibration).estimate

    # Compare interventions against frozen features, model and calibration;
    # scenario estimates never overwrite the base ticket or its decision.
    for row in row_list:
        current = vectors[row['key']]
        row['alternatives'] = feature_service.render_interventions(current, state, estimate)
        row['joint_experiments'] = feature_service.render_joint_experiments(current,state,estimate)

    if curing_station_capacity is None:
        advice_capacity = capacity
    elif type(curing_station_capacity) is not int or not 0 <= curing_station_capacity <= 60:
        raise ValueError('追加养护工位须为 0 至 60 的整数')
    else:
        advice_capacity = curing_station_capacity
    curing_advice = build_curing_advice(
        row_list, vectors, state, estimate, fitted_calibration, advice_capacity, allocation.balance,
    )
    for row in row_list:
        decision = curing_advice['by_key'][row['key']]
        row['curing_advice'] = decision
        row['curing_recommendation'] = decision
        row['curing'] = decision
        row['curing_suggestion'] = decision
        row['additional_curing'] = decision
        row['extra_curing_advice'] = decision
        row['joint_curing'] = decision
        row['curing_recommendations'] = [decision['selected_option']] if decision['selected'] else []
        row['curing_suggestions'] = [decision]
    decisions_by_key = curing_advice.pop('by_key')

    details[6]['curing_title'] = '追加养护建议'
    details[6]['curing_rows'] = curing_advice['workbench_rows']
    details[6]['curing_advice'] = curing_advice
    details[6]['curing_summary'] = {
        key: value for key, value in curing_advice.items()
        if key not in {'decisions', 'recommendations', 'by_key', 'rows', 'workbench_rows'}
    }
    details[7]['records'].extend(audit_service.site_checklist(row_list))
    details[7]['records'].extend(audit_service.intervention_summary(row_list))
    overview_report = {'capacity' : capacity, 'mode': mode, 'as_of': as_of, 'sample_hash': closed.batch_hash,
              'policy_hash': closed.policy_hash, 'feature_stamp': state.fingerprint,
              'model': kernel.name, 'run_id': closed.stamp, 'object_name': DISPLAY['object_name'],
              'unit': DISPLAY['unit'], 'sections': details, 'flow_counts': list(states.items()),
              'measures': {'cure_min': ('有效保温', 'min'),
 'chamber_c': ('蒸养峰温', '℃'),
 'binder_kg': ('胶凝料用量', 'kg/m³'),
 'water_pct': ('水胶质量比', '%'),
 'probe_gap': ('两探头温差', '℃'),
 'age_hours': ('脱模前龄期', 'h')}, 'metrics': overview, 'performance': replay_metrics(performance), 'rows': row_list, 'series': points}
    overview_report['curing_advice'] = curing_advice
    overview_report['curing'] = curing_advice
    overview_report['curing_plan'] = curing_advice
    overview_report['curing_suggestions'] = curing_advice['decisions']
    overview_report['additional_curing'] = curing_advice
    overview_report['extra_curing_advice'] = curing_advice
    overview_report['joint_curing_plan'] = curing_advice
    overview_report['curing_recommendations'] = curing_advice['recommendations']
    overview_report['curing_decisions'] = curing_advice['decisions']
    overview_report['remaining_stations'] = curing_advice['remaining_stations']
    overview_report['curing_remaining_stations'] = curing_advice['remaining_stations']
    overview_report['shared_remaining_stations'] = curing_advice['shared_remaining_stations']
    overview_report['追加养护建议'] = curing_advice['workbench_rows']
    return overview_report


def preview(capacity=12, mode='balanced', *, as_of=None,
            curing_station_capacity=None, stations=None, curing_capacity=None):
    fixture = open_fixture()
    budget = curing_station_capacity
    if budget is None:
        budget = curing_capacity if curing_capacity is not None else stations
    return execute(
        fixture['records'], capacity, mode,
        as_of=fixture['as_of'] if as_of is None else as_of,
        curing_station_capacity=budget,
    )


# Import-path aliases for the linked curing recommendation planner.
build_curing_recommendations = build_curing_advice
plan_curing = build_curing_advice
curing_recommendation_plan = build_curing_advice
