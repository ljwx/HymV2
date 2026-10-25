from datetime import date
import pytest

from scripts.summarize_device_rewards import summarize


DAY = date(2026, 10, 22)


def event(identifier, kind, app='kuaishou', time='01:00:00', **values):
    return dict(event_id=identifier, event_type=kind, device_id='phone', app_id=app,
                occurred_at=f'2026-10-22T{time}+00:00', status='success', **values)


def snapshot(identifier, amount, app='kuaishou', time='01:00:00', **values):
    return event(identifier, 'reward.balance.recorded', app, time,
                 data={'business_date': DAY.isoformat(), 'balances': [
                     dict(asset_key='coin', amount_minor=amount, scale=0, unit='金币')]}, **values)


def test_balance_change_needs_a_real_baseline_and_keeps_negative_change():
    start = event('step', 'step.started', step_run_id='baseline', step_id='记录运行前余额')
    baseline = snapshot('before', 1000, step_run_id='baseline')
    after = snapshot('after', 100, time='02:00:00')
    result = summarize([start, baseline, after, after], DAY)
    wallet = result['wallets'][0]
    assert wallet['snapshot_count'] == 2
    assert wallet['observed_change_minor'] == -900
    assert wallet['daily_income_minor'] is None
    assert summarize([baseline, after], DAY)['wallets'][0]['observed_change_minor'] is None
    assert summarize([start, baseline], DAY)['wallets'][0]['observed_change_minor'] is None


def test_shared_baidu_wallet_is_counted_once_and_only_same_day_events_apply():
    start = event('step', 'step.started', 'baidu_lite', step_run_id='baseline', step_id='记录运行前余额')
    baseline = snapshot('before', 100, 'baidu_lite', step_run_id='baseline')
    after = snapshot('after', 130, 'baidu_audio', time='02:00:00')
    tomorrow = dict(snapshot('tomorrow', 999), occurred_at='2026-10-22T16:01:00+00:00')
    stale = snapshot('stale', 500, time='03:00:00')
    stale['data']['business_date'] = '2026-10-21'
    result = summarize([start, baseline, after, tomorrow, stale], DAY)
    assert len(result['wallets']) == 1
    assert result['wallets'][0]['wallet'] == 'baidu_shared'
    assert result['wallets'][0]['observed_change_minor'] == 30


def test_receipt_amounts_and_tomorrow_offers_are_not_summed_as_income():
    receipt = event('claim', 'reward.claim.confirmed', data={'reward_type': 'watch_reward'})
    promo = event('promo', 'reward.check_in.stage.matched', data={'evidence': '明日签到+14900金币'})
    result = summarize([receipt, receipt, promo], DAY)
    assert result['apps'][0]['claim_receipts'] == {'watch_reward': 1}
    assert not result['apps'][0]['signin_confirmed']
    assert result['wallets'] == []


def test_mixed_timezone_offsets_still_use_actual_observation_order():
    start = event('step', 'step.started', step_run_id='baseline', step_id='记录运行前余额')
    baseline = dict(snapshot('before', 100, step_run_id='baseline'), occurred_at='2026-10-22T09:00:00+08:00')
    after = snapshot('after', 110, time='02:00:00')
    wallet = summarize([start, after, baseline], DAY)['wallets'][0]
    assert wallet['observed_change_minor'] == 10


def test_invalidated_signin_cache_is_not_reported_as_current_success():
    stale = event('stale', 'reward.check_in.recorded')
    invalidated = event('invalid', 'reward.check_in.cache_invalidated', time='02:00:00')
    pending = event('pending', 'action.checkpoint.changed', time='02:01:00',
                    data={'action_id': 'check_in', 'action_status': 'uncertain'})
    reconciled = event('reviewed', 'reward.check_in.reconciled', time='03:00:00')
    result = summarize([stale, invalidated, pending], DAY)
    assert not result['apps'][0]['signin_confirmed']
    assert len(result['apps'][0]['signin_evidence']) == 1  # 保留旧凭据审计。
    assert summarize([stale, invalidated, pending, reconciled], DAY)['apps'][0]['signin_confirmed']


def test_regular_signin_and_wallet_signin_keep_independent_completion_states():
    regular = event('regular', 'reward.check_in.recorded', 'douyin',
                    data={'action_id': 'regular_check_in'})
    wallet = event('wallet', 'reward.check_in.recorded', 'douyin', time='02:00:00')
    invalidated = event('invalid', 'reward.check_in.cache_invalidated', 'douyin', time='03:00:00')

    result = summarize([regular], DAY)['apps'][0]
    assert result['signin_actions'] == {'check_in': False, 'regular_check_in': True}
    assert not result['signin_confirmed']
    assert summarize([regular, wallet], DAY)['apps'][0]['signin_confirmed']
    result = summarize([regular, wallet, invalidated], DAY)['apps'][0]
    assert result['signin_actions'] == {'check_in': False, 'regular_check_in': True}


@pytest.mark.parametrize('app,raw', [('douyin', '距10月29日签：'),
                                    ('baidu_audio', '看满20分钟，最高得'),
                                    ('baidu_lite', '43200金币')])
def test_non_amount_misread_is_excluded_without_changing_the_original_event(app, raw):
    wrong = snapshot('wrong', 10, app)
    wrong['data']['field_evidence'] = {'coin': {'text': raw}}
    valid = snapshot('valid', 83, app, time='02:00:00')
    valid['data']['field_evidence'] = {'coin': {'text': '83'}}

    result = summarize([wrong, valid], DAY)

    assert result['wallets'][0]['snapshot_count'] == 1
    assert result['wallets'][0]['latest']['event_id'] == 'valid'
    assert result['excluded_balances'][0]['event_id'] == 'wrong'
    assert result['excluded_balances'][0]['invalid_fields'] == ['coin']
    assert wrong['data']['balances'][0]['amount_minor'] == 10


def test_douyin_cash_suffix_is_excluded_without_discarding_valid_coin_evidence():
    start = event('step', 'step.started', 'douyin', step_run_id='baseline', step_id='记录运行前余额')
    wrong = snapshot('obscured', 96, 'douyin', step_run_id='baseline')
    wrong['data']['balances'].append(dict(asset_key='cash', amount_minor=3500, scale=2, unit='元'))
    wrong['data']['field_evidence'] = {'coin': {'text': '96'}, 'cash': {'text': '35'}}
    valid = snapshot('unobscured', 3014, 'douyin', time='02:00:00')
    valid['data']['balances'].append(dict(asset_key='cash', amount_minor=1635, scale=2, unit='元'))
    valid['data']['field_evidence'] = {'coin': {'text': '3014'}, 'cash': {'text': '16.35'}}

    result = summarize([start, wrong, valid], DAY)

    assert result['excluded_balances'][0]['invalid_fields'] == ['cash']
    cash = next(w for w in result['wallets'] if w['asset'] == 'cash')
    coin = next(w for w in result['wallets'] if w['asset'] == 'coin')
    assert cash['baseline'] is None and cash['observed_change_minor'] is None
    assert cash['latest']['amount_minor'] == 1635
    assert coin['baseline']['event_id'] == 'obscured'
    assert coin['observed_change_minor'] == 2918
    assert wrong['data']['balances'][1]['amount_minor'] == 3500
