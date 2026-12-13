"""离线教学 Mock API：仅内存实现，不访问网络、不连接支付网关、不落盘。

日历月算法、数据库锁与平台安全必须在真实平台上验证；本文件只用于演示协议。
"""

import json
import re
from urllib.parse import urlsplit

_ORDER_URL_PATTERN = re.compile(
    r'^/api/partner/v1/subscription-key-orders/(PTO[A-Za-z0-9]{32})(/subscription-key)?$')
_ROTATE_PATTERN = re.compile(r'^/api/partner/v1/subscriptions/([1-9][0-9]*)/key/rotate$')


class MockAPI:
    """内存版订阅 Key API。transport 签名与 demo.py 的客户端传输层一致。"""

    def __init__(self):
        self.partner_api_key = 'pt_demoOnlyNotARealCredential'
        self.subscription_key = 'sub_' + 'a' * 64
        self._plans = [{
            'id': 42, 'title': '离线演示月套餐', 'enabled': True, 'currency': 'CNY',
            'price_amount': 9.99, 'duration_unit': 'month', 'duration_value': 1,
            'quota_reset_period': 'monthly', 'requests_per_minute': 60,
        }]
        self._subscriptions = {100: {
            'id': 100, 'key': self.subscription_key, 'version': 1,
            'end': 1802678400, 'api_key': 'sk-demo-only-not-a-real-model-key',
        }}
        self._orders = {}
        self._intents = {}
        self._rotations = {}
        self._next_subscription = 100
        self._next_order = 0

    # ---- transport 入口 -------------------------------------------------

    def transport(self, method, url, headers, body):
        split = urlsplit(url)
        if split.netloc != 'mock.invalid' or split.query or split.fragment:
            return self._error(400, 'invalid_request')
        bearer = headers.get('Authorization')
        path = split.path
        if method == 'GET' and path == '/api/partner/subscription':
            if 'X-Subscription-Key' in headers:
                return self._error(400, 'invalid_request')
            token = bearer[7:] if isinstance(bearer, str) and bearer.startswith('Bearer ') else None
            subscription = self._find_key(token)
            if token is None or not token.startswith('sub_') or subscription is None:
                return self._error(401, 'invalid_subscription_key')
            return self._json(200, {
                'subscription': {
                    'id': subscription['id'], 'plan_id': 42, 'plan_title': self._plans[0]['title'],
                    'status': 'active', 'start_time': 1800000000, 'end_time': subscription['end'],
                    'requests_per_minute': 60,
                },
                'quota': {
                    'quota_total': '9223372036854775807', 'quota_used': '9007199254740993',
                    'quota_remaining': '9214364837600034814', 'quota_unlimited': False,
                    'quota_usable': True, 'next_reset_time': subscription['end'],
                },
                'api_key': subscription['api_key'],
            })
        if bearer != 'Bearer ' + self.partner_api_key:
            return self._error(401, 'invalid_partner_secret')
        if method == 'GET' and path == '/api/partner/v1/plans':
            return self._json(200, {'plans': self._plans})
        if method == 'POST' and path == '/api/partner/v1/subscription-key-orders':
            return self._create_order(headers, body)
        match = _ORDER_URL_PATTERN.match(path)
        if method == 'GET' and match:
            return self._get_order(headers, match)
        match = _ROTATE_PATTERN.match(path)
        if method == 'POST' and match:
            return self._rotate(headers, int(match.group(1)), body)
        return self._error(404, 'order_not_found')

    # ---- 模拟可信付款与交付（仅内存） -----------------------------------

    def pay(self, order_no):
        order = self._orders.get(order_no)
        if order is None:
            raise ValueError('Unknown mock order')
        if order['fulfillment_status'] == 'fulfilled':
            return
        subscription = self._subscriptions.get(order['target_id'])
        if subscription is not None:
            # 近似值；真实后端按日历月延长。
            subscription['end'] += 30 * 86400
        else:
            self._next_subscription += 1
            subscription_id = self._next_subscription
            subscription = {
                'id': subscription_id, 'key': 'sub_' + ('%x' % subscription_id).rjust(64, '0'),
                'version': 1, 'end': 1802678400,
                'api_key': 'sk-demo-only-subscription-%d' % subscription_id,
            }
            self._subscriptions[subscription_id] = subscription
        order['subscription_id'] = subscription['id']
        order['payment_status'] = 'paid'
        order['fulfillment_status'] = 'fulfilled'

    # ---- 内部实现 -------------------------------------------------------

    def _find_key(self, key):
        for subscription in self._subscriptions.values():
            if subscription['key'] == key:
                return subscription
        return None

    def _create_order(self, headers, body):
        parsed = json.loads(body.decode('utf-8'))
        if not isinstance(parsed, dict) or set(parsed.keys()) != {'plan_id', 'payment_method'}:
            return self._error(400, 'invalid_request')
        if parsed['plan_id'] != 42:
            return self._error(404, 'plan_not_found')
        renewal = headers.get('X-Subscription-Key')
        target = self._find_key(renewal) if renewal is not None else None
        if renewal is not None and target is None:
            return self._error(401, 'invalid_subscription_key')
        canonical = json.dumps(
            [parsed['plan_id'], parsed['payment_method'], (target or {}).get('id', 0)],
            separators=(',', ':'))
        key = headers.get('Idempotency-Key')
        intent = self._intents.get(key)
        if intent is not None:
            if intent['canonical'] == canonical:
                return self._json(200, self._order_dto(self._orders[intent['order_no']], True))
            return self._error(409, 'idempotency_conflict')
        self._next_order += 1
        order_no = 'PTO' + str(self._next_order).zfill(32)
        order = {
            'order_no': order_no, 'plan_id': 42, 'plan_title': self._plans[0]['title'],
            'amount': '9.99', 'currency': 'CNY', 'payment_method': parsed['payment_method'],
            'payment_status': 'pending', 'fulfillment_status': 'not_ready',
            'created_at': 1800000000, 'expires_at': 1800001800,
            'target_id': (target or {}).get('id'),
        }
        self._orders[order_no] = order
        self._intents[key] = {'canonical': canonical, 'order_no': order_no}
        return self._json(201, self._order_dto(order, True))

    def _get_order(self, headers, match):
        if 'X-Subscription-Key' in headers:
            return self._error(400, 'invalid_request')
        order = self._orders.get(match.group(1))
        if order is None:
            return self._error(404, 'order_not_found')
        if not match.group(2):
            return self._json(200, self._order_dto(order))
        if order['payment_status'] != 'paid' or order['fulfillment_status'] != 'fulfilled':
            return self._error(409, 'subscription_key_not_ready')
        subscription = self._subscriptions[order['subscription_id']]
        return self._json(200, {
            'order_no': order['order_no'], 'subscription_id': subscription['id'],
            'subscription_key': subscription['key'], 'key_version': subscription['version'],
        })

    def _rotate(self, headers, subscription_id, body):
        if 'X-Subscription-Key' in headers:
            return self._error(400, 'invalid_request')
        subscription = self._subscriptions.get(subscription_id)
        if subscription is None:
            return self._error(404, 'subscription_not_found')
        parsed = json.loads(body.decode('utf-8'))
        key = headers.get('Idempotency-Key')
        canonical = json.dumps([subscription['id'], parsed.get('expected_version')],
                               separators=(',', ':'))
        previous = self._rotations.get(key)
        if previous is not None and previous['canonical'] != canonical:
            return self._error(409, 'idempotency_conflict')
        expected = previous['version'] if previous is not None else parsed.get('expected_version')
        if expected != subscription['version']:
            return self._error(409, 'subscription_key_changed')
        if previous is None:
            subscription['version'] += 1
            subscription['key'] = 'sub_' + ('%x%x' % (subscription['id'], subscription['version'])).rjust(64, '0')
            self._rotations[key] = {'canonical': canonical, 'version': subscription['version']}
        return self._json(200, {
            'subscription_id': subscription['id'], 'subscription_key': subscription['key'],
            'key_version': subscription['version'],
        })

    def _order_dto(self, order, include_checkout=False):
        dto = dict(order)
        dto.pop('target_id', None)
        if include_checkout:
            dto['checkout_url'] = ('https://mock.invalid/partner/checkout?order_no=%s#token=pc_%s'
                                   % (dto['order_no'], 'm' * 64))
        return dto

    def _json(self, status, data):
        payload = json.dumps(data, separators=(',', ':')).encode('utf-8')
        return status, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'}, payload

    def _error(self, status, code):
        return self._json(status, {'error': {'code': code, 'message': 'offline mock'},
                                   'request_id': 'mock-request'})
