"""Flask 接入示例测试（mock 平台，无网络、无真实凭证、无付款）。

运行：python -m unittest discover -s examples/partner-subscription-key-web-flask -p 'test_*.py'
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app  # noqa: E402
from partner_client import PartnerAPIError, PartnerClient  # noqa: E402


class FlaskExampleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app({'PARTNER_MODE': 'mock',
                               'DATABASE_PATH': os.path.join(self.tmp.name, 'db.sqlite3'),
                               'PAYMENT_METHODS': 'alipay,wxpay'})
        self.mock = self.app.extensions['partner_mock']
        self.client = self.app.extensions['partner_client']
        self.calls = []
        original = self.client._transport

        def recording(method, url, headers, body):
            self.calls.append((method, url, dict(headers), body))
            return original(method, url, headers, body)

        self.client._transport = recording
        self.http = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, user_id='user-1001', http=None):
        resp = (http or self.http).post('/api/login', json={'user_id': user_id})
        self.assertEqual(resp.status_code, 200)

    def buy(self, plan_id=42, method='alipay'):
        return self.http.post('/api/purchases', json={'plan_id': plan_id, 'payment_method': method})

    def test_requires_login_and_json_posts(self):
        self.assertEqual(self.http.get('/api/plans').status_code, 401)
        self.assertEqual(self.http.post('/api/login', data='user_id=x').status_code, 415)

    def test_plans_only_lists_purchasable_cny_plans(self):
        self.login()
        plans = self.http.get('/api/plans').get_json()['plans']
        self.assertEqual([p['id'] for p in plans], [42, 43])
        self.assertEqual(plans[0]['quota_cny']['total'], '30.000000')

    def test_full_purchase_flow_claims_key_and_shows_subscription(self):
        self.login()
        resp = self.buy()
        self.assertEqual(resp.status_code, 201)
        purchase = resp.get_json()['purchase']
        self.assertEqual(purchase['state'], 'awaiting_payment')
        self.assertTrue(purchase['checkout_url'].startswith('https://mock.invalid/partner/checkout'))
        self.assertNotIn('idempotency_key', purchase)
        # 未付款：刷新只读，不领钥
        self.assertEqual(self.http.get('/api/purchases/%d' % purchase['id'])
                         .get_json()['purchase']['state'], 'awaiting_payment')
        self.assertIsNone(self.http.get('/api/subscription').get_json()['subscription'])
        self.mock.pay(purchase['order_no'])
        done = self.http.get('/api/purchases/%d' % purchase['id']).get_json()['purchase']
        self.assertEqual(done['state'], 'completed')
        self.assertIsNone(done['checkout_url'])
        sub = self.http.get('/api/subscription').get_json()
        self.assertEqual(sub['subscription']['id'], 101)
        self.assertEqual(sub['api_key'], 'sk-mock-model-key-101')
        self.assertTrue(sub['can_renew'])
        # 平台调用不含买家身份字段
        create_call = next(c for c in self.calls if c[0] == 'POST')
        self.assertEqual(create_call[3], b'{"plan_id":42,"payment_method":"alipay"}')
        self.assertNotIn('X-Subscription-Key', create_call[2])

    def test_other_user_cannot_see_purchase_or_subscription(self):
        self.login('alice')
        purchase = self.buy().get_json()['purchase']
        self.mock.pay(purchase['order_no'])
        self.http.get('/api/purchases/%d' % purchase['id'])
        other = self.app.test_client()
        self.login('bob', http=other)
        self.assertEqual(other.get('/api/purchases/%d' % purchase['id']).status_code, 404)
        self.assertEqual(other.post('/api/mock/pay/%d' % purchase['id'], json={}).status_code, 404)
        self.assertIsNone(other.get('/api/subscription').get_json()['subscription'])
        self.assertEqual(other.get('/api/purchases').get_json()['purchases'], [])

    def test_timeout_keeps_idempotency_key_and_retry_returns_same_order(self):
        self.login()
        working = self.client._transport
        state = {'fail': True}

        def flaky(method, url, headers, body):
            response = working(method, url, headers, body)  # 平台已经建单
            if method == 'POST' and state['fail']:
                state['fail'] = False
                raise TimeoutError('response lost')
            return response

        self.client._transport = flaky
        resp = self.buy()
        self.assertEqual(resp.status_code, 503)
        purchase = resp.get_json()['purchase']
        self.assertEqual(purchase['state'], 'submit_failed')
        self.assertEqual(resp.get_json()['error']['code'], 'network_error')
        retry = self.http.post('/api/purchases/%d/retry' % purchase['id'], json={})
        self.assertEqual(retry.status_code, 201)
        posts = [c for c in self.calls if c[0] == 'POST']
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0][2]['Idempotency-Key'], posts[1][2]['Idempotency-Key'])
        self.assertEqual(len(self.mock.orders), 1)
        self.assertEqual(retry.get_json()['purchase']['order_no'], next(iter(self.mock.orders)))

    def test_rejected_order_is_not_retryable(self):
        self.login()
        working = self.client._transport

        def reject_post(method, url, headers, body):
            if method == 'POST':
                return 409, {}, (b'{"error":{"code":"idempotency_conflict","message":"pt_secret"},'
                                 b'"request_id":"r-1"}')
            return working(method, url, headers, body)

        self.client._transport = reject_post
        resp = self.buy()
        self.assertEqual(resp.status_code, 409)
        self.assertNotIn('pt_secret', resp.get_data(as_text=True))
        purchase = resp.get_json()['purchase']
        self.assertEqual(purchase['state'], 'rejected')
        retry = self.http.post('/api/purchases/%d/retry' % purchase['id'], json={})
        self.assertEqual(retry.status_code, 409)
        self.assertEqual(retry.get_json()['error']['code'], 'not_retryable')

    def test_renewal_reuses_subscription_and_sends_current_key(self):
        self.login()
        first = self.buy().get_json()['purchase']
        self.mock.pay(first['order_no'])
        self.http.get('/api/purchases/%d' % first['id'])
        before = self.http.get('/api/subscription').get_json()['subscription']['end_time']
        resp = self.http.post('/api/subscription/renew', json={'payment_method': 'alipay'})
        self.assertEqual(resp.status_code, 201)
        renewal = resp.get_json()['purchase']
        self.assertEqual(renewal['kind'], 'renewal')
        post = [c for c in self.calls if c[0] == 'POST'][-1]
        self.assertEqual(post[2]['X-Subscription-Key'], self.mock.subscriptions[101]['key'])
        self.mock.pay(renewal['order_no'])
        self.assertEqual(self.http.get('/api/purchases/%d' % renewal['id'])
                         .get_json()['purchase']['state'], 'completed')
        after = self.http.get('/api/subscription').get_json()
        self.assertEqual(after['subscription']['id'], 101)
        self.assertEqual(after['subscription']['end_time'], before + 30 * 86400)
        self.assertEqual(len(self.mock.subscriptions), 1)

    def test_rotate_updates_stored_key_and_recovers_when_already_rotated(self):
        self.login()
        purchase = self.buy().get_json()['purchase']
        self.mock.pay(purchase['order_no'])
        self.http.get('/api/purchases/%d' % purchase['id'])
        old_key = self.mock.subscriptions[101]['key']
        self.assertEqual(self.http.post('/api/subscription/rotate', json={}).get_json(),
                         {'key_version': 2})
        self.assertNotEqual(self.mock.subscriptions[101]['key'], old_key)
        self.assertEqual(self.http.get('/api/subscription').status_code, 200)
        # 平台侧被别处再次轮换：本地版本落后，示例通过原订单领取当前 Key
        self.client.rotate_subscription_key(101, 2, 'external-rotation-000001')
        self.assertEqual(self.http.post('/api/subscription/rotate', json={}).get_json(),
                         {'key_version': 3})
        self.assertEqual(self.http.get('/api/subscription').status_code, 200)

    def test_platform_errors_do_not_leak_upstream_text(self):
        self.login()
        self.client._transport = lambda *a: (429, {'Retry-After': '7'},
                                             b'{"error":{"code":"rate_limited","message":'
                                             b'"pt_leak"},"request_id":"req-9"}')
        resp = self.http.get('/api/plans')
        self.assertEqual(resp.status_code, 429)
        body = resp.get_data(as_text=True)
        self.assertNotIn('pt_leak', body)
        self.assertEqual(resp.get_json()['request_id'], 'req-9')

    def test_invalid_input_and_unknown_plan(self):
        self.login()
        self.assertEqual(self.buy(method='bitcoin').status_code, 400)
        self.assertEqual(self.buy(plan_id='42').status_code, 400)
        self.assertEqual(self.buy(plan_id=44).status_code, 404)  # USD 套餐不可购
        self.assertEqual(self.http.post('/api/purchases/999/retry', json={}).status_code, 404)

    def test_index_page_and_security_headers(self):
        resp = self.http.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('示例商户', resp.get_data(as_text=True))
        self.assertEqual(resp.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(self.http.get('/api/config').headers['Cache-Control'], 'no-store')


class PartnerClientTest(unittest.TestCase):
    def test_rejects_bad_configuration(self):
        for url in ('http://x.example', 'https://x.example/api', 'https://x.example?a', ''):
            with self.assertRaises(ValueError):
                PartnerClient(url, 'pt_abc')
        with self.assertRaises(ValueError):
            PartnerClient('https://x.example', 'sk-wrong')

    def test_redirect_and_non_json_are_network_errors(self):
        for response in ((302, {'Location': 'https://evil.example'}, b''),
                         (200, {}, b'<html>')):
            client = PartnerClient('https://x.example', 'pt_abc',
                                   transport=lambda *a, r=response: r)
            with self.assertRaises(PartnerAPIError) as caught:
                client.list_plans()
            self.assertEqual(caught.exception.code, 'network_error')
            self.assertTrue(caught.exception.retryable)


if __name__ == '__main__':
    unittest.main()
