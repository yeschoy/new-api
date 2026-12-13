"""商户侧需要持久化的数据（示例用 SQLite，生产可换 MySQL/PostgreSQL）。

两张表：
- purchases：每一次购买意图。幂等键在调用平台之前就写入，超时/503 后用同一个键重试。
- subscriptions：已交付的订阅与当前订阅 Key（sub_），归属到你们自己的用户。
"""

import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchases (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id            TEXT    NOT NULL,              -- 你们系统的用户 ID
    kind               TEXT    NOT NULL,              -- new | renewal
    plan_id            INTEGER NOT NULL,
    payment_method     TEXT    NOT NULL,
    idempotency_key    TEXT    NOT NULL UNIQUE,       -- 一次购买意图固定一个
    subscription_id    INTEGER,                       -- 续费目标；新购交付后回填
    order_no           TEXT    UNIQUE,                -- 平台订单号 PTO...
    checkout_url       TEXT,                          -- 平台收银台链接（含短期凭证，勿写日志）
    amount             TEXT,
    payment_status     TEXT,                          -- pending | paid | failed | expired
    fulfillment_status TEXT,                          -- not_ready | pending | fulfilled | failed_retryable
    expires_at         INTEGER,                       -- 收银台截止时间（Unix 秒）
    rejected_code      TEXT,                          -- 平台明确拒绝时的错误码，不可重试
    last_error         TEXT,
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_purchases_user ON purchases(user_id, id);

CREATE TABLE IF NOT EXISTS subscriptions (
    subscription_id  INTEGER PRIMARY KEY,              -- 平台订阅 ID
    user_id          TEXT    NOT NULL,
    plan_id          INTEGER NOT NULL,
    subscription_key TEXT    NOT NULL,                 -- sub_...，高敏，生产应加密存储
    key_version      INTEGER NOT NULL,
    source_order_no  TEXT    NOT NULL,                 -- 首次交付的订单号，可用来重新领取当前 Key
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subscriptions_user ON subscriptions(user_id, created_at);
"""

PURCHASE_COLUMNS = ('kind', 'plan_id', 'payment_method', 'idempotency_key', 'subscription_id',
                    'order_no', 'checkout_url', 'amount', 'payment_status',
                    'fulfillment_status', 'expires_at', 'rejected_code', 'last_error')


class Store:
    def __init__(self, path):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    def _execute(self, sql, params=()):
        with self._lock, self._conn:
            return self._conn.execute(sql, params)

    def _one(self, sql, params=()):
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    # ---- purchases --------------------------------------------------------

    def create_purchase(self, user_id, kind, plan_id, payment_method, idempotency_key,
                        subscription_id=None):
        now = int(time.time())
        cur = self._execute(
            'INSERT INTO purchases (user_id, kind, plan_id, payment_method, idempotency_key,'
            ' subscription_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)',
            (user_id, kind, plan_id, payment_method, idempotency_key, subscription_id, now, now))
        return self.get_purchase(cur.lastrowid, user_id)

    def get_purchase(self, purchase_id, user_id):
        # 永远带 user_id 查询：用户只能看到自己的订单。
        return self._one('SELECT * FROM purchases WHERE id = ? AND user_id = ?',
                         (purchase_id, user_id))

    def list_purchases(self, user_id, limit=20):
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM purchases WHERE user_id = ? ORDER BY id DESC LIMIT ?',
                (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def update_purchase(self, purchase_id, **fields):
        unknown = set(fields) - set(PURCHASE_COLUMNS)
        if unknown:
            raise ValueError('unknown purchase fields: %s' % sorted(unknown))
        fields['updated_at'] = int(time.time())
        assignments = ', '.join('%s = ?' % name for name in fields)
        self._execute('UPDATE purchases SET %s WHERE id = ?' % assignments,
                      tuple(fields.values()) + (purchase_id,))

    # ---- subscriptions ----------------------------------------------------

    def save_subscription_key(self, user_id, subscription_id, plan_id, subscription_key,
                              key_version, source_order_no):
        now = int(time.time())
        self._execute(
            'INSERT INTO subscriptions (subscription_id, user_id, plan_id, subscription_key,'
            ' key_version, source_order_no, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)'
            ' ON CONFLICT(subscription_id) DO UPDATE SET subscription_key = excluded.subscription_key,'
            ' key_version = excluded.key_version, updated_at = excluded.updated_at'
            ' WHERE subscriptions.user_id = excluded.user_id',
            (subscription_id, user_id, plan_id, subscription_key, key_version, source_order_no,
             now, now))

    def get_subscription(self, subscription_id, user_id):
        return self._one('SELECT * FROM subscriptions WHERE subscription_id = ? AND user_id = ?',
                         (subscription_id, user_id))

    def latest_subscription(self, user_id):
        return self._one('SELECT * FROM subscriptions WHERE user_id = ?'
                         ' ORDER BY created_at DESC, subscription_id DESC LIMIT 1', (user_id,))
