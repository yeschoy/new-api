# 商户 Web 系统接入示例（Python Flask）

把野菜 API 的**订阅 Key 套餐购买**接进你们自己的网站，最小可运行示例。适用于 `integration_mode=subscription_key`（默认接入方式）的商户。

完整的分步说明、数据表设计、状态处理和上线清单见 **[Web 系统接入指南](../../docs/partner-subscription-key-web-integration.zh-CN.md)**。接口字段的完整定义见 [订阅 Key API](../../docs/partner-subscription-key-api.zh-CN.md)。

## 1. 本地运行（离线 mock，不联网、不扣款）

需要 Python 3.9+。

```bash
cd examples/partner-subscription-key-web-flask
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

打开 http://127.0.0.1:5000 ：

1. 输入任意用户 ID 登录（模拟你们已有的登录）。
2. 选择套餐点“购买”，购买记录出现“待付款”。
3. 点“模拟付款（仅 mock）”，几秒后变为“已开通”，上方“我的订阅”显示套餐、有效期、额度和模型 Key。
4. 点“续费一个月”，再模拟付款，有效期延长，订阅和模型 Key 不变。

mock 数据在进程内存里，重启服务后平台侧数据会清空；本地 SQLite 文件 `merchant_demo.sqlite3` 也可以直接删除。

## 2. 连接真实平台

```bash
export PARTNER_MODE=live
export PARTNER_BASE_URL='https://平台域名'       # 平台提供的 HTTPS 根地址
read -r -s PARTNER_API_KEY; export PARTNER_API_KEY   # pt_ 商户密钥，隐藏输入，不进命令历史
export FLASK_SECRET_KEY="$(python3 -c 'import secrets;print(secrets.token_hex(32))')"
export PAYMENT_METHODS='alipay'                  # 平台为你们开通的支付渠道，逗号分隔
python app.py
```

live 模式下点“购买”会**创建真实订单**，“去付款”按钮在新窗口打开平台收银台，用户付款后页面自动轮询并开通。live 模式会把会话 Cookie 设为 `Secure`，需要通过 HTTPS 访问（本地联调可在前面加一层 HTTPS 反向代理）。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PARTNER_MODE` | `mock` | `mock` 离线演示；`live` 调用真实平台 |
| `PARTNER_BASE_URL` | 无 | live 必填，HTTPS 根地址，不带路径 |
| `PARTNER_API_KEY` | 无 | live 必填，`pt_` 开头的商户密钥 |
| `FLASK_SECRET_KEY` | mock 下随机 | live 必填，会话签名密钥 |
| `PAYMENT_METHODS` | `alipay` | 页面可选的支付渠道 |
| `DATABASE_PATH` | `merchant_demo.sqlite3` | 本地 SQLite 文件路径 |
| `PORT` | `5000` | 监听端口（仅 127.0.0.1） |

## 3. 文件说明：哪些可以直接搬进你们的项目

| 文件 | 内容 | 接入时 |
| --- | --- | --- |
| `partner_client.py` | 平台接口客户端（仅标准库）：查套餐、下单/续费、查单、领 Key、查订阅、轮换 Key；统一错误类型 `PartnerAPIError` | **可直接复制使用** |
| `store.py` | 商户侧两张表 `purchases`、`subscriptions` 的建表语句与读写 | 按你们的数据库/ORM 改写，字段可直接参考 |
| `app.py` | Flask 路由：登录、套餐、下单、重试、查单+领 Key、我的订阅、续费、轮换 | 把业务逻辑搬到你们的接口里，登录换成你们自己的 |
| `templates/index.html`、`static/` | 演示页面（原生 JS） | 仅作参考，按你们的前端重写 |
| `mock_platform.py` | 内存版平台，用于离线演示和测试 | 不需要搬 |
| `test_app.py` | 13 个测试 | 可参考测试思路 |

## 4. 示例后端提供的接口（给你们前端参考）

| 方法与路径 | 作用 | 对应平台接口 |
| --- | --- | --- |
| `GET /api/plans` | 可购套餐（已过滤非 CNY / 未启用） | `GET /api/partner/v1/plans` |
| `POST /api/purchases` `{plan_id, payment_method}` | 新购：先落库幂等键再下单，返回付款链接 | `POST /api/partner/v1/subscription-key-orders` |
| `POST /api/purchases/{id}/retry` | 超时/503 后用**原幂等键**重试 | 同上（重放） |
| `GET /api/purchases` | 当前用户的购买记录 | 无（读本地库） |
| `GET /api/purchases/{id}` | 刷新订单状态；`paid+fulfilled` 后自动领取订阅 Key | `GET .../subscription-key-orders/{order_no}`、`.../subscription-key` |
| `GET /api/subscription` | 当前用户的订阅、额度、模型 Key | `GET /api/partner/subscription`（Bearer `sub_`） |
| `POST /api/subscription/renew` `{payment_method}` | 续费 | 同下单接口 + `X-Subscription-Key` |
| `POST /api/subscription/rotate` | 重置订阅 Key（可选） | `POST /api/partner/v1/subscriptions/{id}/key/rotate` |

## 5. 运行测试

```bash
pip install -r requirements.txt
python -m unittest -v test_app
```

测试只用 mock 平台，覆盖：登录与 JSON 校验、套餐过滤、完整购买与领 Key、跨用户隔离、超时后原键重试不重复建单、被拒订单不可重试、续费复用订阅、轮换 Key 及恢复、平台错误不外泄、输入校验、安全响应头、客户端配置校验和重定向处理。

## 6. 这只是示例，生产还需要

- **登录**：换成你们自己的用户体系，`user_id` 必须来自服务端登录态，不能由浏览器提交。
- **CSRF**：示例靠“写接口只收 JSON + SameSite=Lax Cookie”；你们已有 CSRF 方案的请沿用。
- **`sub_` 加密存储**：示例明文存 SQLite，生产应加密或放密钥管理服务。
- **后台补偿**：用户关闭页面后不会再轮询。建议加一个定时任务，扫描 `payment_status` 为 `pending`/`paid` 但还没领 Key 的记录，调用查单接口补齐（见接入指南第 7 节）。
- **部署**：用 gunicorn/uwsgi 等 WSGI 服务器加 HTTPS，不要用 `python app.py` 的开发服务器。
- **日志**：不要记录 `Authorization`、`X-Subscription-Key`、`checkout_url`、`sub_`、`sk-`。
