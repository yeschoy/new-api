"""野菜 API 订阅 Key 套餐：商户网站后端接入示例（单文件）

把这个文件里的逻辑搬进你们网站的后端，你们的用户就能在你们的网站上
购买 / 续费套餐，并拿到模型 Key。

    你们网站前端 ──(你们自己的登录态)──▶ 你们网站后端（本文件）──(pt_ 商户密钥)──▶ 野菜 API 平台

本文件给你们前端提供 6 个接口：

    GET  /api/yecai/plans                  套餐列表
    POST /api/yecai/purchases              购买，返回 checkout_url，前端跳转过去付款
    GET  /api/yecai/purchases/<id>         查询付款结果（前端每 3 秒轮询一次），开通后自动领取订阅 Key
    POST /api/yecai/purchases/<id>/retry   下单超时 / 503 后重试（沿用原订单，不会重复扣款）
    GET  /api/yecai/subscription           我的订阅：有效期、剩余额度、模型 Key
    POST /api/yecai/subscription/renew     续费，返回 checkout_url

另外有一个补偿任务：用户付完款直接关掉页面时，靠它补完开通。用 crontab 每分钟跑一次：

    python partner_website_example.py sync

运行（Python 3.9+）：

    pip install flask
    export PARTNER_BASE_URL='https://平台域名'        # 平台给你们的地址
    export PARTNER_API_KEY='pt_xxx'                   # 平台给你们的商户密钥，只能放在后端
    export FLASK_SECRET_KEY='一串随机长字符串'
    python partner_website_example.py

需要你们改的地方都标了 TODO。
每个接口的字段、状态和错误码说明见 docs/partner-subscription-key-web-integration.zh-CN.md。
"""

import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from functools import wraps
from urllib.parse import urlsplit

from flask import Flask, jsonify, request, session

PARTNER_BASE_URL = os.environ.get('PARTNER_BASE_URL', '')
PARTNER_API_KEY = os.environ.get('PARTNER_API_KEY', '')
# 平台为你们开通的支付方式
PAYMENT_METHODS = [m.strip() for m in os.environ.get('PAYMENT_METHODS', 'alipay').split(',')
                   if m.strip()]
DATABASE_PATH = os.environ.get('DATABASE_PATH', 'partner_orders.sqlite3')


# =============================================================================
# 第一部分：调用野菜 API 平台的客户端（只用 Python 标准库，可以直接复制）
# =============================================================================

ORDER_NO_RE = re.compile(r'^PTO[A-Za-z0-9]{32}$')
SUBSCRIPTION_KEY_RE = re.compile(r'^sub_[0-9a-f]{64}$')

# 出现这些错误时，订单可能已经建好也可能没建好：必须用“原幂等键 + 原参数”重试，不能换新键。
RETRYABLE_CODES = {'network_error', 'rate_limited', 'payment_unavailable', 'server_error'}


class PartnerAPIError(Exception):
    def __init__(self, code, http_status=None, request_id=None):
        super().__init__(code)
        self.code = code                  # 平台错误码，例如 plan_not_found
        self.http_status = http_status
        self.request_id = request_id      # 找平台排查问题时提供这个

    @property
    def retryable(self):
        return self.code in RETRYABLE_CODES or (self.http_status or 0) >= 500


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # 带密钥的请求不能被重定向到别的地址


class PartnerClient:
    def __init__(self, base_url, partner_api_key, transport=None):
        parts = urlsplit(base_url or '')
        if parts.scheme != 'https' or not parts.netloc:
            raise ValueError('PARTNER_BASE_URL 必须是 https:// 开头的平台地址')
        if not (partner_api_key or '').startswith('pt_'):
            raise ValueError('PARTNER_API_KEY 必须是 pt_ 开头的商户密钥')
        self.origin = 'https://' + parts.netloc
        self.partner_api_key = partner_api_key
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._transport = transport or self._urllib_transport

    def _urllib_transport(self, method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read()

    def _request(self, method, path, bearer, body=None, idempotency_key=None,
                 renewal_subscription_key=None):
        headers = {'Accept': 'application/json', 'Authorization': 'Bearer ' + bearer}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body).encode('utf-8')
        if idempotency_key:
            headers['Idempotency-Key'] = idempotency_key
        if renewal_subscription_key:
            headers['X-Subscription-Key'] = renewal_subscription_key
        try:
            status, _, raw = self._transport(method, self.origin + path, headers, data)
            payload = json.loads(raw.decode('utf-8')) if raw else None
        except Exception:
            # 超时、断网、返回的不是 JSON：结果不确定，按可重试处理
            raise PartnerAPIError('network_error')
        if 200 <= status < 300 and isinstance(payload, dict):
            return payload
        if status < 400:
            raise PartnerAPIError('network_error', http_status=status)
        code, request_id = 'upstream_error', None
        if isinstance(payload, dict):
            err = payload.get('error')
            if isinstance(err, dict) and isinstance(err.get('code'), str):
                code = err['code']
            if isinstance(payload.get('request_id'), str):
                request_id = payload['request_id']
        raise PartnerAPIError(code, http_status=status, request_id=request_id)

    # ---- 用商户密钥 pt_ 调用 ----------------------------------------------

    def list_plans(self):
        """GET /api/partner/v1/plans：本商户上架的套餐。"""
        return self._request('GET', '/api/partner/v1/plans', self.partner_api_key)['plans']

    def create_order(self, plan_id, payment_method, idempotency_key,
                     renewal_subscription_key=None):
        """POST /api/partner/v1/subscription-key-orders：新购或续费下单。

        新购：不传 renewal_subscription_key。
        续费：传该用户当前的 sub_ 订阅 Key。
        同一个幂等键重复调用，平台返回同一笔订单和同一个付款链接。
        """
        order = self._request(
            'POST', '/api/partner/v1/subscription-key-orders', self.partner_api_key,
            body={'plan_id': plan_id, 'payment_method': payment_method},
            idempotency_key=idempotency_key,
            renewal_subscription_key=renewal_subscription_key)
        url = urlsplit(order.get('checkout_url') or '')
        if not ORDER_NO_RE.match(order.get('order_no') or '') or url.scheme != 'https':
            raise PartnerAPIError('invalid_response')
        return order

    def get_order(self, order_no):
        """GET /api/partner/v1/subscription-key-orders/{order_no}：查付款和开通状态。"""
        if not ORDER_NO_RE.match(order_no or ''):
            raise ValueError('订单号格式不正确')
        return self._request('GET', '/api/partner/v1/subscription-key-orders/' + order_no,
                             self.partner_api_key)

    def claim_subscription_key(self, order_no):
        """GET .../{order_no}/subscription-key：订单开通后领取订阅 Key（sub_）。"""
        if not ORDER_NO_RE.match(order_no or ''):
            raise ValueError('订单号格式不正确')
        result = self._request(
            'GET', '/api/partner/v1/subscription-key-orders/%s/subscription-key' % order_no,
            self.partner_api_key)
        if not SUBSCRIPTION_KEY_RE.match(result.get('subscription_key') or ''):
            raise PartnerAPIError('invalid_response')
        return result

    # ---- 用订阅 Key sub_ 调用（不带商户密钥） --------------------------------

    def get_subscription(self, subscription_key):
        """GET /api/partner/subscription：订阅详情、剩余额度、模型 Key（api_key）。"""
        return self._request('GET', '/api/partner/subscription', subscription_key)


_client = None


def partner_client():
    global _client
    if _client is None:
        _client = PartnerClient(PARTNER_BASE_URL, PARTNER_API_KEY)
    return _client


# =============================================================================
# 第二部分：你们自己的数据库（示例用 SQLite，换成你们的 MySQL / PostgreSQL 即可）
# =============================================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS yecai_purchases (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id            TEXT    NOT NULL,          -- 你们网站的用户 ID
    kind               TEXT    NOT NULL,          -- new 新购 | renewal 续费
    plan_id            INTEGER NOT NULL,
    payment_method     TEXT    NOT NULL,
    idempotency_key    TEXT    NOT NULL UNIQUE,   -- 调平台之前先生成并保存，重试时沿用
    subscription_id    INTEGER,                   -- 续费时是目标订阅；新购开通后回填
    order_no           TEXT    UNIQUE,            -- 平台订单号
    checkout_url       TEXT,                      -- 付款链接，不要写进日志
    amount             TEXT,
    payment_status     TEXT,                      -- pending | paid | failed | expired
    fulfillment_status TEXT,                      -- not_ready | pending | fulfilled | failed_retryable
    expires_at         INTEGER,                   -- 付款截止时间（Unix 秒）
    key_claimed        INTEGER NOT NULL DEFAULT 0,-- 是否已领取订阅 Key
    rejected_code      TEXT,                      -- 平台明确拒绝的错误码，这种不能重试
    last_error         TEXT,
    created_at         INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS yecai_subscriptions (
    subscription_id  INTEGER PRIMARY KEY,         -- 平台订阅 ID
    user_id          TEXT    NOT NULL,
    plan_id          INTEGER NOT NULL,
    subscription_key TEXT    NOT NULL,            -- sub_...，高度敏感，生产环境请加密存储
    created_at       INTEGER NOT NULL
);
"""

_db = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
_db.row_factory = sqlite3.Row
_db_lock = threading.Lock()
with _db_lock:
    _db.executescript(SCHEMA)


def db_execute(sql, params=()):
    with _db_lock, _db:
        return _db.execute(sql, params)


def db_one(sql, params=()):
    with _db_lock:
        row = _db.execute(sql, params).fetchone()
    return dict(row) if row else None


def db_all(sql, params=()):
    with _db_lock:
        return [dict(r) for r in _db.execute(sql, params).fetchall()]


def update_purchase(purchase_id, **fields):
    sets = ', '.join('%s = ?' % k for k in fields)
    db_execute('UPDATE yecai_purchases SET %s WHERE id = ?' % sets,
               tuple(fields.values()) + (purchase_id,))


def get_purchase(purchase_id, user_id):
    # 查询一律带上 user_id：用户只能看到自己的订单
    return db_one('SELECT * FROM yecai_purchases WHERE id = ? AND user_id = ?',
                  (purchase_id, user_id))


def get_user_subscription(user_id):
    return db_one('SELECT * FROM yecai_subscriptions WHERE user_id = ?'
                  ' ORDER BY created_at DESC, subscription_id DESC LIMIT 1', (user_id,))


# =============================================================================
# 第三部分：业务逻辑（下单、查单并领取 Key）
# =============================================================================

def submit_order(purchase):
    """调用平台下单。失败时本地记录和幂等键保留，用户点“重试”时沿用。"""
    renewal_key = None
    if purchase['kind'] == 'renewal':
        sub = db_one('SELECT * FROM yecai_subscriptions WHERE subscription_id = ? AND user_id = ?',
                     (purchase['subscription_id'], purchase['user_id']))
        renewal_key = sub['subscription_key']
    try:
        order = partner_client().create_order(purchase['plan_id'], purchase['payment_method'],
                                              purchase['idempotency_key'], renewal_key)
    except PartnerAPIError as err:
        if err.retryable:
            update_purchase(purchase['id'], last_error=err.code)
        else:
            update_purchase(purchase['id'], last_error=err.code, rejected_code=err.code)
        raise
    update_purchase(purchase['id'], order_no=order['order_no'],
                    checkout_url=order['checkout_url'], amount=order.get('amount'),
                    payment_status=order['payment_status'],
                    fulfillment_status=order['fulfillment_status'],
                    expires_at=order.get('expires_at'), last_error=None)


def refresh_order(purchase):
    """查询平台订单状态；付款并开通后领取订阅 Key 存到自己的库里。"""
    if not purchase['order_no'] or purchase['key_claimed']:
        return
    client = partner_client()
    order = client.get_order(purchase['order_no'])
    update_purchase(purchase['id'], payment_status=order['payment_status'],
                    fulfillment_status=order['fulfillment_status'],
                    subscription_id=order.get('subscription_id') or purchase['subscription_id'])
    # 只有 paid + fulfilled 才算开通成功；paid 但没 fulfilled 时不要让用户重新付款
    if order['payment_status'] != 'paid' or order['fulfillment_status'] != 'fulfilled':
        return
    claim = client.claim_subscription_key(purchase['order_no'])
    db_execute(
        'INSERT INTO yecai_subscriptions (subscription_id, user_id, plan_id, subscription_key,'
        ' created_at) VALUES (?,?,?,?,?) ON CONFLICT(subscription_id) DO UPDATE SET'
        ' subscription_key = excluded.subscription_key'
        ' WHERE yecai_subscriptions.user_id = excluded.user_id',
        (claim['subscription_id'], purchase['user_id'], purchase['plan_id'],
         claim['subscription_key'], int(time.time())))
    update_purchase(purchase['id'], key_claimed=1)


def sync_pending_purchases():
    """补偿任务：把最近 2 天内还没开通完的订单查一遍。"""
    rows = db_all(
        "SELECT * FROM yecai_purchases WHERE order_no IS NOT NULL AND key_claimed = 0"
        " AND rejected_code IS NULL AND COALESCE(payment_status, 'pending') IN ('pending', 'paid')"
        " AND created_at > ?", (int(time.time()) - 2 * 86400,))
    for purchase in rows:
        try:
            refresh_order(purchase)
        except PartnerAPIError as err:
            print('sync purchase=%s failed code=%s request_id=%s'
                  % (purchase['id'], err.code, err.request_id))


def purchase_view(p):
    """返回给前端的订单信息。state 是给前端判断显示什么用的。"""
    if p['rejected_code']:
        state = 'rejected'                  # 平台拒绝，不能重试，提示用户重新购买
    elif not p['order_no']:
        state = 'submit_failed'             # 下单超时/失败，显示“重试”按钮
    elif p['payment_status'] == 'paid':
        state = 'completed' if p['key_claimed'] else 'paid_delivering'   # 已付款，开通中
    elif p['payment_status'] == 'pending':
        state = 'awaiting_payment' if (p['expires_at'] or 0) > time.time() else 'checkout_expired'
    else:
        state = p['payment_status']         # expired | failed
    return {
        'id': p['id'], 'kind': p['kind'], 'plan_id': p['plan_id'], 'order_no': p['order_no'],
        'amount': p['amount'], 'state': state, 'error_code': p['rejected_code'] or p['last_error'],
        'checkout_url': p['checkout_url'] if state == 'awaiting_payment' else None,
    }


# =============================================================================
# 第四部分：给你们前端调用的接口（Flask）
# =============================================================================

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY')

ERROR_MESSAGES = {
    'network_error': '连接支付平台失败，请稍后点“重试”（不会重复下单）',
    'payment_unavailable': '支付通道暂不可用，请稍后点“重试”（不会重复下单）',
    'rate_limited': '请求太频繁，请稍后再试',
    'server_error': '平台繁忙，请稍后重试',
    'plan_not_found': '套餐不存在或已下架',
    'subscription_not_found': '没有可续费的订阅',
    'invalid_partner_secret': '商户配置错误，请联系管理员',
}


def error_response(code, status, **extra):
    # 不要把平台原始报错直接返回给用户
    body = {'error': {'code': code, 'message': ERROR_MESSAGES.get(code, '操作失败，请稍后再试')}}
    body.update(extra)
    return jsonify(body), status


@app.errorhandler(PartnerAPIError)
def handle_partner_error(err):
    # 日志只记录错误码和 request_id，不要记录密钥、sub_、付款链接
    app.logger.warning('yecai api error code=%s status=%s request_id=%s',
                       err.code, err.http_status, err.request_id)
    status = 429 if err.code == 'rate_limited' else (503 if err.retryable else 502)
    return error_response(err.code, status, request_id=err.request_id)


def current_user_id():
    # TODO: 换成你们网站自己的登录态，例如 flask_login.current_user.id。
    #       用户 ID 必须来自服务端登录态，不能让前端传。
    return session.get('user_id')


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user_id = current_user_id()
        if not user_id:
            return error_response('login_required', 401)
        return view(user_id, *args, **kwargs)
    return wrapper


def purchasable_plans():
    return [p for p in partner_client().list_plans()
            if p.get('enabled') is True and p.get('currency') == 'CNY']


@app.get('/api/yecai/plans')
@login_required
def api_plans(user_id):
    fields = ('id', 'title', 'subtitle', 'price_amount', 'currency', 'duration_unit',
              'duration_value', 'quota_cny')
    return jsonify(plans=[{k: p.get(k) for k in fields} for p in purchasable_plans()])


@app.post('/api/yecai/purchases')
@login_required
def api_create_purchase(user_id):
    body = request.get_json(silent=True) or {}
    plan_id, payment_method = body.get('plan_id'), body.get('payment_method')
    if not isinstance(plan_id, int) or isinstance(plan_id, bool) or \
            payment_method not in PAYMENT_METHODS:
        return error_response('invalid_request', 400)
    if not any(p['id'] == plan_id for p in purchasable_plans()):
        return error_response('plan_not_found', 404)
    return create_and_submit(user_id, 'new', plan_id, payment_method, None)


@app.post('/api/yecai/subscription/renew')
@login_required
def api_renew(user_id):
    payment_method = (request.get_json(silent=True) or {}).get('payment_method')
    if payment_method not in PAYMENT_METHODS:
        return error_response('invalid_request', 400)
    sub = get_user_subscription(user_id)
    if not sub:
        return error_response('subscription_not_found', 404)
    return create_and_submit(user_id, 'renewal', sub['plan_id'], payment_method,
                             sub['subscription_id'])


def create_and_submit(user_id, kind, plan_id, payment_method, subscription_id):
    # 关键：先把幂等键存进库，再调用平台。这样超时后重试用的是同一个键，不会重复下单。
    cur = db_execute(
        'INSERT INTO yecai_purchases (user_id, kind, plan_id, payment_method, idempotency_key,'
        ' subscription_id, created_at) VALUES (?,?,?,?,?,?,?)',
        (user_id, kind, plan_id, payment_method, kind + '-' + secrets.token_hex(16),
         subscription_id, int(time.time())))
    return submit_and_respond(get_purchase(cur.lastrowid, user_id))


def submit_and_respond(purchase):
    try:
        submit_order(purchase)
    except PartnerAPIError as err:
        fresh = get_purchase(purchase['id'], purchase['user_id'])
        status = 429 if err.code == 'rate_limited' else (503 if err.retryable else 409)
        return error_response(err.code, status, purchase=purchase_view(fresh))
    # 前端拿到 checkout_url 后跳转（或新窗口打开）去付款，然后轮询 GET /api/yecai/purchases/<id>
    return jsonify(purchase=purchase_view(get_purchase(purchase['id'], purchase['user_id']))), 201


@app.post('/api/yecai/purchases/<int:purchase_id>/retry')
@login_required
def api_retry(user_id, purchase_id):
    purchase = get_purchase(purchase_id, user_id)
    if not purchase:
        return error_response('not_found', 404)
    if purchase['rejected_code'] or purchase['payment_status'] not in (None, 'pending'):
        return error_response('not_retryable', 409)
    return submit_and_respond(purchase)


@app.get('/api/yecai/purchases/<int:purchase_id>')
@login_required
def api_get_purchase(user_id, purchase_id):
    purchase = get_purchase(purchase_id, user_id)
    if not purchase:
        return error_response('not_found', 404)
    refresh_order(purchase)
    return jsonify(purchase=purchase_view(get_purchase(purchase_id, user_id)))


@app.get('/api/yecai/subscription')
@login_required
def api_subscription(user_id):
    sub = get_user_subscription(user_id)
    if not sub:
        return jsonify(subscription=None)
    data = partner_client().get_subscription(sub['subscription_key'])
    return jsonify(
        subscription=data['subscription'],   # 套餐、状态、开始/结束时间
        quota=data['quota'],
        quota_cny=data.get('quota_cny'),     # 人民币额度：总额、已用、剩余
        api_key=data.get('api_key'),         # 模型 Key（sk-...），用户拿它调用模型接口
    )


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'sync':
        sync_pending_purchases()
    else:
        if not app.secret_key:
            sys.exit('请设置 FLASK_SECRET_KEY')
        partner_client()  # 启动时检查平台地址和商户密钥配置
        app.run(host='127.0.0.1', port=int(os.environ.get('PORT', '5000')))
