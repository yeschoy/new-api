"""订阅 Key API Python Demo 的离线测试（unittest，无网络、无真实凭证、无付款）。

执行：python3 examples/partner-subscription-key-demo-python/demo_test.py
"""

import json
import os
import sys
import unittest
from types import SimpleNamespace
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from demo import (DemoError, PartnerClient, error_result, redact, run,  # noqa: E402
                  wait_for_delivery)
from mock_api import MockAPI  # noqa: E402

ORDERS_PATH = '/api/partner/v1/subscription-key-orders'
ORDER_NO = 'PTO' + '0' * 31 + '1'
INTENT = {'plan_id': 42, 'payment_method': 'alipay', 'idempotency_key': 'test-purchase-intent-0001'}


def json_transport(data, status=200, headers=None):
    def transport(method, url, request_headers, body):
        return status, dict(headers or {}), json.dumps(data).encode('utf-8')
    return transport


def fail_transport(method, url, headers, body):
    raise AssertionError('Must not access network')


def make_client(mock=None, transport=None, allow_writes=True,
                base_url='https://mock.invalid', partner_api_key=None):
    mock = mock if mock is not None else MockAPI()
    calls = []

    def recording_transport(method, url, headers, body):
        calls.append({'method': method, 'url': url, 'headers': dict(headers), 'body': body})
        if transport is None:
            return mock.transport(method, url, headers, body)
        return transport(method, url, headers, body)

    client = PartnerClient(
        base_url=base_url,
        partner_api_key=mock.partner_api_key if partner_api_key is None else partner_api_key,
        allow_writes=allow_writes, transport=recording_transport)
    return SimpleNamespace(mock=mock, client=client, calls=calls)


def delivered():
    state = make_client()
    order = state.client.create_order(**INTENT)
    state.mock.pay(order['order_no'])
    state.claim = state.client.claim(order['order_no'])
    state.order = order
    return state


class DemoTestCase(unittest.TestCase):
    def assert_error_code(self, code, func, *args, **kwargs):
        with self.assertRaises(DemoError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class DefaultOfflineFlowTest(DemoTestCase):
    def test_completes_offline_flow_with_exact_quota_strings_and_redaction(self):
        lines = []
        result = run([], {'PARTNER_API_KEY': 'pt_ignoredRealEnvironment'},
                     log=lines.append, live_transport=fail_transport)
        self.assertEqual(result['order']['payment_status'], 'paid')
        self.assertEqual(result['order']['fulfillment_status'], 'fulfilled')
        self.assertEqual(result['claim']['subscription_id'], 101)
        self.assertEqual(result['subscription']['quota']['quota_used'], '9007199254740993')
        self.assertEqual(result['subscription']['quota']['quota_remaining'], '9214364837600034814')
        output = '\n'.join(lines)
        self.assertIn('MOCK', output)
        self.assertIn('intent_keep_for_retry', output)
        self.assertIn('[REDACTED]', output)
        self.assertNotIn(result['claim']['subscription_key'], output)
        self.assertNotIn(result['subscription']['api_key'], output)
        self.assertNotIn('token=pc_', output)
        self.assertNotIn('pt_ignoredRealEnvironment', output)


class LiveFlowTest(DemoTestCase):
    def test_live_flow_and_renewal_never_simulate_payment(self):
        for renewal in (False, True):
            mock = MockAPI()
            methods = []
            polls = [0]
            clock = [0.0]
            args = (['flow', '--live', '--allow-write', '--plan-id', '42',
                     '--payment-method', 'alipay', '--idempotency-key', INTENT['idempotency_key']]
                    + (['--renew'] if renewal else []))

            def transport(method, url, headers, body, mock=mock, methods=methods, polls=polls):
                methods.append(method)
                if method == 'GET' and url.endswith(ORDERS_PATH + '/' + ORDER_NO):
                    polls[0] += 1
                    # 模拟稍后的可信网关回调，不是 CLI 侧付款。
                    if polls[0] == 2:
                        mock.pay(ORDER_NO)
                return mock.transport(method, url, headers, body)

            result = run(args, {'PARTNER_BASE_URL': 'https://mock.invalid',
                                'PARTNER_API_KEY': mock.partner_api_key,
                                'SUBSCRIPTION_KEY': mock.subscription_key},
                         log=lambda line: None, live_transport=transport,
                         now=lambda: clock[0],
                         sleep_impl=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
            self.assertEqual(result['claim']['subscription_id'], 100 if renewal else 101)
            self.assertEqual(polls[0], 2)
            self.assertEqual(clock[0], 5)
            self.assertEqual(methods.count('POST'), 1)

    def test_offline_renewal_extends_existing_subscription_once(self):
        result = run(['flow', '--renew'], {}, log=lambda line: None)
        self.assertEqual(result['claim']['subscription_id'], 100)
        self.assertEqual(result['claim']['subscription_key'], MockAPI().subscription_key)
        self.assertEqual(result['subscription']['subscription']['end_time'],
                         1802678400 + 30 * 86400)


class ClientContractTest(DemoTestCase):
    def test_sends_current_paths_and_purpose_specific_headers_without_buyer_id(self):
        state = make_client()
        client, mock, calls = state.client, state.mock, state.calls
        client.plans()
        order = client.create_order(**INTENT)
        mock.pay(order['order_no'])
        client.order(order['order_no'])
        claim = client.claim(order['order_no'])
        client.subscription(claim['subscription_key'])
        client.create_order(**dict(INTENT, idempotency_key='test-renewal-intent-0001',
                                   subscription_key=claim['subscription_key']))
        client.rotate(claim['subscription_id'], 1, 'test-rotation-intent-0001')
        self.assertEqual(
            ['%s %s' % (call['method'], urlsplit(call['url']).path) for call in calls],
            ['GET /api/partner/v1/plans',
             'POST ' + ORDERS_PATH,
             'GET %s/%s' % (ORDERS_PATH, order['order_no']),
             'GET %s/%s/subscription-key' % (ORDERS_PATH, order['order_no']),
             'GET /api/partner/subscription',
             'POST ' + ORDERS_PATH,
             'POST /api/partner/v1/subscriptions/%d/key/rotate' % claim['subscription_id']])
        for index, call in enumerate(calls):
            self.assertEqual(
                call['headers']['Authorization'],
                'Bearer ' + (claim['subscription_key'] if index == 4 else mock.partner_api_key))
            self.assertEqual(call['headers'].get('X-Subscription-Key'),
                             claim['subscription_key'] if index == 5 else None)
            self.assertNotIn('Cookie', call['headers'])
            self.assertEqual(urlsplit(call['url']).query, '')
        self.assertEqual(json.loads(calls[1]['body'].decode('utf-8')),
                         {'plan_id': 42, 'payment_method': 'alipay'})
        self.assertEqual(json.loads(calls[5]['body'].decode('utf-8')),
                         {'plan_id': 42, 'payment_method': 'alipay'})
        self.assertEqual(json.loads(calls[6]['body'].decode('utf-8')), {'expected_version': 1})


class IdempotencyTest(DemoTestCase):
    def test_replay_preserves_order_and_key_and_never_delivers_twice(self):
        state = delivered()
        client, mock, claim, order = state.client, state.mock, state.claim, state.order
        self.assertEqual(client.create_order(**INTENT)['order_no'], order['order_no'])
        self.assertEqual(client.claim(order['order_no']), claim)
        renewal = dict(INTENT, idempotency_key='test-renewal-intent-0001',
                       subscription_key=claim['subscription_key'])
        next_order = client.create_order(**renewal)
        mock.pay(next_order['order_no'])
        before_replay = client.subscription(claim['subscription_key'])
        self.assertEqual(client.create_order(**renewal)['order_no'], next_order['order_no'])
        mock.pay(next_order['order_no'])
        self.assertEqual(client.subscription(claim['subscription_key']), before_replay)
        self.assertEqual(client.claim(next_order['order_no']),
                         dict(claim, order_no=next_order['order_no']))
        self.assert_error_code('idempotency_conflict', client.create_order,
                               **dict(INTENT, payment_method='wxpay'))


class DeliveryWaitTest(DemoTestCase):
    def test_unpaid_get_and_claim_never_fulfill_and_timeout_keeps_order(self):
        state = make_client()
        client = state.client
        order = client.create_order(**INTENT)
        self.assert_error_code('subscription_key_not_ready', client.claim, order['order_no'])
        error = self.assert_error_code(
            'delivery_wait_timeout', wait_for_delivery, client, order['order_no'],
            wait_seconds=0, now=lambda: 0.0)
        self.assertEqual(error.details['order_no'], order['order_no'])
        self.assertEqual(client.order(order['order_no'])['payment_status'], 'pending')
        self.assertEqual([call['method'] for call in state.calls].count('POST'), 1)

    def test_polling_waits_for_paid_and_fulfilled_without_second_payment(self):
        states = [
            {'payment_status': 'pending', 'fulfillment_status': 'not_ready'},
            {'payment_status': 'paid', 'fulfillment_status': 'failed_retryable'},
            {'payment_status': 'paid', 'fulfillment_status': 'pending'},
            {'payment_status': 'paid', 'fulfillment_status': 'fulfilled'},
        ]
        clock = [0.0]
        observed = []

        class FakeClient:
            def order(self, order_no):
                return dict({'order_no': ORDER_NO}, **states.pop(0))

        result = wait_for_delivery(
            FakeClient(), ORDER_NO, wait_seconds=30,
            now=lambda: clock[0],
            sleep_impl=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            on_status=observed.append)
        self.assertEqual(len(observed), 4)
        self.assertEqual(clock[0], 15)
        self.assertEqual(result['fulfillment_status'], 'fulfilled')

        class StuckClient:
            def order(self, order_no):
                return dict(observed[1])

        self.assert_error_code('delivery_wait_timeout', wait_for_delivery, StuckClient(),
                               ORDER_NO, wait_seconds=0, now=lambda: 0.0)

    def test_expired_or_failed_orders_stop_waiting_without_replacement(self):
        for payment_status in ('expired', 'failed'):
            class StuckClient:
                def order(self, order_no, status=payment_status):
                    return {'payment_status': status}

            self.assert_error_code('payment_not_confirmed', wait_for_delivery, StuckClient(),
                                   ORDER_NO, wait_seconds=0, now=lambda: 0.0)

    def test_resume_performs_only_gets_against_existing_paid_order(self):
        state = delivered()
        methods = []

        def transport(method, url, headers, body):
            methods.append(method)
            return state.mock.transport(method, url, headers, body)

        result = run(['resume', '--live', '--order-no', state.order['order_no'],
                      '--wait-seconds', '0'],
                     {'PARTNER_BASE_URL': 'https://mock.invalid',
                      'PARTNER_API_KEY': state.mock.partner_api_key},
                     log=lambda line: None, live_transport=transport)
        self.assertEqual(result['claim']['subscription_id'],
                         result['subscription']['subscription']['id'])
        self.assertEqual(methods, ['GET', 'GET', 'GET'])


class IndependentQueryTest(DemoTestCase):
    def test_live_query_needs_only_subscription_key(self):
        mock = MockAPI()
        seen = []

        def transport(method, url, headers, body):
            seen.append(sorted(headers.keys()))
            return mock.transport(method, url, headers, body)

        result = run(['query', '--live'],
                     {'PARTNER_BASE_URL': 'https://mock.invalid',
                      'SUBSCRIPTION_KEY': mock.subscription_key},
                     log=lambda line: None, live_transport=transport)
        self.assertEqual(result['subscription']['id'], 100)
        self.assertEqual(seen, [['Accept', 'Authorization']])


class RotationTest(DemoTestCase):
    def test_rotation_explicit_idempotent_and_preserves_coding_key(self):
        state = delivered()
        client, claim, order = state.client, state.claim, state.order
        original = client.subscription(claim['subscription_key'])
        rotation = (claim['subscription_id'], 1, 'test-rotation-intent-0001')
        rotated = client.rotate(*rotation)
        self.assertEqual(rotated['key_version'], 2)
        self.assertNotEqual(rotated['subscription_key'], claim['subscription_key'])
        self.assertEqual(client.rotate(*rotation), rotated)
        self.assert_error_code('invalid_subscription_key', client.subscription,
                               claim['subscription_key'])
        self.assert_error_code('subscription_key_changed', client.rotate,
                               claim['subscription_id'], 1, 'test-rotation-intent-0002')
        self.assertEqual(client.subscription(rotated['subscription_key'])['api_key'],
                         original['api_key'])
        self.assertEqual(client.claim(order['order_no'])['subscription_key'],
                         rotated['subscription_key'])
        next_rotation = client.rotate(claim['subscription_id'], 2, 'test-rotation-intent-0002')
        self.assert_error_code('subscription_key_changed', client.rotate, *rotation)
        self.assertEqual(next_rotation['key_version'], 3)


class ReadOnlyTest(DemoTestCase):
    def test_live_mutations_default_to_read_only_and_rotate_needs_confirmation(self):
        state = make_client(allow_writes=False)
        client = state.client
        self.assert_error_code('read_only', client.create_order, **INTENT)
        self.assert_error_code('read_only', client.rotate, 100, 1, INTENT['idempotency_key'])
        self.assertEqual(state.calls, [])
        self.assert_error_code('read_only', run, ['flow', '--live'],
                               {'PARTNER_BASE_URL': 'https://mock.invalid'},
                               log=lambda line: None, live_transport=fail_transport)
        self.assert_error_code('invalid_arguments', run, ['rotate'], {},
                               log=lambda line: None)


class InputValidationTest(DemoTestCase):
    def test_invalid_origins_and_inputs_fail_before_network(self):
        for base_url in (None, 'http://mock.invalid', 'https://user:password@mock.invalid',
                         'https://mock.invalid/api', 'https://mock.invalid?',
                         'https://mock.invalid#'):
            with self.assertRaises(DemoError) as caught:
                PartnerClient(base_url=base_url)
            self.assertEqual(caught.exception.code, 'invalid_arguments')
        state = make_client()
        client = state.client
        self.assert_error_code('invalid_arguments', client.create_order,
                               **dict(INTENT, plan_id=0))
        self.assert_error_code('invalid_arguments', client.create_order,
                               **dict(INTENT, idempotency_key='too-short'))
        self.assert_error_code('invalid_arguments', client.create_order,
                               **dict(INTENT, payment_method='alipay\n'))
        self.assert_error_code('invalid_subscription_key', client.create_order,
                               **dict(INTENT, subscription_key=''))
        self.assert_error_code('invalid_subscription_key', client.subscription, 'pt_wrongPurpose')
        self.assert_error_code('invalid_arguments', client.order, ORDER_NO + '?x=1')
        self.assert_error_code('invalid_arguments', client.claim, '../subscription-key')
        self.assert_error_code('invalid_arguments', client.rotate,
                               9007199254740991 + 1, 1, INTENT['idempotency_key'])
        self.assertEqual(state.calls, [])

    def test_strict_cli_refuses_unknown_parameters_without_reflecting_secrets(self):
        for args in (['query', '--renew'], ['plans', '--order-no', ORDER_NO], ['flow', 'query'],
                     ['--api-key', 'pt_doNotReflectThis'], ['resume', '--wait-seconds', '-1']):
            error = self.assert_error_code('invalid_arguments', run, list(args), {},
                                          log=lambda line: None, live_transport=fail_transport)
            self.assertNotIn('pt_doNotReflectThis', json.dumps(error_result(error)))
        lines = []
        run(['--help'], {}, log=lines.append, live_transport=fail_transport)
        self.assertIn('SUBSCRIPTION_KEY', lines[0])


class ErrorHandlingTest(DemoTestCase):
    def test_errors_keep_status_code_request_id_and_retry_after_without_secrets(self):
        state = make_client(transport=json_transport(
            {'error': {'code': 'rate_limited', 'message': 'pt_rawUpstreamSecret'},
             'request_id': 'request-123'}, 429, {'Retry-After': '8'}))
        error = self.assert_error_code('rate_limited', state.client.plans)
        result = error_result(error)
        self.assertEqual(result['http_status'], 429)
        self.assertEqual(result['error']['code'], 'rate_limited')
        self.assertEqual(result['request_id'], 'request-123')
        self.assertEqual(result['retry_after_seconds'], 8)
        self.assertNotIn('pt_rawUpstreamSecret', json.dumps(result))

        state = make_client(transport=json_transport(
            {'error': {'code': 'pt_doNotReflect'}, 'request_id': 'sub_secretRequestId'}, 500))
        error = self.assert_error_code('upstream_error', state.client.plans)
        self.assertNotIn('sub_secretRequestId', json.dumps(error_result(error)))

    def test_transport_redirect_and_json_failures_are_not_retried_or_printed(self):
        def raising(method, url, headers, body):
            raise RuntimeError('pt_secretInTransportError')

        def html(method, url, headers, body):
            return 200, {}, b'<html>sk-secretInHTML</html>'

        def redirect(method, url, headers, body):
            return 302, {'Location': 'https://elsewhere.invalid'}, b''

        for transport in (raising, html, redirect):
            state = make_client(transport=transport)
            error = self.assert_error_code('upstream_unavailable', state.client.plans)
            self.assertNotIn('secretIn', json.dumps(error_result(error)))
            self.assertEqual(len(state.calls), 1)


class ResponseContractTest(DemoTestCase):
    def test_large_integers_stay_exact_and_quota_must_be_decimal_strings(self):
        state = make_client(
            transport=lambda method, url, headers, body:
            (200, {}, b'{"plans":[{"total_amount":9007199254740993}]}'))
        plans = state.client.plans()['plans']
        self.assertEqual(plans[0]['total_amount'], 9007199254740993)
        self.assertIsInstance(plans[0]['total_amount'], int)

        mock = MockAPI()
        _, _, raw = mock.transport('GET', 'https://mock.invalid/api/partner/subscription',
                                   {'Authorization': 'Bearer ' + mock.subscription_key}, None)
        original = json.loads(raw)
        expired = json.loads(json.dumps(original))
        expired['subscription']['status'] = 'expired'
        expired['quota']['quota_remaining'] = '0'
        expired['quota']['quota_usable'] = False
        del expired['api_key']

        state = make_client(transport=json_transport(expired))
        result = state.client.subscription(mock.subscription_key)
        self.assertNotIn('api_key', result)

        malformed = json.loads(json.dumps(original))
        malformed['quota']['quota_used'] = 250
        state = make_client(transport=json_transport(malformed))
        self.assert_error_code('invalid_response', state.client.subscription, mock.subscription_key)

        leaked = json.loads(json.dumps(expired))
        leaked['api_key'] = 'sk-must-not-be-returned-after-expiry'
        state = make_client(transport=json_transport(leaked))
        self.assert_error_code('invalid_response', state.client.subscription, mock.subscription_key)

    def test_malformed_order_checkout_and_claim_responses_fail_closed(self):
        state = make_client()
        original_mock = state.mock
        order = state.client.create_order(**INTENT)
        for malformed in (
            dict(order, checkout_url='http://mock.invalid/partner/checkout?order_no='
                + order['order_no']),
            dict(order, checkout_url=order['checkout_url'].replace(
                order['order_no'], 'PTO' + 'Z' * 32)),
            dict(order, payment_status='unexpected'),
            dict(order, plan_id=99),
        ):
            state = make_client(transport=json_transport(malformed))
            self.assert_error_code('invalid_response', state.client.create_order, **INTENT)

        state = make_client(transport=json_transport(
            {'order_no': order['order_no'], 'subscription_id': 101,
             'key_version': 1, 'subscription_key': 'not-a-key'}))
        self.assert_error_code('invalid_response', state.client.claim, order['order_no'])

        original_mock.pay(order['order_no'])
        state = make_client(transport=json_transport(
            dict(order, order_no='PTO' + 'Z' * 32)))
        self.assert_error_code('invalid_response', state.client.order, order['order_no'])

    def test_non_cny_catalog_prevents_creation_without_conversion(self):
        methods = []

        def transport(method, url, headers, body):
            methods.append(method)
            return (200, {}, json.dumps(
                {'plans': [{'id': 42, 'enabled': True, 'currency': 'USD'}]}).encode('utf-8'))

        self.assert_error_code(
            'unsupported_currency', run,
            ['flow', '--live', '--allow-write', '--plan-id', '42', '--payment-method', 'alipay',
             '--idempotency-key', INTENT['idempotency_key']],
            {'PARTNER_BASE_URL': 'https://mock.invalid',
             'PARTNER_API_KEY': 'pt_demoOnlyNotARealCredential'},
            log=lambda line: None, live_transport=transport)
        self.assertEqual(methods, ['GET'])


class RedactionTest(DemoTestCase):
    def test_sensitive_output_reveals_buyer_credentials_but_never_merchant_secrets(self):
        data = {'subscription_key': 'sub_' + 'a' * 64, 'api_key': 'sk-demo-key',
                'checkout_url': 'https://mock.invalid/#token=pc_demo',
                'nested': ['pt_merchantSecret']}
        hidden = redact(data)
        self.assertEqual(hidden['subscription_key'], '[REDACTED]')
        self.assertEqual(hidden['checkout_url'], '[REDACTED]')
        visible = redact(data, True)
        self.assertEqual(visible['subscription_key'], data['subscription_key'])
        self.assertEqual(visible['api_key'], data['api_key'])
        self.assertEqual(visible['nested'], ['[REDACTED]'])
        self.assertNotIn('pt_neverPrintThisStack',
                         json.dumps(error_result(RuntimeError('pt_neverPrintThisStack'))))


if __name__ == '__main__':
    unittest.main()
