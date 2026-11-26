from beamcure.maturity_signals.curing_advice import allocate_curing, below_press_line
from beamcure.pipeline import open_fixture, preview, execute


def test_allocation_prefers_more_batches_and_then_higher_risk():
    candidates = [
        {'key': 'high-expensive', 'risk': 0.95, 'cost': 3},
        {'key': 'mid-cheap', 'risk': 0.80, 'cost': 2},
        {'key': 'low-cheap', 'risk': 0.70, 'cost': 2},
    ]
    assert allocate_curing(candidates, 4).selected == ('mid-cheap', 'low-cheap')
    assert allocate_curing(candidates, 3).selected == ('high-expensive',)
    tied_cost = [('low', 0.2, 2), ('high', 0.9, 2)]
    assert allocate_curing(tied_cost, 2).selected == ('high',)


def test_press_line_is_strict_and_uses_full_precision():
    assert below_press_line(0.48999)
    assert not below_press_line(0.49)
    assert not below_press_line(0.49004)


def test_preview_curing_advice_is_conservative_and_consistent():
    report = preview(12)
    advice = report['curing_advice']
    assert advice['station_used'] + advice['remaining_stations'] == advice['station_capacity']
    assert len(advice['selected_keys']) == advice['selected_count']
    for row in report['rows']:
        item = row['curing_advice']
        assert len(row['curing_recommendations']) <= 1
        assert item['reason']
        if item['selected']:
            chosen = item['selected_option']
            assert chosen['selectable']
            assert chosen['revised_risk'] < 0.49
            assert not chosen['out_of_training_range']
            assert not chosen['next_batch_only']
            assert not chosen['heat_gradient_hold']
            assert row['key'] in advice['selected_keys']
        for option in item['options']:
            if option.get('available'):
                assert 'revised_risk' in option


def test_reference_only_reasons_are_visible_in_sample():
    report = preview()
    codes = {
        code
        for row in report['rows']
        for option in row['curing_advice']['options']
        for code in option['reason_codes']
    }
    assert {
        'HEAT_GRADIENT_UNRESOLVED', 'MISSING_EVIDENCE',
        'OUT_OF_TRAINING_RANGE', 'NEXT_BATCH_ONLY',
    } <= codes


def test_identical_input_recomputes_identical_advice():
    dataset = open_fixture()
    first = execute(dataset['records'], 8, 'balanced', as_of=dataset['as_of'])
    second = execute(list(reversed(dataset['records'])), 8, 'balanced', as_of=dataset['as_of'])
    assert first['curing_advice']['selected_keys'] == second['curing_advice']['selected_keys']
    assert first['curing_advice']['remaining_stations'] == second['curing_advice']['remaining_stations']
    assert first['rows'] == second['rows']
