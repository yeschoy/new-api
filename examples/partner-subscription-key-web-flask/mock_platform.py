"""离线 Mock 平台：在内存中模拟订阅 Key API，不访问网络、不扣款。

只用于本示例的本地演示和测试；真实的日历月续期、数据库锁、支付回调以平台为准。
"""

import json
import re
import time
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlsplit

_ORDER_PATH = re.compile(
    r'^/api/partner/v1/subscription-key-orders/(PTO[A-Za-z0-9]{32})(/subscription-key)?$')
_ROTATE_PATH = re.compile(r'^/api/partner/v1/subscriptions/([1-9][0-9]*)/key/rotate$')
QUOTA_PER_UNIT = 500000


def _cny(quota):
    value = (Decimal(quota) / Decimal(QUOTA_PER_UNIT)).quantize(Decimal('0.000001'), ROUND_HALF_UP)
    return '%.6f' % value


def _conversion(total):
    return {'currency': 'CNY', 'available': True,
            'total': None if total == 0 else _cny(total), 'unlimited': total == 0,
            'quota_per_unit': str(QUOTA_PER_UNIT), 'usd_to_cny_rate': '1',
            'scale': 6, 'rounding': 'half_away_from_zero'}


class MockPlatform:
    partner_api_key = 'pt_mockOnlyNotARealCredential'

    def __init__(self, now=time.time):
        self._now = now
        self.plans = [
            {'id': 42, 'title': '标准月套餐', 'subtitle': '每月 30 元额度', 'enabled': True,
             'currency': 'CNY', 'price_amount': 29.9, 'duration_unit': 'month',
             'duration_value': 1, 'quota_reset_period': 'monthly', 'total_amount': 15000000,
             'requests_per_minute': 60},
            {'id': 43, 'title': '不限量月套餐', 'subtitle': '不限额度', 'enabled': True,
             'currency': 'CNY', 'price_amount': 199, 'duration_unit': 'month',
             'duration_value': 1, 'quota_reset_period': 'monthly', 'total_amount': 0,
             'requests_per_minute': 120},
            {'id': 44, 'title': '历史美元套餐（不可购买）', 'subtitle': '', 'enabled': True,
             'currency': 'USD', 'price_amount': 9.99, 'duration_unit': 'month',
             'duration_value': 1, 'quota_reset_period': 'monthly', 'total_amount': 5000000,
             'requests_per_minute': 60},
        ]
        for plan in self.plans:
            plan['quota_cny'] = _conversion(plan['total_amount'])
        self.subscriptions = {}
        self.orders = {}
        self._intents = {}
        self._rotations = {}
        self._next_subscription = 100
        self._next_order = 0

    # ---- 模拟“可信支付回调 + 平台交付” ------------------------------------

    def pay(self, order_no):
        order = self.orders[order_no]
        if order['fulfillment_status'] == 'fulfilled':
            return
        target = self.subscriptions.get(order['_target'])
        now = int(self._now())
        if target:
            target['end'] = max(target['end'], now) + 30 * 86400  # 近似值，平台按日历月
        else:
            self._next_subscription += 1
            sid = self._next_subscription
            target = {'id': sid, 'plan_id': order['plan_id'], 'version': 1,
                      'key': 'sub_' + ('%x' % sid).rjust(64, '0'),
                      'start': now, 'end': now + 30 * 86400,
                      'api_key': 'sk-mock-model-key-%d' % sid}
            self.subscriptions[sid] = target
        order.update(payment_status='paid', fulfillment_status='fulfilled',
                     subscription_id=target['id'])

    # ---- transport：与 partner_client 的传输层签名一致 --------------------

    def transport(self, method, url, headers, body):
        parts = urlsplit(url)
        if parts.query or parts.fragment:
            return self._error(400, 'invalid_request')
        auth = headers.get('Authorization', '')
        path = parts.path
        if method == 'GET' and path == '/api/partner/subscription':
            sub = self._by_key(auth[len('Bearer '):])
            if not auth.startswith('Bearer sub_') or not sub or 'X-Subscription-Key' in headers:
                return self._error(401, 'invalid_subscription_key')
            return self._json(200, self._subscription_view(sub))
        if auth != 'Bearer ' + self.partner_api_key:
            return self._error(401, 'invalid_partner_secret')
        if method == 'GET' and path == '/api/partner/v1/plans':
            return self._json(200, {'plans': self.plans})
        if method == 'POST' and path == '/api/partner/v1/subscription-key-orders':
            return self._create_order(headers, json.loads(body))
        match = _ORDER_PATH.match(path)
        if method == 'GET' and match:
            order = self.orders.get(match.group(1))
            if not order:
                return self._error(404, 'order_not_found')
            if not match.group(2):
                return self._json(200, self._order_view(order))
            if order['payment_status'] != 'paid' or order['fulfillment_status'] != 'fulfilled':
                return self._error(409, 'subscription_key_not_ready')
            sub = self.subscriptions[order['subscription_id']]
            return self._json(200, {'order_no': order['order_no'], 'subscription_id': sub['id'],
                                    'subscription_key': sub['key'], 'key_version': sub['version']})
        match = _ROTATE_PATH.match(path)
        if method == 'POST' and match:
            return self._rotate(int(match.group(1)), headers, json.loads(body))
        return self._error(404, 'order_not_found')

    # ---- 内部实现 ---------------------------------------------------------

    def _by_key(self, key):
        return next((s for s in self.subscriptions.values() if s['key'] == key), None)

    def _create_order(self, headers, body):
        if set(body) != {'plan_id', 'payment_method'}:
            return self._error(400, 'invalid_request')
        plan = next((p for p in self.plans if p['id'] == body['plan_id']), None)
        if not plan:
            return self._error(404, 'plan_not_found')
        if plan['currency'] != 'CNY':
            return self._error(400, 'unsupported_currency')
        renewal = headers.get('X-Subscription-Key')
        target = self._by_key(renewal) if renewal is not None else None
        if renewal is not None and not target:
            return self._error(401, 'invalid_subscription_key')
        if target and target['plan_id'] != plan['id']:
            return self._error(404, 'subscription_not_found')
        canonical = (plan['id'], body['payment_method'], target['id'] if target else 0)
        key = headers.get('Idempotency-Key', '')
        intent = self._intents.get(key)
        if intent:
            if intent[0] != canonical:
                return self._error(409, 'idempotency_conflict')
            return self._json(200, self._order_view(self.orders[intent[1]], checkout=True))
        self._next_order += 1
        now = int(self._now())
        order_no = 'PTO' + str(self._next_order).zfill(32)
        self.orders[order_no] = {
            'order_no': order_no, 'plan_id': plan['id'], 'plan_title': plan['title'],
            'amount': '%.2f' % plan['price_amount'], 'currency': 'CNY',
            'payment_method': body['payment_method'], 'payment_status': 'pending',
            'fulfillment_status': 'not_ready', 'created_at': now, 'expires_at': now + 300,
            '_target': target['id'] if target else None}
        self._intents[key] = (canonical, order_no)
        return self._json(201, self._order_view(self.orders[order_no], checkout=True))

    def _rotate(self, sid, headers, body):
        sub = self.subscriptions.get(sid)
        if not sub:
            return self._error(404, 'subscription_not_found')
        key = headers.get('Idempotency-Key', '')
        previous = self._rotations.get(key)
        if previous and previous[0] != body.get('expected_version'):
            return self._error(409, 'idempotency_conflict')
        if previous:
            if previous[1] != sub['version']:
                return self._error(409, 'subscription_key_changed')
        elif body.get('expected_version') != sub['version']:
            return self._error(409, 'subscription_key_changed')
        else:
            sub['version'] += 1
            sub['key'] = 'sub_' + ('%x%x' % (sid, sub['version'])).rjust(64, '0')
            self._rotations[key] = (body['expected_version'], sub['version'])
        return self._json(200, {'subscription_id': sid, 'subscription_key': sub['key'],
                                'key_version': sub['version']})

    def _subscription_view(self, sub):
        plan = next(p for p in self.plans if p['id'] == sub['plan_id'])
        total, used = plan['total_amount'], 16008
        active = sub['end'] > self._now()
        remaining = max(total - used, 0) if active and total else 0
        view = {
            'subscription': {'id': sub['id'], 'plan_id': plan['id'], 'plan_title': plan['title'],
                             'status': 'active' if active else 'expired',
                             'start_time': sub['start'], 'end_time': sub['end'],
                             'requests_per_minute': plan['requests_per_minute']},
            'quota': {'quota_total': str(total), 'quota_used': str(used),
                      'quota_remaining': str(remaining), 'quota_unlimited': total == 0,
                      'quota_usable': active and (total == 0 or remaining > 0),
                      'next_reset_time': sub['end']},
            'quota_cny': dict(_conversion(total), used=_cny(used),
                              remaining=None if total == 0 and active else _cny(remaining),
                              usable=active and (total == 0 or remaining > 0)),
        }
        if active:
            view['api_key'] = sub['api_key']
        return view

    def _order_view(self, order, checkout=False):
        view = {k: v for k, v in order.items() if not k.startswith('_')}
        if checkout:
            view['checkout_url'] = ('https://mock.invalid/partner/checkout?order_no=%s#token=pc_%s'
                                    % (order['order_no'], 'm' * 64))
        return view

    @staticmethod
    def _json(status, data):
        return status, {'Content-Type': 'application/json'}, json.dumps(data).encode('utf-8')

    def _error(self, status, code):
        return self._json(status, {'error': {'code': code, 'message': 'mock'},
                                   'request_id': 'mock-request-id'})
