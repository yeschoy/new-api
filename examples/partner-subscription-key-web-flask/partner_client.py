"""野菜 API 订阅 Key 接口的 Python 客户端（仅标准库）。

可以直接复制到你们的后端项目中使用。只能在服务端调用：
商户密钥 pt_ 绝不能出现在浏览器、App 或日志里。
"""

import json
import re
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlsplit

ORDER_NO_RE = re.compile(r'^PTO[A-Za-z0-9]{32}$')
SUBSCRIPTION_KEY_RE = re.compile(r'^sub_[0-9a-f]{64}$')
IDEMPOTENCY_KEY_RE = re.compile(r'^[A-Za-z0-9_-]{16,64}$')
_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')

KNOWN_ERROR_CODES = frozenset((
    'invalid_request', 'unsupported_currency', 'invalid_partner_secret',
    'invalid_subscription_key', 'integration_mode_mismatch', 'account_disabled',
    'plan_not_found', 'order_not_found', 'subscription_not_found',
    'subscription_key_not_found', 'subscription_key_not_ready', 'credential_unavailable',
    'idempotency_conflict', 'subscription_key_changed', 'rate_limited',
    'payment_unavailable', 'subscription_key_unavailable', 'server_error',
))

# 这些错误表示“结果不确定或暂时不可用”：必须用原参数、原幂等键重试，不能换新键。
RETRYABLE_CODES = frozenset((
    'network_error', 'rate_limited', 'payment_unavailable', 'server_error',
))


class PartnerAPIError(Exception):
    """平台返回错误或请求失败。只保存安全字段，不保存上游原文。"""

    def __init__(self, code, http_status=None, request_id=None, retry_after=None):
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.request_id = request_id
        self.retry_after = retry_after

    @property
    def retryable(self):
        return self.code in RETRYABLE_CODES or (self.http_status or 0) >= 500


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 带鉴权头的请求不能跟随跳转到其他地址


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method, url, headers, body, timeout=15):
    """默认传输层：单次请求、15 秒超时、不跟随重定向、不自动重试。"""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


class PartnerClient:
    """订阅 Key API 客户端。transport 可替换（测试 / mock / 换成 requests）。"""

    def __init__(self, base_url, partner_api_key, transport=None):
        parts = urlsplit(base_url or '')
        if (parts.scheme != 'https' or not parts.netloc or parts.username or parts.password
                or parts.path not in ('', '/') or '?' in base_url or '#' in base_url):
            raise ValueError('PARTNER_BASE_URL 必须是 HTTPS 根地址，例如 https://platform.example')
        if not re.match(r'^pt_[A-Za-z0-9]+$', partner_api_key or ''):
            raise ValueError('PARTNER_API_KEY 必须是 pt_ 开头的商户密钥')
        self.origin = 'https://' + parts.netloc
        self._partner_api_key = partner_api_key
        self._transport = transport or urllib_transport

    # ---- 底层请求 --------------------------------------------------------

    def _request(self, method, path, bearer, body=None, idempotency_key=None,
                 renewal_subscription_key=None):
        headers = {'Accept': 'application/json', 'Authorization': 'Bearer ' + bearer}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, separators=(',', ':')).encode('utf-8')
        if idempotency_key is not None:
            headers['Idempotency-Key'] = idempotency_key
        if renewal_subscription_key is not None:
            headers['X-Subscription-Key'] = renewal_subscription_key
        try:
            status, resp_headers, raw = self._transport(method, self.origin + path, headers, data)
            payload = json.loads(raw.decode('utf-8')) if raw else None
        except Exception:
            # 连接失败 / 超时 / 非 JSON：结果不确定，调用方需按原参数重试。
            raise PartnerAPIError('network_error')
        if 200 <= status < 300 and isinstance(payload, dict):
            return payload
        if 200 <= status < 300 or 300 <= status < 400:
            raise PartnerAPIError('network_error', http_status=status)
        code, request_id = 'upstream_error', None
        if isinstance(payload, dict):
            err = payload.get('error')
            if isinstance(err, dict) and err.get('code') in KNOWN_ERROR_CODES:
                code = err['code']
            rid = payload.get('request_id')
            if isinstance(rid, str) and _REQUEST_ID_RE.match(rid):
                request_id = rid
        retry_after = None
        for name, value in (resp_headers or {}).items():
            if name.lower() == 'retry-after' and str(value).isdigit():
                retry_after = int(value)
        raise PartnerAPIError(code, http_status=status, request_id=request_id,
                              retry_after=retry_after)

    # ---- 商户接口（pt_） --------------------------------------------------

    def list_plans(self):
        """GET /api/partner/v1/plans → 本商户启用的套餐列表。"""
        result = self._request('GET', '/api/partner/v1/plans', self._partner_api_key)
        plans = result.get('plans')
        if not isinstance(plans, list):
            raise PartnerAPIError('invalid_response')
        return plans

    def create_order(self, plan_id, payment_method, idempotency_key,
                     renewal_subscription_key=None):
        """POST /api/partner/v1/subscription-key-orders。

        新购不传 renewal_subscription_key；续费传当前 sub_。
        首次创建 HTTP 201，相同幂等键 + 相同参数重放 HTTP 200（返回原订单、原付款链接）。
        """
        if not IDEMPOTENCY_KEY_RE.match(idempotency_key or ''):
            raise ValueError('幂等键必须是 16–64 位字母、数字、- 或 _')
        if renewal_subscription_key is not None and not SUBSCRIPTION_KEY_RE.match(
                renewal_subscription_key):
            raise ValueError('续费需要合法的 sub_ 订阅 Key')
        order = self._request(
            'POST', '/api/partner/v1/subscription-key-orders', self._partner_api_key,
            body={'plan_id': plan_id, 'payment_method': payment_method},
            idempotency_key=idempotency_key,
            renewal_subscription_key=renewal_subscription_key)
        _check_order(order)
        _check_checkout_url(order)
        return order

    def get_order(self, order_no):
        """GET /api/partner/v1/subscription-key-orders/{order_no}（只读，不含付款链接）。"""
        _check_order_no(order_no)
        order = self._request('GET', '/api/partner/v1/subscription-key-orders/' + order_no,
                              self._partner_api_key)
        _check_order(order, order_no)
        return order

    def claim_subscription_key(self, order_no):
        """GET .../{order_no}/subscription-key，仅 paid + fulfilled 后可调用。"""
        _check_order_no(order_no)
        result = self._request(
            'GET', '/api/partner/v1/subscription-key-orders/%s/subscription-key' % order_no,
            self._partner_api_key)
        if (result.get('order_no') != order_no
                or not SUBSCRIPTION_KEY_RE.match(str(result.get('subscription_key', '')))
                or not isinstance(result.get('subscription_id'), int)
                or not isinstance(result.get('key_version'), int)):
            raise PartnerAPIError('invalid_response')
        return result

    def rotate_subscription_key(self, subscription_id, expected_version, idempotency_key):
        """POST /api/partner/v1/subscriptions/{id}/key/rotate，旧 sub_ 随即失效。"""
        if not IDEMPOTENCY_KEY_RE.match(idempotency_key or ''):
            raise ValueError('幂等键必须是 16–64 位字母、数字、- 或 _')
        return self._request(
            'POST', '/api/partner/v1/subscriptions/%d/key/rotate' % int(subscription_id),
            self._partner_api_key, body={'expected_version': expected_version},
            idempotency_key=idempotency_key)

    # ---- 买家接口（sub_，不带商户密钥） ----------------------------------

    def get_subscription(self, subscription_key):
        """GET /api/partner/subscription → 订阅、额度、quota_cny、模型 Key（api_key）。"""
        if not SUBSCRIPTION_KEY_RE.match(subscription_key or ''):
            raise ValueError('需要合法的 sub_ 订阅 Key')
        result = self._request('GET', '/api/partner/subscription', subscription_key)
        if not isinstance(result.get('subscription'), dict) or not isinstance(
                result.get('quota'), dict):
            raise PartnerAPIError('invalid_response')
        return result


def _check_order_no(order_no):
    if not ORDER_NO_RE.match(order_no or ''):
        raise ValueError('订单号格式不正确')


def _check_order(order, expected_order_no=None):
    if (not ORDER_NO_RE.match(str(order.get('order_no', '')))
            or (expected_order_no and order['order_no'] != expected_order_no)
            or order.get('payment_status') not in ('pending', 'paid', 'failed', 'expired')
            or order.get('fulfillment_status') not in (
                'not_ready', 'pending', 'fulfilled', 'failed_retryable')):
        raise PartnerAPIError('invalid_response')


def _check_checkout_url(order):
    url = order.get('checkout_url')
    parts = urlsplit(url) if isinstance(url, str) else None
    ok = bool(parts and parts.scheme == 'https' and parts.path == '/partner/checkout'
              and parse_qsl(parts.query) == [('order_no', order['order_no'])]
              and re.match(r'^token=pc_[A-Za-z0-9]+$', parts.fragment))
    if not ok:
        raise PartnerAPIError('invalid_response')
