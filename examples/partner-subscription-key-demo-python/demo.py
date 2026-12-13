#!/usr/bin/env python3
"""订阅 Key API 命令行 Demo（Python 3.9+，仅标准库，无需 pip 安装）。

默认离线 mock：不访问网络、不读取真实凭证、不扣款。加 --live 才访问真实接口；
真实下单/轮换还需显式 --allow-write。接口契约：
docs/partner-subscription-key-api.zh-CN.md 与 docs/openapi/partner-subscription-key.openapi.json。
"""

import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlsplit

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from mock_api import MockAPI  # 路径引导必须在导入前执行

ORDER_PATTERN = re.compile(r'^PTO[A-Za-z0-9]{32}$')
SUBSCRIPTION_KEY_PATTERN = re.compile(r'^sub_[0-9a-f]{64}$')
IDEMPOTENCY_PATTERN = re.compile(r'^[A-Za-z0-9_-]{16,64}$')
MERCHANT_KEY_PATTERN = re.compile(r'^pt_[A-Za-z0-9]+$')
REQUEST_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
RETRY_AFTER_PATTERN = re.compile(r'^\d{1,6}$')
QUOTA_AMOUNT_PATTERN = re.compile(r'^(0|[1-9][0-9]*)$')
CHECKOUT_FRAGMENT_PATTERN = re.compile(r'^token=pc_[A-Za-z0-9]{64}$')

ORDERS_PATH = '/api/partner/v1/subscription-key-orders'
MAX_SAFE_INTEGER = 9007199254740991

ERROR_CODES = frozenset((
    'invalid_request', 'unsupported_currency', 'invalid_partner_secret',
    'invalid_subscription_key', 'integration_mode_mismatch', 'account_disabled',
    'plan_not_found', 'order_not_found', 'subscription_not_found',
    'subscription_key_not_found', 'subscription_key_not_ready', 'credential_unavailable',
    'idempotency_conflict', 'subscription_key_changed', 'rate_limited',
    'payment_unavailable', 'subscription_key_unavailable', 'server_error',
))
PAYMENT_STATUSES = frozenset(('pending', 'paid', 'expired', 'failed'))
FULFILLMENT_STATUSES = frozenset(('not_ready', 'pending', 'fulfilled', 'failed_retryable'))
REDACTED_FIELDS = frozenset(('subscription_key', 'api_key', 'checkout_url'))


class DemoError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = dict(details) if details else {}
 

def require_value(valid, message, code='invalid_arguments'):
    if not valid:
        raise DemoError(code, message)


def positive_integer(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0 < value <= MAX_SAFE_INTEGER
    if isinstance(value, float):
        return value.is_integer() and 0 < value <= MAX_SAFE_INTEGER
    return False


def require_subscription_key(key):
    require_value(isinstance(key, str) and SUBSCRIPTION_KEY_PATTERN.match(key) is not None,
                  '请通过 SUBSCRIPTION_KEY 设置当前 sub_ 凭证', 'invalid_subscription_key')


def require_idempotency(key):
    require_value(isinstance(key, str) and IDEMPOTENCY_PATTERN.match(key) is not None,
                  '请显式指定 16–64 位字母、数字、- 或 _ 组成的 --idempotency-key')


def require_order(order, expected_order_no=None):
    require_value(
        isinstance(order, dict)
        and isinstance(order.get('order_no'), str)
        and ORDER_PATTERN.match(order['order_no']) is not None
        and (expected_order_no is None or order['order_no'] == expected_order_no)
        and order.get('payment_status') in PAYMENT_STATUSES
        and order.get('fulfillment_status') in FULFILLMENT_STATUSES,
        '订单响应不符合当前 API 契约', 'invalid_response')
    return order


def require_checkout(order):
    parsed = urlsplit(order.get('checkout_url')) if isinstance(order.get('checkout_url'), str) else None
    valid = (parsed is not None and parsed.scheme == 'https' and parsed.username is None
             and parsed.password is None and parsed.path == '/partner/checkout')
    if valid:
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        valid = len(pairs) == 1 and pairs[0] == ('order_no', order.get('order_no'))
    if valid:
        valid = CHECKOUT_FRAGMENT_PATTERN.match(parsed.fragment) is not None
    require_value(valid,
                  '平台未返回合法收银台地址，请确认部署；原参数和原幂等键必须保留', 'invalid_response')
    # 平台可使用独立收银台域名；本 Demo 不改写、不自动打开该地址。


def redact(value, show_secrets=False):
    if isinstance(value, str):
        without_merchant = re.sub(r'pt_[A-Za-z0-9_-]+', '[REDACTED]', value)
        if show_secrets:
            return without_merchant
        return re.sub(r'(?:sub_|pc_)[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]+', '[REDACTED]', without_merchant)
    if isinstance(value, list):
        return [redact(item, show_secrets) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not show_secrets and key in REDACTED_FIELDS:
                result[key] = '[REDACTED]'
            else:
                result[key] = redact(item, show_secrets)
        return result
    return value


def error_result(error):
    if isinstance(error, DemoError):
        payload = dict(error.details)
        payload['error'] = {'code': error.code, 'message': str(error)}
    else:
        payload = {'error': {'code': 'demo_failed',
                             'message': 'Demo 执行失败；未输出原始异常以避免泄露凭证'}}
    return redact(payload)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def default_transport(method, url, headers, body):
    """真实模式传输层：单次请求、禁用重定向、15 秒超时，无自动重试。"""
    request = urllib.request.Request(url, data=body, method=method)
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with _OPENER.open(request, timeout=15) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        response_headers = getattr(exc, 'headers', None) or {}
        return exc.code, dict(response_headers), exc.read()


class PartnerClient:
    def __init__(self, base_url, partner_api_key='', allow_writes=False, transport=None):
        split = urlsplit(base_url) if isinstance(base_url, str) else None
        require_value(
            split is not None and split.scheme == 'https' and split.username is None
            and split.password is None and split.path in ('', '/')
            and '?' not in base_url and '#' not in base_url,
            'PARTNER_BASE_URL 必须为 HTTPS 根地址，不能包含路径、凭证、query 或 fragment')
        self.origin = split.scheme + '://' + split.netloc
        self.partner_api_key = partner_api_key
        self.allow_writes = allow_writes
        self._transport = transport or default_transport

    def _request(self, method, path, body=None, idempotency_key=None,
                 renewal_key=None, buyer_key=None):
        if method != 'GET':
            require_value(self.allow_writes,
                          '真实下单/换钥默认关闭；确认后显式添加 --allow-write', 'read_only')
            require_idempotency(idempotency_key)
        if buyer_key is not None:
            require_subscription_key(buyer_key)
        else:
            require_value(
                isinstance(self.partner_api_key, str)
                and MERCHANT_KEY_PATTERN.match(self.partner_api_key) is not None,
                '请通过 PARTNER_API_KEY 设置商户 pt_ 凭证', 'invalid_partner_secret')
        if renewal_key is not None:
            require_subscription_key(renewal_key)
        headers = {'Accept': 'application/json',
                   'Authorization': 'Bearer '
                                   + (buyer_key if buyer_key is not None else self.partner_api_key)}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        if idempotency_key is not None:
            headers['Idempotency-Key'] = idempotency_key
        if renewal_key is not None:
            headers['X-Subscription-Key'] = renewal_key
        payload = json.dumps(body, separators=(',', ':')).encode('utf-8') if body is not None else None
        try:
            status, response_headers, raw = self._transport(method, self.origin + path, headers, payload)
            data = json.loads(raw.decode('utf-8'))
        except DemoError:
            raise
        except Exception:
            raise DemoError('upstream_unavailable',
                            '连接失败、超时、重定向或响应不是合法 JSON。若已提交下单/换钥，'
                            '保留原参数和原幂等键，不要另建意图')
        if 300 <= status < 400:
            raise DemoError('upstream_unavailable',
                            '连接失败、超时、重定向或响应不是合法 JSON。若已提交下单/换钥，'
                            '保留原参数和原幂等键，不要另建意图')
        if not 200 <= status < 300:
            code = 'upstream_error'
            if isinstance(data, dict) and isinstance(data.get('error'), dict):
                upstream_code = data['error'].get('code')
                if isinstance(upstream_code, str) and upstream_code in ERROR_CODES:
                    code = upstream_code
            details = {'http_status': status}
            if isinstance(data, dict):
                request_id = data.get('request_id')
                if (isinstance(request_id, str)
                        and REQUEST_ID_PATTERN.match(request_id) is not None):
                    details['request_id'] = request_id
            retry_after = next((value for name, value in (response_headers or {}).items()
                                if name.lower() == 'retry-after'), None)
            if isinstance(retry_after, str) and RETRY_AFTER_PATTERN.match(retry_after) is not None:
                details['retry_after_seconds'] = int(retry_after)
            raise DemoError(code,
                            '平台拒绝请求；请按 HTTP 状态及错误码处理，不要自动换幂等键重试', details)
        require_value(isinstance(data, dict), '平台未返回业务 JSON 对象', 'invalid_response')
        return data

    def plans(self):
        result = self._request('GET', '/api/partner/v1/plans')
        require_value(isinstance(result.get('plans'), list), '平台套餐列表格式不正确', 'invalid_response')
        return result

    def create_order(self, plan_id, payment_method, idempotency_key, subscription_key=None):
        require_value(positive_integer(plan_id), '--plan-id 必须是正的安全整数')
        require_value(
            isinstance(payment_method, str) and payment_method == payment_method.strip()
            and len(payment_method) > 0 and len(payment_method.encode('utf-8')) <= 16
            and not any(unicodedata.category(char) == 'Cc' for char in payment_method),
            '请显式指定有效的 --payment-method（最多 16 字节，须为平台已配置渠道）')
        kwargs = {}
        if subscription_key is not None:
            kwargs['renewal_key'] = subscription_key
        order = require_order(self._request(
            'POST', ORDERS_PATH,
            body={'plan_id': plan_id, 'payment_method': payment_method},
            idempotency_key=idempotency_key, **kwargs))
        require_value(order.get('plan_id') == plan_id
                      and order.get('payment_method') == payment_method
                      and order.get('currency') == 'CNY',
                      '订单响应与提交意图不一致', 'invalid_response')
        require_checkout(order)
        return order

    def order(self, order_no):
        require_value(isinstance(order_no, str) and ORDER_PATTERN.match(order_no) is not None,
                      '--order-no 格式不正确')
        return require_order(self._request('GET', ORDERS_PATH + '/' + order_no), order_no)

    def claim(self, order_no):
        require_value(isinstance(order_no, str) and ORDER_PATTERN.match(order_no) is not None,
                      '--order-no 格式不正确')
        result = self._request('GET', ORDERS_PATH + '/' + order_no + '/subscription-key')
        require_value(
            result.get('order_no') == order_no
            and isinstance(result.get('subscription_key'), str)
            and SUBSCRIPTION_KEY_PATTERN.match(result['subscription_key']) is not None
            and positive_integer(result.get('subscription_id'))
            and positive_integer(result.get('key_version')),
            '领取响应不符合当前 API 契约', 'invalid_response')
        return result

    def subscription(self, subscription_key):
        require_subscription_key(subscription_key)
        result = self._request('GET', '/api/partner/subscription', buyer_key=subscription_key)
        subscription = result.get('subscription') or {}
        quota = result.get('quota') or {}
        status = subscription.get('status')
        require_value(
            status in ('active', 'expired', 'cancelled')
            and all(isinstance(quota.get(field), str)
                    and QUOTA_AMOUNT_PATTERN.match(quota[field]) is not None
                    for field in ('quota_total', 'quota_used', 'quota_remaining'))
            and isinstance(quota.get('quota_unlimited'), bool)
            and isinstance(quota.get('quota_usable'), bool)
            and (status == 'active' or 'api_key' not in result),
            '订阅响应格式不正确；额度必须为十进制字符串，终态不得返回 Coding Key', 'invalid_response')
        return result

    def rotate(self, subscription_id, expected_version, idempotency_key):
        require_value(positive_integer(subscription_id) and positive_integer(expected_version),
                      '--subscription-id 和 --expected-version 必须为正的安全整数')
        result = self._request(
            'POST', '/api/partner/v1/subscriptions/%d/key/rotate' % subscription_id,
            body={'expected_version': expected_version}, idempotency_key=idempotency_key)
        require_value(
            result.get('subscription_id') == subscription_id
            and positive_integer(result.get('key_version'))
            and isinstance(result.get('subscription_key'), str)
            and SUBSCRIPTION_KEY_PATTERN.match(result['subscription_key']) is not None,
            '轮换响应格式不正确', 'invalid_response')
        return result


def wait_for_delivery(client, order_no, wait_seconds=900, poll_seconds=5,
                      now=time.monotonic, sleep_impl=time.sleep, on_status=None):
    require_value(isinstance(wait_seconds, int) and not isinstance(wait_seconds, bool)
                  and 0 <= wait_seconds <= 3600,
                  '--wait-seconds 必须为 0–3600 的整数')
    deadline = now() + wait_seconds
    while True:
        order = client.order(order_no)
        if on_status is not None:
            on_status(order)
        if order.get('payment_status') == 'paid' and order.get('fulfillment_status') == 'fulfilled':
            return order
        if order.get('payment_status') in ('expired', 'failed'):
            raise DemoError('payment_not_confirmed',
                            '当前未确认付款。停止等待不代表网关已取消；迟付后可用 resume 查询原单，'
                            '勿自动新建订单', {'order_no': order_no})
        remaining = deadline - now()
        if remaining <= 0:
            raise DemoError('delivery_wait_timeout',
                            '等待结束；用 resume 查询原单。paid 但未 fulfilled 时不要重复付款',
                            {'order_no': order_no})
        sleep_impl(min(poll_seconds, remaining))


HELP = """订阅 Key API Demo（Python 3.9+，仅标准库）
默认离线模拟，不访问网络：python3 examples/partner-subscription-key-demo-python/demo.py

命令：
  flow     套餐 → 新购/续费 → 等待真实付款交付 → 领取 sub_ → 独立查询（默认）
  plans    仅查询套餐
  resume   --order-no PTO...：只查原单、等待交付、领取和查询，不重新下单
  query    仅使用环境变量 SUBSCRIPTION_KEY 独立查询，无需商户密钥
  rotate   --subscription-id N --expected-version N --idempotency-key KEY --confirm-rotate

通用：--live（真实接口）、--show-secrets（显示 sub_/sk-/收银台凭证，注意终端泄露）
下单/轮换：真实模式必须显式 --allow-write
flow：--plan-id N --payment-method METHOD --idempotency-key KEY [--renew]
flow/resume：--wait-seconds N（默认 900，0 表示只查一次，最多 3600）
真实模式环境：PARTNER_BASE_URL=https://实际平台域名、PARTNER_API_KEY=pt_...
续费/独立查询：SUBSCRIPTION_KEY=sub_...（只从环境变量读取，不接收密钥参数）
详见 examples/partner-subscription-key-demo-python/README.md"""

COMMAND_OPTIONS = {
    'flow': frozenset(('allow_write', 'renew', 'plan_id', 'payment_method',
                       'idempotency_key', 'wait_seconds')),
    'plans': frozenset(),
    'resume': frozenset(('order_no', 'wait_seconds')),
    'query': frozenset(),
    'rotate': frozenset(('allow_write', 'confirm_rotate', 'subscription_id',
                         'expected_version', 'idempotency_key')),
}


class DemoArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise DemoError('invalid_arguments',
                        '未知或不完整的参数；使用 --help 查看帮助，不要通过命令参数传密钥')


def _build_parser():
    parser = DemoArgumentParser(prog='demo.py', add_help=False)
    parser.add_argument('command', nargs='*')
    parser.add_argument('--help', dest='help', action='store_true')
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--show-secrets', dest='show_secrets', action='store_true')
    parser.add_argument('--allow-write', dest='allow_write', action='store_true')
    parser.add_argument('--renew', action='store_true')
    parser.add_argument('--confirm-rotate', dest='confirm_rotate', action='store_true')
    parser.add_argument('--plan-id', dest='plan_id', type=int)
    parser.add_argument('--payment-method', dest='payment_method')
    parser.add_argument('--idempotency-key', dest='idempotency_key')
    parser.add_argument('--order-no', dest='order_no')
    parser.add_argument('--wait-seconds', dest='wait_seconds', type=int)
    parser.add_argument('--subscription-id', dest='subscription_id', type=int)
    parser.add_argument('--expected-version', dest='expected_version', type=int)
    return parser


def run(args=None, env=None, log=None, live_transport=None,
        sleep_impl=time.sleep, now=time.monotonic):
    if args is None:
        args = list(sys.argv[1:])
    if env is None:
        env = os.environ
    if log is None:
        log = print
    options = vars(_build_parser().parse_args(list(args)))
    command_list = options.pop('command')
    if options.pop('help'):
        log(HELP)
        return None
    command = command_list[0] if command_list else 'flow'
    require_value(command in COMMAND_OPTIONS and len(command_list) <= 1,
                  '命令无效；使用 --help 查看帮助')
    provided = {name for name, value in options.items()
                if value is not None and value is not False}
    extra = provided - {'live', 'show_secrets'} - COMMAND_OPTIONS[command]
    require_value(not extra, '该命令不支持所提供的参数；使用 --help 查看帮助')

    live = options['live']
    mock = None if live else MockAPI()
    client = PartnerClient(
        base_url=(env.get('PARTNER_BASE_URL') if live else 'https://mock.invalid'),
        partner_api_key=(env.get('PARTNER_API_KEY') if live else mock.partner_api_key),
        allow_writes=(not live) or options['allow_write'],
        transport=((live_transport or default_transport) if live else mock.transport))

    def output(label, data):
        payload = {'step': label}
        payload.update(redact(data, options['show_secrets']))
        log(json.dumps(payload, ensure_ascii=False, indent=2))

    output('mode', {
        'mode': ('MOCK · 仅内存模拟，不访问网络、不扣款' if mock is not None
                 else 'LIVE · 真实接口，不自动付款'),
        'secrets': ('敏感输出已开启，请勿录屏/共享/重定向到日志' if options['show_secrets']
                    else '凭证已脱敏；--show-secrets 可在私人终端查看完整结果'),
    })

    if command == 'plans':
        result = client.plans()
        output('plans', result)
        return result
    if command == 'query':
        subscription_key = mock.subscription_key if mock is not None else env.get('SUBSCRIPTION_KEY')
        result = client.subscription(subscription_key)
        output('subscription', result)
        return result
    if command == 'rotate':
        require_value(options['confirm_rotate'] is True,
                      '轮换会使旧 sub_ 失效；确认后显式添加 --confirm-rotate（不影响 Coding Key）')
        result = client.rotate(options['subscription_id'], options['expected_version'],
                               options['idempotency_key'])
        output('rotated_key', result)
        return result

    wait_seconds = 900 if options['wait_seconds'] is None else options['wait_seconds']
    require_value(isinstance(wait_seconds, int) and not isinstance(wait_seconds, bool)
                  and 0 <= wait_seconds <= 3600,
                  '--wait-seconds 必须为 0–3600 的整数')
    order_no = options['order_no']
    if command == 'flow':
        plan_id = options['plan_id'] if options['plan_id'] is not None else (42 if mock is not None else None)
        payment_method = (options['payment_method'] if options['payment_method'] is not None
                          else ('alipay' if mock is not None else None))
        idempotency_key = (options['idempotency_key'] if options['idempotency_key'] is not None
                           else ('mock-purchase-intent-0001' if mock is not None else None))
        subscription_key = None
        if options['renew']:
            subscription_key = mock.subscription_key if mock is not None else env.get('SUBSCRIPTION_KEY')
        require_value(not live or options['allow_write'] is True,
                      '真实下单默认关闭；确认套餐及环境后添加 --allow-write', 'read_only')
        require_value(positive_integer(plan_id) and isinstance(payment_method, str),
                      '真实下单必须显式指定 --plan-id、--payment-method 和 --idempotency-key')
        require_idempotency(idempotency_key)
        if options['renew']:
            require_subscription_key(subscription_key)
        catalog = client.plans()
        output('plans', catalog)
        plan = next((item for item in catalog['plans'] if item.get('id') == plan_id), None)
        require_value(plan is not None and plan.get('enabled') is True,
                      '所选套餐不在当前商户可购列表中', 'plan_not_found')
        require_value(plan.get('currency') == 'CNY',
                      '当前收银台仅支持 CNY；不会换算或修改套餐', 'unsupported_currency')
        output('intent_keep_for_retry', {
            'plan_id': plan_id, 'payment_method': payment_method,
            'idempotency_key': idempotency_key, 'renewal': options['renew'] is True,
            'note': '下单前保留本组原参数/幂等键；遇超时或 503 用完全相同的参数重放，不要换键',
        })
        order = client.create_order(plan_id, payment_method, idempotency_key, subscription_key)
        order_no = order['order_no']
        output('order_created_or_replayed', order)
        if mock is not None:
            mock.pay(order_no)
            output('mock_payment', {'note': '仅模拟可信付款和交付，真实模式没有此能力'})
        else:
            output('await_payment', {
                'order_no': order_no,
                'note': '买家手动打开平台返回的 checkout_url 付款；需 --show-secrets 才显示完整链接。'
                        '回跳不是付款证明',
            })

    order = wait_for_delivery(client, order_no, wait_seconds=wait_seconds,
                              sleep_impl=sleep_impl, now=now,
                              on_status=lambda state: output('order_status', state))
    claim = client.claim(order['order_no'])
    require_value(claim.get('subscription_id') == order.get('subscription_id'),
                  '订单与领钥响应的订阅绑定不一致', 'invalid_response')
    output('claimed_key', claim)
    # 买家鉴权独立：此请求不携带 pt_、Cookie 或 X-Subscription-Key。
    subscription = client.subscription(claim['subscription_key'])
    require_value(subscription['subscription']['id'] == claim['subscription_id'],
                  '领钥与独立查询的订阅绑定不一致', 'invalid_response')
    output('subscription', subscription)
    return {'order': order, 'claim': claim, 'subscription': subscription}


def main(argv=None):
    try:
        run(argv)
    except Exception as error:
        print(json.dumps(error_result(error), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
