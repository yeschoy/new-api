# 野菜 API · 商户网站接入文档（订阅 Key 模式）

本文写给**要把套餐购买功能接进自己网站的商户开发者**。读完你应该知道：要向平台要什么信息、后端要建哪些表、每一步调哪个接口、每个字段什么意思、页面怎么显示、出错了怎么处理。

配套代码：[`examples/partner_website_example.py`](../examples/partner_website_example.py)，单个 Python 文件（只依赖 Flask），包含调用平台的客户端、数据表、业务逻辑和给你们前端用的接口。本文第 7 节逐个说明这些接口。

> 适用于接入方式为 **订阅 Key（`subscription_key`）** 的商户（平台创建商户时的默认方式）。托管 H5（`hosted_h5`）模式请看 [托管 H5 接入](./partner-hosted-h5.zh-CN.md)。

**目录**

1. [接入前向平台要的信息](#1-接入前向平台要的信息)
2. [整体流程](#2-整体流程)
3. [三种凭证](#3-三种凭证)
4. [通用约定（所有接口都适用）](#4-通用约定所有接口都适用)
5. [平台接口详解](#5-平台接口详解)
6. [订单状态与页面显示](#6-订单状态与页面显示)
7. [示例文件提供给前端的接口](#7-示例文件提供给前端的接口)
8. [你们后端要存的数据](#8-你们后端要存的数据)
9. [后台补偿任务](#9-后台补偿任务)
10. [错误码大全](#10-错误码大全)
11. [安全要求](#11-安全要求)
12. [常见问题](#12-常见问题)
13. [联调步骤与上线检查清单](#13-联调步骤与上线检查清单)

---

## 1. 接入前向平台要的信息

| 项目 | 说明 | 示例 |
| --- | --- | --- |
| 平台地址 | HTTPS 根地址，下面所有接口路径都拼在它后面 | `https://platform.example` |
| 商户密钥 | `pt_` 开头，只能放在你们后端 | `pt_xxxxxxxx` |
| 接入方式 | 必须是 `subscription_key` | — |
| 套餐 | 平台为你们配置的专属套餐，币种必须是 **CNY** | 套餐 ID `42` |
| 支付方式 | 平台为你们开通的支付渠道名，下单时原样传 | `alipay` |

在示例文件里，这些信息通过环境变量配置：

```bash
export PARTNER_BASE_URL='https://platform.example'
export PARTNER_API_KEY='pt_xxxxxxxx'
export PAYMENT_METHODS='alipay'
export FLASK_SECRET_KEY='一串随机长字符串'
```

## 2. 整体流程

```text
 用户浏览器                     你们的网站后端                              野菜 API 平台
     │  登录（你们自己的账号体系）    │                                            │
     │ ─────────────────────────▶ │                                            │
     │  ① 看套餐                    │  GET  /api/partner/v1/plans          (pt_) │
     │ ─────────────────────────▶ │ ─────────────────────────────────────────▶ │
     │  ② 点“购买”                  │  先在自己库里建购买记录 + 幂等键             │
     │ ─────────────────────────▶ │  POST /api/partner/v1/subscription-key-orders (pt_)
     │                             │ ─────────────────────────────────────────▶ │
     │  ◀──── checkout_url ─────── │ ◀──── order_no + checkout_url ──────────── │
     │  ③ 打开平台收银台付款 ──────────────────────────────────────────────────▶ │
     │                             │                                            │ 平台确认付款，
     │                             │                                            │ 自动开通订阅
     │  ④ 每 3 秒问一次“好了没”       │  GET  .../subscription-key-orders/{no} (pt_)│
     │ ─────────────────────────▶ │ ─────────────────────────────────────────▶ │
     │                             │  状态为 paid + fulfilled 时：                │
     │                             │  GET  .../{no}/subscription-key        (pt_)│
     │                             │ ◀──── sub_ 订阅 Key ─────────────────────── │
     │                             │  把 sub_ 存到自己库里，绑定这个用户           │
     │  ⑤ 看“我的订阅”               │  GET  /api/partner/subscription       (sub_)│
     │ ─────────────────────────▶ │ ─────────────────────────────────────────▶ │
     │  ◀── 有效期 / 额度 / 模型 Key │ ◀──── subscription + quota + api_key ───── │
     │                                                                          │
     │  ⑥ 用户拿模型 Key 调用 /v1/chat/completions ────────────────────────────▶ │
```

三个关键点：

- **平台不知道你们的用户是谁。** 下单时不传用户 ID。“哪个用户买了哪份订阅”由你们后端自己记录。
- **付款成功只看平台查单结果。** 收银台跳回你们页面、用户说“我已经付了”，都不算数。平台目前不提供回调通知（webhook），需要你们主动查。
- **用户付款后平台自动开通。** 你们领到一把 `sub_` 订阅 Key，用它能查订阅、额度，并拿到真正调模型用的 `sk-` 模型 Key。

## 3. 三种凭证

| 凭证 | 格式 | 谁持有 | 用来做什么 | 绝对不要 |
| --- | --- | --- | --- | --- |
| 商户密钥 | `pt_...` | 你们后端 | 查套餐、下单、查单、领取订阅 Key、重置订阅 Key | 放进网页、App、URL、日志；交给用户 |
| 订阅 Key | `sub_` + 64 位小写十六进制，共 68 位 | 你们后端 | 查这份订阅的状态、额度、模型 Key；续费时标识是哪份订阅 | 拿去调模型；写进日志 |
| 模型 Key | `sk-...` | 最终用户 | 调用 `/v1/models`、`/v1/chat/completions` 等模型接口 | 拿去调商户接口 |

另外，收银台链接 `checkout_url` 末尾的 `#token=pc_...` 是这笔订单的短期付款凭证，同样不要写进日志或发给第三方统计工具。

## 4. 通用约定（所有接口都适用）

| 项目 | 约定 |
| --- | --- |
| 完整地址 | `{平台地址}{接口路径}`，例如 `https://platform.example/api/partner/v1/plans` |
| 协议 | 只用 HTTPS |
| 鉴权 | 请求头 `Authorization: Bearer pt_...`；查询订阅接口用 `Bearer sub_...` |
| 请求体 | `Content-Type: application/json`，最大 2KB。**只能传文档列出的字段**，多传、字段名大小写不对、传 `null` 都会返回 `400 invalid_request` |
| URL 参数 | 不能带任何 query 参数，连一个空的 `?` 也不行 |
| 请求头 | `Authorization`、`Idempotency-Key`、`X-Subscription-Key` 每个只能出现一次 |
| 成功响应 | 直接就是业务 JSON，**没有** `{"success":true,"data":...}` 这种外层包装 |
| 错误响应 | 统一格式，见下方 |
| 时间 | 全部是 Unix 时间戳（秒） |
| 金额 | `amount` 是人民币十进制字符串，例如 `"29.90"` |
| 超时 | 建议 15 秒；不要自动跟随 HTTP 重定向（带密钥的请求不应被转发到别的地址） |
| 排障 | 错误响应带 `request_id`，找平台排查时提供它 |

**错误响应格式：**

```json
{
  "error": {
    "code": "subscription_key_not_ready",
    "message": "payment and delivery must complete before claiming the key"
  },
  "request_id": "a1b2c3d4"
}
```

- 程序判断用 **HTTP 状态码 + `error.code`**。`message` 是给开发者看的英文说明，内容可能会变，不要用它做判断，也不要直接展示给用户。
- 返回 `429` 时，响应头 `Retry-After` 是建议等待的秒数。
- 全部错误码见 [第 10 节](#10-错误码大全)。

**幂等键（`Idempotency-Key`）规则**（下单和重置 Key 两个接口需要）：

- 长度 16–64 位，只能是英文字母、数字、`-`、`_`。示例文件用 `new-` 或 `renewal-` 加 32 位随机十六进制。
- **一次购买意图固定一个键。** 先存进你们自己的库，再调用平台。
- 请求超时、断网、返回 5xx 时，用**同一个键、同样的参数**重试，平台返回原订单，不会生成第二笔。
- 每次重试都换新键是最常见的错误，会导致用户被重复扣款。

## 5. 平台接口详解

| 编号 | 接口 | 方法与路径 | 鉴权 | 示例文件中的函数 |
| --- | --- | --- | --- | --- |
| 5.1 | 查询套餐 | `GET /api/partner/v1/plans` | `pt_` | `PartnerClient.list_plans` |
| 5.2 | 新购下单 | `POST /api/partner/v1/subscription-key-orders` | `pt_` | `PartnerClient.create_order` |
| 5.3 | 续费下单 | 同上，多带 `X-Subscription-Key` | `pt_` | `PartnerClient.create_order(..., renewal_subscription_key=sub_)` |
| 5.4 | 查询订单 | `GET /api/partner/v1/subscription-key-orders/{order_no}` | `pt_` | `PartnerClient.get_order` |
| 5.5 | 领取订阅 Key | `GET /api/partner/v1/subscription-key-orders/{order_no}/subscription-key` | `pt_` | `PartnerClient.claim_subscription_key` |
| 5.6 | 查询订阅 | `GET /api/partner/subscription` | **`sub_`** | `PartnerClient.get_subscription` |
| 5.7 | 重置订阅 Key（可选） | `POST /api/partner/v1/subscriptions/{subscription_id}/key/rotate` | `pt_` | 示例文件未包含，见 5.7 |
| 5.8 | 调用模型 | `POST /v1/chat/completions` 等 | `sk-` | 由最终用户调用 |

下面的 curl 示例假设已经设置好环境变量：

```bash
BASE_URL='https://platform.example'
PARTNER_API_KEY='pt_xxxxxxxx'
```

---

### 5.1 查询套餐

**什么时候调用：** 用户打开购买页时。也用来在下单前检查用户选的套餐是否有效。

**请求**

```http
GET /api/partner/v1/plans
Authorization: Bearer pt_xxxxxxxx
```

没有请求体，没有 URL 参数。

```bash
curl -sS "$BASE_URL/api/partner/v1/plans" -H "Authorization: Bearer $PARTNER_API_KEY"
```

**响应 200**

```json
{
  "plans": [
    {
      "id": 42,
      "title": "标准月套餐",
      "subtitle": "每月 30 元额度",
      "partner_tenant_id": 7,
      "enabled": true,
      "price_amount": 29.9,
      "currency": "CNY",
      "duration_unit": "month",
      "duration_value": 1,
      "total_amount": 15000000,
      "quota_reset_period": "monthly",
      "requests_per_minute": 60,
      "quota_cny": {
        "currency": "CNY",
        "available": true,
        "total": "30.000000",
        "unlimited": false,
        "quota_per_unit": "500000",
        "usd_to_cny_rate": "1",
        "scale": 6,
        "rounding": "half_away_from_zero"
      }
    }
  ]
}
```

没有套餐时返回 `{"plans": []}`。

**响应字段**（只列接入需要的，实际可能还有其他字段，忽略即可）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | integer | 套餐 ID，下单时作为 `plan_id` 传 |
| `title` | string | 套餐名称 |
| `subtitle` | string | 套餐说明 |
| `enabled` | boolean | 是否启用。只展示 `true` 的 |
| `price_amount` | number | 标价。**实际应付金额以下单返回的 `amount` 为准** |
| `currency` | string | 币种。只有 `CNY` 能付款，其他币种下单会返回 `400 unsupported_currency` |
| `duration_unit` / `duration_value` | string / integer | 时长，商户套餐固定为 `month` / `1`，即一个日历月 |
| `total_amount` | integer | 每个周期的额度，单位是平台内部额度单位，**不是 Token 数，也不是人民币**。`0` 表示不限量 |
| `quota_reset_period` | string | 额度重置周期，商户套餐为 `monthly` |
| `requests_per_minute` | integer | 每分钟请求数限制，`0` 表示套餐不额外限速 |
| `quota_cny` | object，可能不存在 | 把 `total_amount` 换算成人民币后的**展示值**，不是售价 |
| `quota_cny.available` | boolean | 换算值能否展示。`false` 时 `total` 为 `null` |
| `quota_cny.total` | string 或 null | 每周期额度折合人民币，固定 6 位小数，例如 `"30.000000"`。不限量时为 `null` |
| `quota_cny.unlimited` | boolean | 是否不限量 |

**页面怎么显示**

| 显示内容 | 用哪个字段 |
| --- | --- |
| 价格 | `price_amount` + `currency`，例如“¥29.90 / 月” |
| 额度 | `total_amount == 0` 显示“不限量”；否则 `quota_cny.available == true` 时显示“¥30.00 额度”（把 `total` 保留 2 位小数）；`quota_cny` 不存在或不可用时显示 `total_amount` 并注明“额度单位” |
| 速率 | `requests_per_minute`，`0` 不显示或显示“不限速” |

**筛选规则：** 只展示 `enabled == true` 且 `currency == "CNY"` 的套餐。示例文件的 `purchasable_plans()` 就是这么做的。

**可能的错误：** `401 invalid_partner_secret`、`403 integration_mode_mismatch`、`429 rate_limited`、`500 server_error`。

---

### 5.2 新购下单

**什么时候调用：** 用户点“购买”时。调用之前，**先在你们库里建一条购买记录并保存幂等键**。

**请求**

```http
POST /api/partner/v1/subscription-key-orders
Authorization: Bearer pt_xxxxxxxx
Idempotency-Key: new-3f2a9c0b5d6e4f718293a4b5c6d7e8f9
Content-Type: application/json

{"plan_id":42,"payment_method":"alipay"}
```

| 位置 | 名称 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| 请求头 | `Authorization` | string | 是 | `Bearer pt_...` |
| 请求头 | `Idempotency-Key` | string | 是 | 16–64 位字母、数字、`-`、`_`。本次购买意图固定一个值 |
| 请求头 | `Content-Type` | string | 是 | `application/json` |
| 请求头 | `X-Subscription-Key` | — | **不能带** | 新购必须完全不带这个头，带空值也会被当成续费请求而拒绝 |
| 请求体 | `plan_id` | integer | 是 | 5.1 返回的套餐 `id`，大于 0 |
| 请求体 | `payment_method` | string | 是 | 平台为你们开通的支付渠道名，最长 16 字节，例如 `alipay` |

请求体**只能有这两个字段**。不要传用户 ID、价格、金额、订单状态。

```bash
curl -sS -X POST "$BASE_URL/api/partner/v1/subscription-key-orders" \
  -H "Authorization: Bearer $PARTNER_API_KEY" \
  -H "Idempotency-Key: new-3f2a9c0b5d6e4f718293a4b5c6d7e8f9" \
  -H "Content-Type: application/json" \
  -d '{"plan_id":42,"payment_method":"alipay"}'
```

**响应**：首次创建返回 `201`；用同一个幂等键、同样参数再调一次返回 `200`，内容和第一次相同（同一个订单号、同一个付款链接）。

```json
{
  "order_no": "PTO0123456789ABCDEFGHIJKLMNOPQRSTUV",
  "plan_id": 42,
  "plan_title": "标准月套餐",
  "amount": "29.90",
  "currency": "CNY",
  "payment_method": "alipay",
  "payment_status": "pending",
  "fulfillment_status": "not_ready",
  "created_at": 1800000000,
  "expires_at": 1800000300,
  "checkout_url": "https://platform.example/partner/checkout?order_no=PTO0123456789ABCDEFGHIJKLMNOPQRSTUV#token=pc_xxxxxxxx"
}
```

**响应字段**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `order_no` | string | 平台订单号，`PTO` + 32 位字母数字，共 35 位。**保存下来**，后面查单、领 Key 都要用 |
| `plan_id` / `plan_title` | integer / string | 套餐 ID 和下单时的套餐名称 |
| `amount` | string | 应付金额（人民币），例如 `"29.90"`。以这个为准，不以套餐标价为准 |
| `currency` | string | 固定 `CNY` |
| `payment_method` | string | 下单时传的支付方式 |
| `payment_status` | string | 付款状态，刚下单是 `pending`，见 [第 6 节](#6-订单状态与页面显示) |
| `fulfillment_status` | string | 开通状态，刚下单是 `not_ready`，见第 6 节 |
| `created_at` | integer | 下单时间 |
| `expires_at` | integer | 收银台截止时间，下单后 **5 分钟**。用同一个键重放不会延长 |
| `checkout_url` | string | 平台收银台地址，让用户打开它付款。**只有下单接口返回，查单接口不返回**，所以要保存下来 |

**拿到响应后要做的事：**

1. 把 `order_no`、`checkout_url`、`amount`、`payment_status`、`fulfillment_status`、`expires_at` 存进这条购买记录。
2. 把 `checkout_url` 返回给当前用户的前端。
3. 前端在新窗口打开：`window.open(checkout_url, '_blank', 'noopener,noreferrer')`，或直接跳转。不要放进 iframe，不要改链接里的任何部分。收银台域名可能和接口域名不同，这是正常的。

**下单失败怎么处理**

| 情况 | 你们后端怎么做 | 给用户的提示 |
| --- | --- | --- |
| 超时、连不上、返回的不是 JSON | 购买记录和幂等键保持不变 | “提交未完成，请点重试”。重试时用**原幂等键、原参数**再调一次 |
| `503 payment_unavailable`、`500 server_error` | 同上 | 同上 |
| `429 rate_limited` | 等 `Retry-After` 秒后再试 | “请求太频繁，请稍后再试” |
| `400 invalid_request` | 代码有问题，检查请求头和请求体 | “下单失败，请联系客服” |
| `400 unsupported_currency`、`404 plan_not_found` | 把这条记录标为“已拒绝”，不再重试 | “该套餐暂不可购买” |
| `409 idempotency_conflict` | 同一个键传了不同参数，代码有问题；标为已拒绝 | “请重新发起购买” |
| `401 invalid_partner_secret` | 商户密钥错误或被更换，报警 | “系统维护中” |
| `403 integration_mode_mismatch` | 商户接入方式不对，联系平台 | “系统维护中” |

示例文件中对应 `submit_order()`：可重试的错误只记 `last_error`；不可重试的错误同时记 `rejected_code`，前端据此决定显示“重试”还是“重新购买”。

---

### 5.3 续费下单

**什么时候调用：** 已经有订阅的用户想延长有效期时。

和新购用**同一个接口**，区别只有两点：多带一个 `X-Subscription-Key` 头，值是这个用户当前的 `sub_`；用一个新的幂等键（一次新的续费是一次新的购买意图）。

```http
POST /api/partner/v1/subscription-key-orders
Authorization: Bearer pt_xxxxxxxx
X-Subscription-Key: sub_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
Idempotency-Key: renewal-8d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a
Content-Type: application/json

{"plan_id":42,"payment_method":"alipay"}
```

```bash
curl -sS -X POST "$BASE_URL/api/partner/v1/subscription-key-orders" \
  -H "Authorization: Bearer $PARTNER_API_KEY" \
  -H "X-Subscription-Key: $SUBSCRIPTION_KEY" \
  -H "Idempotency-Key: renewal-8d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a" \
  -H "Content-Type: application/json" \
  -d '{"plan_id":42,"payment_method":"alipay"}'
```

响应格式和新购完全一样。后续流程也一样：保存记录、让用户打开 `checkout_url` 付款、查单直到 `paid + fulfilled`。

**续费规则：**

- `plan_id` 必须和原订阅的套餐相同，否则返回 `404 subscription_not_found`。
- 生效中和已自然到期的订阅都能续费；已取消的不能。
- 开通后**订阅 ID、`sub_`、模型 Key 都不变**，有效期从“原到期时间”和“开通时间”中较晚的那个起延长一个日历月。
- 提前续费不会立即增加当期额度。已到期后再续费，不带回旧周期剩下的额度。
- `X-Subscription-Key` 错误、为空、已被重置过，都会返回 `401 invalid_subscription_key`，**不会**自动变成新购。

**新购还是续费：** 已有订阅的用户应该引导走续费。新购会生成另一份完全独立的订阅（新的 `sub_`、新的模型 Key），平台不会合并。

**续费特有的错误：** `401 invalid_subscription_key`、`404 subscription_not_found`，其他同 5.2。

---

### 5.4 查询订单

**什么时候调用：** 用户打开收银台后，你们前端轮询你们后端时；后台补偿任务里。

```http
GET /api/partner/v1/subscription-key-orders/PTO0123456789ABCDEFGHIJKLMNOPQRSTUV
Authorization: Bearer pt_xxxxxxxx
```

| 位置 | 名称 | 说明 |
| --- | --- | --- |
| 路径 | `order_no` | 下单返回的订单号 |

```bash
curl -sS "$BASE_URL/api/partner/v1/subscription-key-orders/$ORDER_NO" \
  -H "Authorization: Bearer $PARTNER_API_KEY"
```

**响应 200**：字段和下单响应相同，但**没有 `checkout_url`**；开通后多一个 `subscription_id`。

```json
{
  "order_no": "PTO0123456789ABCDEFGHIJKLMNOPQRSTUV",
  "plan_id": 42,
  "plan_title": "标准月套餐",
  "amount": "29.90",
  "currency": "CNY",
  "payment_method": "alipay",
  "payment_status": "paid",
  "fulfillment_status": "fulfilled",
  "created_at": 1800000000,
  "expires_at": 1800000300,
  "subscription_id": 123
}
```

| 新增字段 | 类型 | 说明 |
| --- | --- | --- |
| `subscription_id` | integer，可能不存在 | 这笔订单对应的平台订阅 ID。开通前一般没有 |

**判断规则：** 只有 `payment_status == "paid"` **并且** `fulfillment_status == "fulfilled"` 才算开通成功，这时去调 5.5 领取订阅 Key。其他状态怎么显示见 [第 6 节](#6-订单状态与页面显示)。

**轮询建议：** 前端每 3–5 秒问一次你们后端，你们后端再查平台。页面关闭就停，最多轮询 15 分钟。用户关掉页面的情况交给 [后台补偿任务](#9-后台补偿任务)。

这个接口只读，不会触发付款或开通。

**可能的错误：** `404 order_not_found`（订单号不存在或不属于你们商户，检查是否拼错）、`401 invalid_partner_secret`、`429 rate_limited`、`500 server_error`。

---

### 5.5 领取订阅 Key

**什么时候调用：** 查单看到 `paid + fulfilled` 之后，立即调用。

```http
GET /api/partner/v1/subscription-key-orders/PTO0123456789ABCDEFGHIJKLMNOPQRSTUV/subscription-key
Authorization: Bearer pt_xxxxxxxx
```

```bash
curl -sS "$BASE_URL/api/partner/v1/subscription-key-orders/$ORDER_NO/subscription-key" \
  -H "Authorization: Bearer $PARTNER_API_KEY"
```

**响应 200**

```json
{
  "order_no": "PTO0123456789ABCDEFGHIJKLMNOPQRSTUV",
  "subscription_id": 123,
  "subscription_key": "sub_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "key_version": 1
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `order_no` | string | 订单号 |
| `subscription_id` | integer | 平台订阅 ID |
| `subscription_key` | string | 订阅 Key，`sub_` + 64 位小写十六进制。**高度敏感**，能用它拿到模型 Key |
| `key_version` | integer | Key 的版本号，从 1 开始，重置一次加 1。只有要做“重置 Key”功能时才需要保存 |

**拿到后要做的事：** 把 `subscription_id`、`subscription_key`（和 `key_version`）存进你们的订阅表，`user_id` 填这笔购买记录所属的用户。续费订单领到的是同一份订阅，更新即可。

**注意：**

- 订单还没 `paid + fulfilled` 时调用，返回 `409 subscription_key_not_ready`，继续等就行。
- 重复调用返回同一把当前 Key，可以放心重试。
- **调用之前必须在你们库里确认这个订单属于当前登录用户。** 不要做成“前端传订单号就返回 Key”的接口，否则任何人拿到订单号都能领走 Key。

**可能的错误：** `409 subscription_key_not_ready`、`404 order_not_found`、`404 subscription_key_not_found`（绑定异常，带订单号联系平台）、`503 subscription_key_unavailable`（平台异常，联系平台）。

---

### 5.6 查询订阅（额度和模型 Key）

**什么时候调用：** 用户打开“我的订阅”页时。

这个接口用 **`sub_` 鉴权，不带商户密钥**。

```http
GET /api/partner/subscription
Authorization: Bearer sub_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

```bash
curl -sS "$BASE_URL/api/partner/subscription" -H "Authorization: Bearer $SUBSCRIPTION_KEY"
```

**响应 200（生效中）**

```json
{
  "subscription": {
    "id": 123,
    "plan_id": 42,
    "plan_title": "标准月套餐",
    "status": "active",
    "start_time": 1800000000,
    "end_time": 1802678400,
    "requests_per_minute": 60
  },
  "quota": {
    "quota_total": "15000000",
    "quota_used": "16008",
    "quota_remaining": "14983992",
    "quota_unlimited": false,
    "quota_usable": true,
    "next_reset_time": 1801440000
  },
  "quota_cny": {
    "currency": "CNY",
    "available": true,
    "total": "30.000000",
    "used": "0.032016",
    "remaining": "29.967984",
    "unlimited": false,
    "usable": true,
    "quota_per_unit": "500000",
    "usd_to_cny_rate": "1",
    "scale": 6,
    "rounding": "half_away_from_zero"
  },
  "api_key": "sk-xxxxxxxxxxxxxxxx"
}
```

**`subscription` 字段**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | integer | 平台订阅 ID |
| `plan_id` / `plan_title` | integer / string | 套餐 ID 和名称 |
| `status` | string | `active` 生效中，`expired` 已到期，`cancelled` 已取消 |
| `start_time` / `end_time` | integer | 开始时间、到期时间 |
| `requests_per_minute` | integer | 每分钟请求数限制 |

**`quota` 字段**（原始额度，单位是平台内部额度单位，全部是**字符串**）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `quota_total` | string | 本周期总额度。`"0"` 表示不限量 |
| `quota_used` | string | 本周期已用 |
| `quota_remaining` | string | 当前可用余额。到期或取消后固定为 `"0"` |
| `quota_unlimited` | boolean | 是否不限量 |
| `quota_usable` | boolean | **现在能不能用**。判断能否使用请看这个字段，不要用“剩余 > 0”推断 |
| `next_reset_time` | integer | 下次额度重置时间。`0` 表示没有 |
| `historical_quota_remaining` | string，可能不存在 | 只在到期或取消后出现，表示到期时剩下多少，**不能再用** |

**`quota_cny` 字段**（额度折合人民币的展示值，可能不存在）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `currency` | string | 固定 `CNY` |
| `available` | boolean | 换算值能否展示。`false` 时下面三个金额都是 `null`，请退回显示原始额度 |
| `reason` | string，可能不存在 | `available == false` 时的原因 |
| `total` | string 或 null | 本周期总额度折合人民币。不限量时为 `null` |
| `used` | string 或 null | 已用折合人民币 |
| `remaining` | string 或 null | 可用余额折合人民币。不限量时为 `null`；到期或取消后为 `"0.000000"` |
| `historical_remaining` | string，可能不存在 | 到期时剩余额度折合人民币，不能再用 |
| `unlimited` / `usable` | boolean | 同 `quota_unlimited` / `quota_usable` |
| `scale` | integer | 固定 `6`，金额都是 6 位小数 |

**`api_key`**：模型 Key，用户拿它调用模型接口。订阅到期或取消后**这个字段不存在**。

**页面怎么显示**

| 显示内容 | 用哪个字段 | 注意 |
| --- | --- | --- |
| 套餐 | `subscription.plan_title` | |
| 状态 | `subscription.status` | `active` 生效中 / `expired` 已到期 / `cancelled` 已取消 |
| 有效期至 | `subscription.end_time` | |
| 剩余额度 | 不限量显示“不限量”；否则 `quota_cny.available == true` 时显示“¥29.97 / ¥30.00”；否则显示 `quota_remaining` 并注明“额度单位” | 金额保留 2 位小数显示 |
| 能否使用 | `quota.quota_usable` | 不限量时剩余可能是 0 但可以用 |
| 下次重置 | `quota.next_reset_time` | `0` 不显示 |
| 模型 Key | `api_key` | 只返回给这份订阅所属的已登录用户；建议默认打码，点击再显示 |
| 续费按钮 | `status` 为 `active` 或 `expired` 时显示 | `cancelled` 不显示 |

**数值注意事项：**

- `quota_*` 是十进制字符串，数值可能超过 JavaScript 能精确表示的范围。前端**不要**转成 Number 再计算，直接显示或用大数库。
- `quota_cny` 的金额是 6 位小数字符串。数值很小时可能显示为 `"0.000000"`，但其实还有额度，这时显示“不足 ¥0.01”，不要显示“0 元”或“已用完”。
- `quota_cny` 只用于展示，不是余额、不是售价，不参与计费。

**可能的错误：** `401 invalid_subscription_key`（Key 错误或已被重置，用首次开通的订单号重新调 5.5 领取当前 Key）、`403 account_disabled`、`409 credential_unavailable`（联系平台）。

---

### 5.7 重置订阅 Key（可选）

**什么时候调用：** 怀疑某个 `sub_` 泄露时。重置后旧 `sub_` 立即失效，**模型 Key 和订阅权益都不变**。示例文件没有包含这个功能；要做的话，订阅表需要多存 `key_version` 和首次开通的订单号。

```http
POST /api/partner/v1/subscriptions/123/key/rotate
Authorization: Bearer pt_xxxxxxxx
Idempotency-Key: rotate-0000000123-v000001
Content-Type: application/json

{"expected_version":1}
```

| 位置 | 名称 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| 路径 | `subscription_id` | integer | 是 | 要重置的订阅 ID |
| 请求头 | `Idempotency-Key` | string | 是 | 建议用“订阅 ID + 当前版本”拼出来，例如 `rotate-0000000123-v000001`。这样响应丢失后再点一次仍是同一次重置 |
| 请求体 | `expected_version` | integer | 是 | 你们库里保存的当前 `key_version` |

**响应 200**

```json
{"subscription_id": 123, "subscription_key": "sub_新的64位十六进制", "key_version": 2}
```

把新的 `subscription_key` 和 `key_version` 更新到库里。

**可能的错误：** `409 subscription_key_changed`（版本落后，比如别处已经重置过：用首次开通的订单号调 5.5，拿到当前 Key 和版本）、`409 idempotency_conflict`、`404 subscription_not_found`。

---

### 5.8 用户调用模型

用 5.6 拿到的 `sk-` 模型 Key，接口兼容 OpenAI 格式：

```bash
# 查看可用模型
curl -sS "$BASE_URL/v1/models" -H "Authorization: Bearer sk-xxxxxxxx"

# 对话
curl -sS "$BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer sk-xxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"<从 /v1/models 里选一个>","messages":[{"role":"user","content":"你好"}]}'
```

Python（`pip install openai`）：

```python
from openai import OpenAI

client = OpenAI(api_key='sk-xxxxxxxx', base_url='https://platform.example/v1')
reply = client.chat.completions.create(
    model='<MODEL_ID>',
    messages=[{'role': 'user', 'content': '你好'}],
)
print(reply.choices[0].message.content)
```

额度用完后模型请求会被拒绝。`sub_` 不能用来调模型。

## 6. 订单状态与页面显示

订单有两个状态字段：`payment_status` 表示付款，`fulfillment_status` 表示开通。

| `payment_status` | 含义 |
| --- | --- |
| `pending` | 还没确认收到付款 |
| `paid` | 已确认付款 |
| `expired` | 超过收银台截止时间仍未付款 |
| `failed` | 付款失败 |

| `fulfillment_status` | 含义 |
| --- | --- |
| `not_ready` | 还没付款，没开始开通 |
| `pending` | 已付款，正在开通 |
| `fulfilled` | 开通完成 |
| `failed_retryable` | 已付款但开通暂时失败，平台会自动重试 |

**组合起来怎么显示、下一步做什么：**

| `payment_status` | `fulfillment_status` | 页面显示 | 下一步 |
| --- | --- | --- | --- |
| `pending` | `not_ready` | 待付款，显示“去付款”按钮和截止时间 | 继续轮询 |
| `pending`，且已过 `expires_at` | `not_ready` | 收银台已过期；如果已经付款请稍候 | 继续查几次。过期不代表支付渠道已关单，晚到的付款仍会开通 |
| `paid` | `pending` | 已付款，正在开通 | 继续轮询。**不要让用户再付一次** |
| `paid` | `failed_retryable` | 已付款，开通稍有延迟 | 继续轮询，平台会自动恢复。长时间不变就带订单号联系平台 |
| `paid` | `fulfilled` | **开通成功** | 调 5.5 领取订阅 Key |
| `expired` | 任意 | 未付款，已过期 | 停止轮询。用户还想买就重新发起（新记录、新幂等键） |
| `failed` | 任意 | 付款失败 | 同上 |

示例文件把这些情况简化成一个 `state` 字段返回给前端，见 [第 7 节](#7-示例文件提供给前端的接口)。

## 7. 示例文件提供给前端的接口

这一节是 `partner_website_example.py` 提供给**你们自己前端**的接口。它们不是平台接口，你们可以按自己的风格改路径和字段。

通用说明：

- 所有接口都要求用户已登录（示例用 Flask session 模拟，`current_user_id()` 处要换成你们自己的登录）。未登录返回 `401`，`error.code` 为 `login_required`。
- POST 请求体用 JSON。
- 错误格式：`{"error": {"code": "...", "message": "给用户看的中文提示"}, "request_id": "..."}`。`message` 已经是中文提示语，可以直接展示。

### 7.1 订单对象（purchase）

下面几个接口都会返回这个对象：

```json
{
  "id": 15,
  "kind": "new",
  "plan_id": 42,
  "order_no": "PTO0123456789ABCDEFGHIJKLMNOPQRSTUV",
  "amount": "29.90",
  "state": "awaiting_payment",
  "error_code": null,
  "checkout_url": "https://platform.example/partner/checkout?order_no=...#token=pc_..."
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 你们库里的购买记录 ID，后续查询、重试用它 |
| `kind` | `new` 新购，`renewal` 续费 |
| `order_no` | 平台订单号，下单失败时为 `null` |
| `amount` | 应付金额 |
| `checkout_url` | 只有 `state == "awaiting_payment"` 时有值，其他时候为 `null` |
| `error_code` | 最近一次错误的错误码，没有错误时为 `null` |
| `state` | 给前端判断显示什么，取值见下表 |

| `state` | 含义 | 前端显示 |
| --- | --- | --- |
| `submit_failed` | 下单请求超时或平台暂时不可用 | “提交未完成”+“重试”按钮（调 7.4） |
| `rejected` | 平台明确拒绝（套餐下架等） | “无法购买”，引导重新选择套餐 |
| `awaiting_payment` | 待付款 | “去付款”按钮（打开 `checkout_url`），开始轮询 7.3 |
| `checkout_expired` | 收银台已过期但还没收到付款 | “收银台已过期，如已付款请稍候”，继续轮询 |
| `paid_delivering` | 已付款，正在开通 | “已付款，正在开通”，继续轮询，不显示付款按钮 |
| `completed` | 开通成功，订阅 Key 已保存 | “开通成功”，停止轮询，刷新“我的订阅” |
| `expired` | 未付款，已过期 | “已过期”，停止轮询 |
| `failed` | 付款失败 | “付款失败”，停止轮询 |

### 7.2 购买：`POST /api/yecai/purchases`

请求：

```json
{"plan_id": 42, "payment_method": "alipay"}
```

| HTTP | 含义 | 响应 |
| --- | --- | --- |
| `201` | 下单成功 | `{"purchase": {...}}`，`state` 为 `awaiting_payment` |
| `400` | 参数不对（`invalid_request`） | 错误对象 |
| `404` | 套餐不存在或已下架（`plan_not_found`） | 错误对象 |
| `503` / `429` | 平台超时或繁忙，**记录已保存，可以重试** | 错误对象 + `purchase`（`state` 为 `submit_failed`） |
| `409` | 平台拒绝下单 | 错误对象 + `purchase`（`state` 为 `rejected`） |

前端拿到 `checkout_url` 后打开收银台，然后每 3 秒调一次 7.3。

### 7.3 查询付款结果：`GET /api/yecai/purchases/<id>`

每次调用时，后端都会去平台查单；发现 `paid + fulfilled` 就自动领取订阅 Key 并保存。

响应 `200`：`{"purchase": {...}}`。前端根据 `state` 决定继续轮询还是停止（停止条件：`completed`、`expired`、`failed`、`rejected`）。

只能查自己的订单，查别人的返回 `404`。

### 7.4 重试下单：`POST /api/yecai/purchases/<id>/retry`

请求体：`{}`。只对 `state == "submit_failed"`（或未付款）的记录有效，使用原幂等键，不会生成第二笔订单。

| HTTP | 含义 |
| --- | --- |
| `201` | 成功，返回 `{"purchase": {...}}` |
| `409` | `not_retryable`，这条记录已被拒绝或已付款，不能重试 |
| `503` / `429` | 平台仍不可用，稍后再试 |

### 7.5 套餐列表：`GET /api/yecai/plans`

响应 `200`：

```json
{
  "plans": [
    {"id": 42, "title": "标准月套餐", "subtitle": "每月 30 元额度", "price_amount": 29.9,
     "currency": "CNY", "duration_unit": "month", "duration_value": 1,
     "quota_cny": {"available": true, "total": "30.000000", "unlimited": false, "...": "..."}}
  ]
}
```

已经过滤掉未启用和非 CNY 的套餐。字段含义同 5.1。

### 7.6 我的订阅：`GET /api/yecai/subscription`

没有订阅时：`{"subscription": null}`。

有订阅时：

```json
{
  "subscription": {"id": 123, "plan_title": "标准月套餐", "status": "active", "end_time": 1802678400, "...": "..."},
  "quota": {"quota_usable": true, "quota_unlimited": false, "...": "..."},
  "quota_cny": {"available": true, "total": "30.000000", "remaining": "29.967984", "...": "..."},
  "api_key": "sk-xxxxxxxx"
}
```

字段含义和显示方法同 5.6。

### 7.7 续费：`POST /api/yecai/subscription/renew`

请求：

```json
{"payment_method": "alipay"}
```

后端自动使用该用户当前的订阅和套餐。响应和 7.2 相同（`kind` 为 `renewal`）。没有订阅时返回 `404 subscription_not_found`。付款后同样轮询 7.3。

## 8. 你们后端要存的数据

两张表。示例文件用 SQLite，下面是 MySQL 写法，PostgreSQL 类似。

```sql
-- 每一次购买（新购或续费）一条记录
CREATE TABLE yecai_purchases (
    id                 BIGINT PRIMARY KEY AUTO_INCREMENT,
    user_id            VARCHAR(64)  NOT NULL,           -- 你们网站的用户 ID
    kind               VARCHAR(16)  NOT NULL,           -- new | renewal
    plan_id            BIGINT       NOT NULL,
    payment_method     VARCHAR(16)  NOT NULL,
    idempotency_key    VARCHAR(64)  NOT NULL UNIQUE,    -- 调平台之前生成并保存
    subscription_id    BIGINT       NULL,               -- 续费时是目标订阅；新购开通后回填
    order_no           VARCHAR(35)  NULL UNIQUE,        -- 平台订单号
    checkout_url       TEXT         NULL,               -- 付款链接（敏感，不写日志）
    amount             VARCHAR(20)  NULL,               -- 应付金额，如 "29.90"
    payment_status     VARCHAR(16)  NULL,
    fulfillment_status VARCHAR(20)  NULL,
    expires_at         BIGINT       NULL,               -- 收银台截止时间（Unix 秒）
    key_claimed        TINYINT      NOT NULL DEFAULT 0, -- 是否已领取订阅 Key
    rejected_code      VARCHAR(40)  NULL,               -- 平台明确拒绝的错误码，不能重试
    last_error         VARCHAR(40)  NULL,
    created_at         BIGINT       NOT NULL,
    INDEX idx_user (user_id, id)
);

-- 已开通的订阅，归属到你们的用户
CREATE TABLE yecai_subscriptions (
    subscription_id  BIGINT PRIMARY KEY,                -- 平台订阅 ID
    user_id          VARCHAR(64)  NOT NULL,
    plan_id          BIGINT       NOT NULL,
    subscription_key VARCHAR(68)  NOT NULL,             -- sub_...，建议加密存储
    created_at       BIGINT       NOT NULL,
    INDEX idx_user (user_id, created_at)
    -- 要做“重置订阅 Key”（5.7）时，再加：
    -- key_version     INT          NOT NULL,
    -- source_order_no VARCHAR(35)  NOT NULL            -- 首次开通的订单号
);
```

**为什么一定要先存幂等键再调平台：** 下单请求可能已经在平台成功了，但响应在网络上丢了。只要你们库里有这个键，用户点“重试”时用同一个键再发一次，平台就返回原订单。如果没存，只能换新键，用户就可能付两次钱。

## 9. 后台补偿任务

用户付完款直接关掉页面很常见。这时前端轮询停了，订单还没领 Key。需要一个定时任务，每 1–5 分钟把“最近 2 天、有订单号、还没领 Key、没被拒绝、状态是 `pending` 或 `paid`”的记录查一遍。

示例文件已经写好，配一个 crontab 即可：

```cron
* * * * * cd /path/to/app && PARTNER_BASE_URL=... PARTNER_API_KEY=... python partner_website_example.py sync
```

对应代码是 `sync_pending_purchases()`，逻辑：

```python
for purchase in 最近 2 天内还没领 Key 的订单:
    order = 查单(purchase.order_no)                 # 5.4
    更新本地状态(order)
    if order 是 paid + fulfilled:
        claim = 领取订阅Key(purchase.order_no)       # 5.5
        保存到订阅表(purchase.user_id, claim)
```

## 10. 错误码大全

| HTTP | `error.code` | 含义 | 你们怎么处理 | 能否用原幂等键重试 |
| --- | --- | --- | --- | --- |
| 400 | `invalid_request` | 参数、请求头或 JSON 格式不对，或 URL 带了参数 | 检查代码 | 否 |
| 400 | `unsupported_currency` | 套餐币种不是 CNY | 联系平台改套餐 | 否 |
| 401 | `invalid_partner_secret` | 商户密钥错误、已更换，或商户被停用 | 检查配置，联系平台 | 否 |
| 401 | `invalid_subscription_key` | `sub_` 错误或已被重置 | 用首次开通的订单号重新领取（5.5） | 否 |
| 403 | `integration_mode_mismatch` | 商户接入方式不是 subscription_key | 联系平台 | 否 |
| 403 | `account_disabled` | 商户或用户账号被禁用 | 联系平台 | 否 |
| 404 | `plan_not_found` | 套餐不存在、未启用或不属于你们 | 刷新套餐列表 | 否 |
| 404 | `order_not_found` | 订单不存在或不属于你们 | 检查订单号 | 否 |
| 404 | `subscription_not_found` | 续费或重置的目标订阅不可用（已取消、套餐不一致） | 引导用户新购 | 否 |
| 404 | `subscription_key_not_found` | 订阅绑定异常 | 带订单号联系平台 | 否 |
| 409 | `subscription_key_not_ready` | 订单还没 `paid + fulfilled` | 继续等，稍后再领 | 是（就是等待后再调） |
| 409 | `credential_unavailable` | 模型 Key 不可用 | 联系平台 | 否 |
| 409 | `idempotency_conflict` | 同一个幂等键传了不同参数 | 修代码。不要靠换键“解决”超时 | 否 |
| 409 | `subscription_key_changed` | 重置时版本落后 | 重新领取当前 Key（5.5） | 否 |
| 429 | `rate_limited` | 请求太频繁 | 等 `Retry-After` 秒 | **是** |
| 500 | `server_error` | 平台内部错误 | 记下 `request_id`，稍后重试 | **是** |
| 503 | `payment_unavailable` | 支付通道暂不可用 | 稍后重试 | **是** |
| 503 | `subscription_key_unavailable` | 平台 Key 服务异常 | 联系平台 | 否 |
| — | （超时、断网、非 JSON） | 不确定订单是否已创建 | 稍后重试 | **是** |

**找平台排查问题时提供：** 订单号、错误码、`request_id`、发生时间。**不要**发送 `pt_`、`sub_`、`sk-` 或完整的收银台链接。

## 11. 安全要求

- `pt_` 只放在服务端，从环境变量或密钥管理服务读取。不进代码仓库、不进前端代码、不进日志。
- 你们后端的每个接口都要按**当前登录用户**过滤数据：用户只能看到自己的购买记录、订阅和模型 Key。
- `user_id` 必须取自服务端登录态，不接受前端传来的用户 ID。
- `sub_` 建议加密存储；`sk-` 只返回给订阅所属的用户。
- 日志、错误上报、埋点里过滤掉：`Authorization`、`X-Subscription-Key`、`checkout_url`、`sub_`、`sk-`。
- 平台返回的 `message` 不要原样展示给用户，按错误码换成你们自己的提示语。
- 写接口要有 CSRF 防护（沿用你们网站现有的方案）。
- 生产环境用 gunicorn / uwsgi 等部署并启用 HTTPS，不要用 `python partner_website_example.py` 自带的开发服务器。

## 12. 常见问题

**用户付款后，页面一直显示“待付款”？**
平台确认付款通常需要几秒。继续轮询即可。如果超过几分钟仍是 `pending`，带订单号联系平台核实。

**收银台过期了，但用户说已经付款了？**
不要让用户重新付款。继续查原订单，晚到的付款仍会开通。补偿任务会在 2 天内持续检查。

**下单超时了，能直接换个幂等键再下一次吗？**
不能。超时时订单可能已经建好了，换新键会生成第二笔订单。必须用原幂等键重试。

**同一个用户买两次新购会怎样？**
会得到两份独立的订阅（两个 `sub_`、两个模型 Key）。平台不会合并。已有订阅的用户请引导走续费。

**`sub_` 能直接给用户吗？**
可以，但不推荐。示例的做法是 `sub_` 只存在你们后端，用户只看到模型 Key。

**`quota_cny.remaining` 是 `"0.000000"`，额度用完了吗？**
不一定。判断能否使用请看 `quota.quota_usable`。数值极小时也会显示为 0。

**怎么区分测试订单和正式订单？**
平台没有沙箱环境。联调时用最便宜的套餐下一笔真实订单。

**平台会主动通知我们付款结果吗？**
目前不会，没有 webhook。用前端轮询加后台补偿任务。

## 13. 联调步骤与上线检查清单

**联调步骤：**

1. 配好 `PARTNER_BASE_URL` 和 `PARTNER_API_KEY`，用 5.1 的 curl 查一次套餐，确认密钥、地址正确，套餐币种是 CNY。
2. 运行示例文件，登录后调 7.5 看套餐。
3. 用最便宜的套餐下一笔真实订单（7.2），打开 `checkout_url` 付款。
4. 轮询 7.3 直到 `state == "completed"`，再调 7.6 看到额度和模型 Key。
5. 用模型 Key 按 5.8 调一次模型。
6. 调 7.7 续费一次，确认有效期延长、订阅 ID 和模型 Key 不变。
7. 付完款立即关掉页面，等一分钟，确认补偿任务把订单补成 `completed`。

**上线检查清单：**

- [ ] 已确认商户接入方式是 `subscription_key`，套餐是 CNY，支付渠道名正确
- [ ] `pt_` 只在服务端配置；日志里搜不到 `pt_`、`sub_`、`sk-`、`checkout_url`
- [ ] 购买记录在调平台**之前**保存，超时重试时幂等键不变
- [ ] 只有 `paid + fulfilled` 才领 Key、显示“开通成功”
- [ ] `paid` 但还没开通时，页面不提示再次付款
- [ ] 补偿任务已配置并验证过
- [ ] 所有查询都按当前用户过滤，换个账号看不到别人的订单和 Key
- [ ] 额度按字符串处理；不限量显示“不限量”；`quota_cny` 不可用时退回显示原始额度
- [ ] 已有订阅的用户引导走续费
- [ ] 用真实小额订单完整走通：下单 → 付款 → 开通 → 查订阅 → 调模型 → 续费

---

参考资料：[订阅 Key API 字段完整定义](./partner-subscription-key-api.zh-CN.md)、[OpenAPI 文件](./openapi/partner-subscription-key.openapi.json)（可导入 Apifox / Postman）、[带演示页面的 Flask 完整示例](../examples/partner-subscription-key-web-flask/README.md)。
