# 订阅 Key API Python 示例

这是一个**独立的 Python 3.9+ 命令行 Demo**，仅使用标准库，无需 pip 安装、不读取 `.env`、不修改平台代码或数据库配置。使用当前分支的订阅 Key API，不使用已停用的直接 `POST /subscription-orders` 协议。

接口契约：[商户订阅 Key API](../../docs/partner-subscription-key-api.zh-CN.md) · [OpenAPI](../../docs/openapi/partner-subscription-key.openapi.json)。

## 1. 一条命令离线演示

在仓库根目录执行：

```bash
python3 examples/partner-subscription-key-demo-python/demo.py
```

默认 **MOCK**，不读取真实凭证、不访问网络、不扣款。依次展示：

```text
查询套餐（pt_）
  → 新购订单（pt_ + 固定幂等键，不传 external_user_id）
  → 收银台地址和 pending / not_ready
  → 仅在 mock 内存中模拟可信付款与交付
  → 查单确认 paid + fulfilled
  → 商户领取 sub_ 和 key_version（pt_）
  → 买家独立查询订阅、精确额度及 Coding Key（仅 sub_）
```

默认将 `sub_`、`sk-` 和完整收银台链接脱敏（`pt_` 在任何模式下都不展示）。在**私人终端**查看模拟凭证或演示续费：

```bash
python3 examples/partner-subscription-key-demo-python/demo.py --show-secrets
python3 examples/partner-subscription-key-demo-python/demo.py flow --renew
python3 examples/partner-subscription-key-demo-python/demo.py --help
```

续费演示使用预置订阅 `100`，新购演示交付订阅 `101`。模拟数据每次进程启动都重置，不支持通过另一次 mock 命令恢复上次创建的订单；跨请求的重试、领钥和轮换回归由测试在同一个内存实例中验证。mock 只用于说明协议，其 30 天续期近似值不替代后端的日历月算法。

## 2. 配置真实环境：先只读查套餐

先确认实际 HTTPS API 根地址和商户的 `integration_mode=subscription_key`。**不要直接把真实商户密钥写入命令参数、源码或文档。** 使用 shell 的隐藏输入，将本次提供的 `pt_` Key 设置为 `PARTNER_API_KEY`：

```bash
# zsh / macOS
read -r -s 'PARTNER_API_KEY?请输入商户 API Key: '; printf '\n'
export PARTNER_API_KEY
export PARTNER_BASE_URL='https://platform.example' # 替换为确认后的真实根地址

python3 examples/partner-subscription-key-demo-python/demo.py plans --live
```

Bash 的隐藏输入对应写法为 `read -r -s -p '请输入商户 API Key: ' PARTNER_API_KEY; printf '\n'`，随后同样执行 `export PARTNER_API_KEY`。

- `--live` 才访问真实接口；省略时始终离线模拟，即使已经设置了真实 Key。
- `PARTNER_BASE_URL` 必须是根地址，例如 `https://平台域名`；不接受路径、userinfo、query（含空 `?`）或 fragment。
- 不提供默认线上域名、不假定任何套餐 ID 或支付渠道已经配置。
- 套餐目录可见不等于可支付；Demo 会拒绝用非 CNY 套餐下单，不会擅自换算货币或修改套餐。
- 真实接口是否已部署、支付渠道是否可用，需实际环境另行确认。离线测试通过不代表线上验收完成。

## 3. 真实新购：明确允许下单，买家手动付款

仅在已授权联调的环境执行。以下 `42` 和 `alipay` 都是**占位示例**，必须按实际配置替换：

```bash
python3 examples/partner-subscription-key-demo-python/demo.py flow --live --allow-write \
  --plan-id 42 \
  --payment-method alipay \
  --idempotency-key demo-purchase-intent-000001 \
  --wait-seconds 900 \
  --show-secrets
```

1. 下单前输出 `intent_keep_for_retry`。商户应保留原套餐、支付方式和幂等键；Demo 不写状态文件。
2. 创建订单后输出 `order_no` 和平台返回的 `checkout_url`。完整链接带短期访问凭证，仅在 `--show-secrets` 下显示，不要保存到公开日志。
3. 买家**手动打开平台收银台链接**并完成支付。Demo 不自动打开浏览器、不代付、不伪造支付回调。
4. 每 5 秒串行查单，默认最多等待 900 秒；`--wait-seconds` 可设置为 0–3600，0 表示仅查一次。单次网络请求超时为 15 秒，等待期限可能多出最后一次请求耗时。
5. 只有 `paid + fulfilled` 才领取 `sub_`，随后仅凭它查询关联订阅、额度和 Coding Key。
6. `paid + pending/failed_retryable` 继续等交付，**不会要求再次付款**。订阅 Key 及 Coding Key 仅在当前进程内存和显式敏感输出中使用，不落盘。

**一次购买意图固定一个幂等键。** 网络超时、503 或终端中断后，恢复付款链接应重新执行**完全相同的下单命令**；不要换键创造第二笔订单。`--wait-seconds 0` 适合只获取付款链接、暂不长时间等待；未完成交付会以非零状态退出，并保留原订单号。

有明确的新购买意图时才使用新幂等键。生产商户需在自己的受控存储中保存意图、原参数、幂等键、订单号及买家归属；本示例不实现生产订单管理。

## 4. 中断后恢复：只查原单，不重新下单

```bash
python3 examples/partner-subscription-key-demo-python/demo.py resume --live \
  --order-no PTO0123456789ABCDEFGHIJKLMNOPQRSTUV \
  --wait-seconds 900 \
  --show-secrets
```

这里不需要 `--allow-write`，只会调用查单、领钥和独立查询三个 GET 接口；不创建订单、不修复支付准备、不自动补签凭证。

- `pending`：按原收银台链接付款；如丢失链接，用原 POST 参数和原幂等键重放恢复，GET 不返回链接。
- `paid` 但未 `fulfilled`：查询原单或交由平台排障，不重复支付。
- `expired/failed`：停止等待不代表网关已取消；若发生迟付，仍可用 `resume` 查原单。
- 429：停止本次调用，输出数值形式 `Retry-After` 的秒数；等待后恢复原意图，不自动高频重试。
- 401/403/409/500/503：输出 HTTP 状态、允许的错误码及安全 request ID；不反射任意上游错误文本，不自动换键重试。根据接口文档排障。

## 5. 买家独立查询：无需商户密钥

将实际领到的当前订阅 Key 通过隐藏输入设置为 `SUBSCRIPTION_KEY`：

```bash
# zsh / macOS；Bash 可使用 read -r -s -p '请输入订阅 Key: ' SUBSCRIPTION_KEY
read -r -s 'SUBSCRIPTION_KEY?请输入订阅 Key: '; printf '\n'
export SUBSCRIPTION_KEY

python3 examples/partner-subscription-key-demo-python/demo.py query --live --show-secrets
```

只发送 `Authorization: Bearer sub_...`，不需要 `PARTNER_API_KEY`，也不发送商户 ID、用户 ID、Cookie 或 `X-Subscription-Key`。

额度按原始十进制字符串保留，示例中的 `9007199254740993` 不会丢失精度（Python 原生整数任意精度）。套餐目录里的超安全整数同样精确解析。到期/取消订阅可以查询历史，但响应应省略 `api_key`；`quota_unlimited=true` 时不要把剩余 `"0"` 理解为耗尽。`sub_` 不能用于模型调用，模型 API 使用返回的 `sk-`。

## 6. 真实续费：原 sub_ + 原套餐

同时保留 `PARTNER_API_KEY` 和当前 `SUBSCRIPTION_KEY`，使用本次续费**独立的新意图幂等键**：

```bash
python3 examples/partner-subscription-key-demo-python/demo.py flow --live --allow-write --renew \
  --plan-id 42 \
  --payment-method alipay \
  --idempotency-key demo-renewal-intent-000001 \
  --show-secrets
```

只有这个下单请求额外发送 `X-Subscription-Key`，其他步骤不会携带该头。`plan_id` 必须为原订阅套餐，平台负责校验；失败不会降级为新购。买家在**新续费订单**的收银台付款，可信交付后延长原订阅，保留原用户、订阅行和凭证，除非商户另行轮换订阅 Key。

## 7. 可选：显式轮换订阅 Key

此操作会让旧 `sub_` 的新请求失效，不在主流程中自动执行。先从领钥结果取得实际 `subscription_id` 和 `key_version`，确认后再执行：

```bash
python3 examples/partner-subscription-key-demo-python/demo.py rotate --live --allow-write --confirm-rotate \
  --subscription-id 123 \
  --expected-version 1 \
  --idempotency-key demo-rotation-intent-000001 \
  --show-secrets
```

使用轮换结果重新设置 `SUBSCRIPTION_KEY`。轮换不改变 Coding Key 或权益，也不能撤回买家已经保存的 Coding Key。响应丢失时保留原 `expected_version` 和原轮换幂等键重试；被后续轮换超越的结果不会复活旧 Key。必要时可通过原已交付订单的 `resume` 领取当前版本。

## 8. 验证与文件

```bash
python3 -m py_compile examples/partner-subscription-key-demo-python/demo.py \
  examples/partner-subscription-key-demo-python/mock_api.py
python3 examples/partner-subscription-key-demo-python/demo_test.py
```

- `demo.py`：当前协议客户端、串行轮询、命令行入口、敏感输出开关；真实模式走 `urllib`（单次请求、禁用重定向、15 秒超时）。
- `mock_api.py`：只在内存中的教学 API，完全不访问网络。
- `demo_test.py`：20 个 unittest 用例，验证新购、原键重试、断点恢复、续费、轮换、鉴权用途隔离、额度精度、错误脱敏和响应契约。

测试无真实凭证、网络、付款、数据库或模型请求。不要将其视为平台数据库、部署或真实支付验收。

## 安全边界

- `pt_` 只属于商户服务端，不得交给买家或放进浏览器。真实凭证不接收命令行参数、不自动落盘；输入后可用 `unset PARTNER_API_KEY SUBSCRIPTION_KEY` 清除当前 shell 变量。
- `sub_` 能查询 Coding Key，也是高敏凭证；领钥及 `resume` 只能由核对过订单归属的商户操作，不可改造成任意浏览器传订单号就能取钥的公共代理。
- 默认脱敏；`--show-secrets` 会在终端显示买家凭证和收银台访问权，切勿用于 CI、录屏、共享终端或日志收集。商户 `pt_` 即使在敏感输出模式也不会主动展示。
- 收银台域名可与 API 根地址不同；Demo 校验路径、订单绑定及凭证形态，但不改写、不自动打开 URL。演示代码不涉及模型推理，避免消耗额度。
- 本 Demo 未使用任何真实 Key 调用线上 API。正式交付时建议轮换在对话或工单中暴露过的商户 Key，并通过安全渠道重新配置。
