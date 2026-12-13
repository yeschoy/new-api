"""商户 Web 系统接入示例（Flask）。

浏览器 ──(你们自己的登录态)──▶ 本后端 ──(pt_ 商户密钥)──▶ 野菜 API 平台
                                       ◀── checkout_url / 订单状态 / sub_

运行：
    pip install -r requirements.txt
    python app.py                        # 默认 mock，不访问网络、不扣款
    PARTNER_MODE=live PARTNER_BASE_URL=https://平台域名 PARTNER_API_KEY=pt_... \
        FLASK_SECRET_KEY=随机长字符串 python app.py
"""

import os
import re
import secrets
import time
from functools import wraps

from flask import Flask, abort, jsonify, render_template, request, session

from mock_platform import MockPlatform
from partner_client import PartnerAPIError, PartnerClient
from store import Store

# 给浏览器看的提示语。不要把平台原始报错直接透传给用户。
ERROR_MESSAGES = {
    'network_error': '连接支付平台超时或失败，请稍后点“重试”（会沿用原订单，不会重复下单）',
    'rate_limited': '请求太频繁，请稍后再试',
    'payment_unavailable': '支付通道暂不可用，请稍后点“重试”（会沿用原订单）',
    'server_error': '平台繁忙，请稍后重试',
    'plan_not_found': '套餐不存在或已下架',
    'unsupported_currency': '该套餐暂不支持购买',
    'idempotency_conflict': '购买参数与原请求不一致，请重新发起购买',
    'invalid_subscription_key': '订阅凭证已失效，请联系客服',
    'subscription_not_found': '该订阅不能续费（可能已取消或套餐不一致）',
    'account_disabled': '账号不可用，请联系客服',
    'credential_unavailable': '模型 Key 暂不可用，请联系客服',
    'invalid_partner_secret': '商户配置错误，请联系管理员',
    'integration_mode_mismatch': '商户接入方式配置错误，请联系管理员',
}
USER_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


def _api_error(code, status, **extra):
    body = {'error': {'code': code, 'message': ERROR_MESSAGES.get(code, '操作失败，请稍后再试')}}
    body.update(extra)
    return jsonify(body), status


def create_app(config=None):
    app = Flask(__name__)
    cfg = {
        'PARTNER_MODE': os.environ.get('PARTNER_MODE', 'mock'),
        'PARTNER_BASE_URL': os.environ.get('PARTNER_BASE_URL', ''),
        'PARTNER_API_KEY': os.environ.get('PARTNER_API_KEY', ''),
        'PAYMENT_METHODS': os.environ.get('PAYMENT_METHODS', 'alipay'),
        'DATABASE_PATH': os.environ.get('DATABASE_PATH', 'merchant_demo.sqlite3'),
        'SECRET_KEY': os.environ.get('FLASK_SECRET_KEY'),
    }
    cfg.update(config or {})
    mode = cfg['PARTNER_MODE']
    if mode == 'mock':
        mock = MockPlatform()
        client = PartnerClient('https://mock.invalid', mock.partner_api_key,
                               transport=mock.transport)
    elif mode == 'live':
        if not cfg['SECRET_KEY']:
            raise RuntimeError('live 模式必须设置 FLASK_SECRET_KEY')
        mock = None
        client = PartnerClient(cfg['PARTNER_BASE_URL'], cfg['PARTNER_API_KEY'])
    else:
        raise RuntimeError('PARTNER_MODE 只能是 mock 或 live')

    app.config.update(
        SECRET_KEY=cfg['SECRET_KEY'] or secrets.token_hex(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=(mode == 'live'),
    )
    payment_methods = [m.strip() for m in cfg['PAYMENT_METHODS'].split(',') if m.strip()]
    store = Store(cfg['DATABASE_PATH'])
    app.extensions.update(partner_client=client, partner_mock=mock, merchant_store=store)

    # ---- 通用 -----------------------------------------------------------

    @app.before_request
    def require_json_for_writes():
        # 写接口只接受 JSON：配合 SameSite=Lax Cookie，普通表单跨站提交无法触发下单。
        if request.method == 'POST' and not request.is_json:
            return _api_error('invalid_request', 415)
        return None

    @app.after_request
    def security_headers(resp):
        resp.headers['X-Frame-Options'] = 'DENY'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        if request.path.startswith('/api/'):
            resp.headers['Cache-Control'] = 'no-store'
        return resp

    @app.errorhandler(404)
    def not_found(_err):
        return _api_error('not_found', 404)

    @app.errorhandler(PartnerAPIError)
    def handle_partner_error(err):
        # 只记录安全字段（错误码、HTTP 状态、request_id），不要记录请求头或凭证。
        app.logger.warning('partner api error code=%s status=%s request_id=%s',
                           err.code, err.http_status, err.request_id)
        status = 429 if err.code == 'rate_limited' else (503 if err.retryable else 502)
        return _api_error(err.code, status, request_id=err.request_id)

    def login_required(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get('user_id'):
                return _api_error('login_required', 401)
            return view(session['user_id'], *args, **kwargs)
        return wrapper

    # ---- 页面与登录（示例登录，接入时替换成你们自己的登录体系） ----------

    @app.get('/')
    def index():
        return render_template('index.html')

    @app.get('/api/config')
    def get_config():
        return jsonify(mode=mode, payment_methods=payment_methods, user_id=session.get('user_id'))

    @app.post('/api/login')
    def login():
        user_id = (request.get_json(silent=True) or {}).get('user_id', '')
        if not isinstance(user_id, str) or not USER_ID_RE.match(user_id):
            return _api_error('invalid_request', 400)
        session.clear()
        session['user_id'] = user_id
        return jsonify(user_id=user_id)

    @app.post('/api/logout')
    def logout():
        session.clear()
        return jsonify(ok=True)

    # ---- 1. 展示套餐 ------------------------------------------------------

    def purchasable_plans():
        return [p for p in client.list_plans()
                if p.get('enabled') is True and p.get('currency') == 'CNY']

    @app.get('/api/plans')
    @login_required
    def list_plans(user_id):
        fields = ('id', 'title', 'subtitle', 'price_amount', 'currency', 'duration_unit',
                  'duration_value', 'total_amount', 'requests_per_minute', 'quota_cny')
        return jsonify(plans=[{k: p.get(k) for k in fields} for p in purchasable_plans()])

    # ---- 2. 新购：先落库幂等键，再调用平台下单 ---------------------------

    @app.post('/api/purchases')
    @login_required
    def create_purchase(user_id):
        body = request.get_json(silent=True) or {}
        plan_id, payment_method = body.get('plan_id'), body.get('payment_method')
        if not isinstance(plan_id, int) or isinstance(plan_id, bool) or \
                payment_method not in payment_methods:
            return _api_error('invalid_request', 400)
        if not any(p['id'] == plan_id for p in purchasable_plans()):
            return _api_error('plan_not_found', 404)
        purchase = store.create_purchase(user_id, 'new', plan_id, payment_method,
                                         'buy-' + secrets.token_hex(16))
        return submit_order(purchase, renewal_key=None)

    def submit_order(purchase, renewal_key):
        """调用平台下单。失败时保留本地记录与幂等键，供“重试”使用。"""
        try:
            order = client.create_order(purchase['plan_id'], purchase['payment_method'],
                                        purchase['idempotency_key'], renewal_key)
        except PartnerAPIError as err:
            if err.retryable:
                store.update_purchase(purchase['id'], last_error=err.code)
            else:
                store.update_purchase(purchase['id'], rejected_code=err.code, last_error=err.code)
            fresh = store.get_purchase(purchase['id'], purchase['user_id'])
            status = 429 if err.code == 'rate_limited' else (503 if err.retryable else 409)
            return _api_error(err.code, status, purchase=purchase_view(fresh))
        store.update_purchase(
            purchase['id'], order_no=order['order_no'], checkout_url=order['checkout_url'],
            amount=order['amount'], payment_status=order['payment_status'],
            fulfillment_status=order['fulfillment_status'], expires_at=order['expires_at'],
            last_error=None)
        fresh = store.get_purchase(purchase['id'], purchase['user_id'])
        return jsonify(purchase=purchase_view(fresh)), 201

    @app.post('/api/purchases/<int:purchase_id>/retry')
    @login_required
    def retry_purchase(user_id, purchase_id):
        purchase = store.get_purchase(purchase_id, user_id) or abort(404)
        if purchase['rejected_code'] or purchase['payment_status'] not in (None, 'pending'):
            return _api_error('not_retryable', 409)
        renewal_key = None
        if purchase['kind'] == 'renewal':
            sub = store.get_subscription(purchase['subscription_id'], user_id) or abort(404)
            renewal_key = sub['subscription_key']
        # 同一个幂等键 + 同样参数：平台返回原订单和原付款链接，不会生成第二笔订单。
        return submit_order(purchase, renewal_key)

    # ---- 3. 查询付款结果，交付后领取订阅 Key --------------------------------

    @app.get('/api/purchases')
    @login_required
    def list_purchases(user_id):
        return jsonify(purchases=[purchase_view(p) for p in store.list_purchases(user_id)])

    @app.get('/api/purchases/<int:purchase_id>')
    @login_required
    def refresh_purchase(user_id, purchase_id):
        purchase = store.get_purchase(purchase_id, user_id) or abort(404)
        if purchase['order_no'] and not is_settled(purchase):
            order = client.get_order(purchase['order_no'])
            store.update_purchase(purchase_id, payment_status=order['payment_status'],
                                  fulfillment_status=order['fulfillment_status'],
                                  subscription_id=order.get('subscription_id',
                                                            purchase['subscription_id']))
            purchase = store.get_purchase(purchase_id, user_id)
            if order['payment_status'] == 'paid' and order['fulfillment_status'] == 'fulfilled':
                claim_key(user_id, purchase)
        return jsonify(purchase=purchase_view(purchase))

    def is_settled(purchase):
        return (purchase['payment_status'] == 'paid'
                and purchase['fulfillment_status'] == 'fulfilled'
                and store.get_subscription(purchase['subscription_id'], purchase['user_id']))

    def claim_key(user_id, purchase):
        claim = client.claim_subscription_key(purchase['order_no'])
        existing = store.get_subscription(claim['subscription_id'], user_id)
        store.save_subscription_key(
            user_id, claim['subscription_id'], purchase['plan_id'], claim['subscription_key'],
            claim['key_version'],
            existing['source_order_no'] if existing else purchase['order_no'])

    def purchase_view(p):
        """给浏览器的订单视图：不含幂等键；付款链接只在待付款且未过期时返回。"""
        now = int(time.time())
        if p['rejected_code']:
            state = 'rejected'
        elif not p['order_no']:
            state = 'submit_failed'
        elif p['payment_status'] == 'paid':
            state = 'completed' if p['fulfillment_status'] == 'fulfilled' else 'paid_delivering'
        elif p['payment_status'] == 'pending':
            state = 'awaiting_payment' if (p['expires_at'] or 0) > now else 'checkout_expired'
        else:
            state = p['payment_status']  # expired | failed
        return {
            'id': p['id'], 'kind': p['kind'], 'plan_id': p['plan_id'],
            'payment_method': p['payment_method'], 'order_no': p['order_no'],
            'amount': p['amount'], 'payment_status': p['payment_status'],
            'fulfillment_status': p['fulfillment_status'], 'expires_at': p['expires_at'],
            'subscription_id': p['subscription_id'], 'state': state,
            'error_code': p['rejected_code'] or p['last_error'],
            'checkout_url': p['checkout_url'] if state == 'awaiting_payment' else None,
            'created_at': p['created_at'],
        }

    # ---- 4. 我的订阅：用 sub_ 查询额度和模型 Key ----------------------------

    @app.get('/api/subscription')
    @login_required
    def my_subscription(user_id):
        sub = store.latest_subscription(user_id)
        if not sub:
            return jsonify(subscription=None)
        data = client.get_subscription(sub['subscription_key'])
        return jsonify(
            subscription=data['subscription'], quota=data['quota'],
            quota_cny=data.get('quota_cny'),
            api_key=data.get('api_key'),   # 只返回给该订阅所属的已登录用户
            can_renew=data['subscription']['status'] in ('active', 'expired'))

    # ---- 5. 续费：同一 POST 接口 + X-Subscription-Key ----------------------

    @app.post('/api/subscription/renew')
    @login_required
    def renew(user_id):
        payment_method = (request.get_json(silent=True) or {}).get('payment_method')
        if payment_method not in payment_methods:
            return _api_error('invalid_request', 400)
        sub = store.latest_subscription(user_id)
        if not sub:
            return _api_error('subscription_not_found', 404)
        purchase = store.create_purchase(user_id, 'renewal', sub['plan_id'], payment_method,
                                         'renew-' + secrets.token_hex(16),
                                         subscription_id=sub['subscription_id'])
        return submit_order(purchase, renewal_key=sub['subscription_key'])

    # ---- 6.（可选）重置订阅 Key：怀疑 sub_ 泄露时使用 -------------------------

    @app.post('/api/subscription/rotate')
    @login_required
    def rotate(user_id):
        sub = store.latest_subscription(user_id)
        if not sub:
            return _api_error('subscription_not_found', 404)
        # 幂等键由“订阅 + 当前版本”决定：响应丢失后再点一次，仍是同一次轮换。
        key = 'rotate-%010d-v%06d' % (sub['subscription_id'], sub['key_version'])
        try:
            result = client.rotate_subscription_key(sub['subscription_id'], sub['key_version'],
                                                    key)
        except PartnerAPIError as err:
            if err.code != 'subscription_key_changed':
                raise
            # 已被其他地方轮换过：用首个交付订单重新领取当前 Key。
            result = client.claim_subscription_key(sub['source_order_no'])
        store.save_subscription_key(user_id, sub['subscription_id'], sub['plan_id'],
                                    result['subscription_key'], result['key_version'],
                                    sub['source_order_no'])
        return jsonify(key_version=result['key_version'])

    # ---- 仅 mock：模拟平台收到付款 ----------------------------------------

    @app.post('/api/mock/pay/<int:purchase_id>')
    @login_required
    def mock_pay(user_id, purchase_id):
        if mock is None:
            abort(404)
        purchase = store.get_purchase(purchase_id, user_id) or abort(404)
        if not purchase['order_no']:
            abort(404)
        mock.pay(purchase['order_no'])
        return jsonify(ok=True)

    return app


if __name__ == '__main__':
    create_app().run(host='127.0.0.1', port=int(os.environ.get('PORT', '5000')))
