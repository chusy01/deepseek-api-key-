# DeepSeek Key Guard

一个本地运行的 DeepSeek API 用量网关：**按本地 Key 统计 token / 费用，给每个 Key 设置预算，达到额度后自动拦截请求**。

不依赖任何第三方 Python 库，Python 3.9+ 即可运行；数据全部保存在本机 SQLite。

> **先说明统计口径：**DeepSeek 官方目前没有「按 API Key 查询历史用量」的公开接口。所以本工具采用本地网关方案——只有把客户端 `base_url` 指向本网关、使用本工具生成的本地 Key 发起的请求，才会被统计和拦截。绕过网关直接请求 `api.deepseek.com` 的流量无法被本工具看到。

---

## 1. 快速开始

1. 双击 **`启动.bat`**（或 `start.bat`）。
2. 浏览器会自动打开 `http://127.0.0.1:8787`。
3. 点击「新建 Key」，填入：
   - 名称（例如：客服机器人）
   - DeepSeek 开放平台的 API Key（`sk-...`）
   - 预算金额（元）和周期（总额 / 每日 / 每月）
4. 创建成功后，复制弹窗中的 **本地 API Key**（`sk-dsmon-...`）和 **Base URL**。
5. 把客户端改成：

```text
Base URL: http://127.0.0.1:8787/v1
API Key : sk-dsmon-...（本工具生成的本地 Key，不是 DeepSeek 官方 Key）
模型名  : 保持不变，例如 deepseek-flash / deepseek-v4-pro
```

之后每次调用都会在「请求记录」里留下 token 和费用；超过预算后，网关会直接返回 HTTP 402，不再把请求转发到 DeepSeek。

### 运行环境

- Windows 10 / 11（也支持 macOS、Linux 命令行运行）
- Python **3.9+**，无需 `pip install`
- 默认只监听 `127.0.0.1:8787`，不需要联网开放端口

如果 `启动.bat` 提示找不到 Python，请安装 Python 并勾选 **Add Python to PATH**。也可以手动运行：

```bat
cd /d D:\桌面\1111\deepseek
python app.py --open
```

---

## 2. 客户端接入示例

### Python（OpenAI SDK）

```python
from openai import OpenAI

client = OpenAI(
    api_key="sk-dsmon-你的本地Key",
    base_url="http://127.0.0.1:8787/v1",
)

response = client.chat.completions.create(
    model="deepseek-flash",
    messages=[{"role": "user", "content": "你好"}],
)
print(response.choices[0].message.content)
```

### Node.js（openai 包）

```js
import OpenAI from "openai";

const client = new OpenAI({
  apiKey: "sk-dsmon-你的本地Key",
  baseURL: "http://127.0.0.1:8787/v1",
});

const response = await client.chat.completions.create({
  model: "deepseek-flash",
  messages: [{ role: "user", content: "你好" }],
});
console.log(response.choices[0].message.content);
```

### cURL

```bash
curl "http://127.0.0.1:8787/v1/chat/completions" \
  -H "Authorization: Bearer sk-dsmon-你的本地Key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-flash",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

也支持把本地 Key 放在 `x-api-key` 请求头中。流式请求（`stream: true`）同样支持；网关会自动补上 `stream_options.include_usage`，从最后一个 chunk 读取 usage。

### Anthropic 协议（Claude Code / SGAI / Claude 客户端）

DeepSeek 同时提供 Anthropic 兼容接口。网关也代理 `POST /anthropic/v1/messages`，Base URL 填：

```text
http://127.0.0.1:8787/anthropic
```

本地 Key 可以放在 `x-api-key` 或 `Authorization: Bearer` 中，两种都支持。Anthropic 的 `input_tokens / cache_read_input_tokens / output_tokens` 会换算成同一套计费。

```python
import anthropic

client = anthropic.Anthropic(
    api_key="sk-dsmon-你的本地Key",
    base_url="http://127.0.0.1:8787/anthropic",
)

message = client.messages.create(
    model="deepseek-flash",
    max_tokens=256,
    messages=[{"role": "user", "content": "你好"}],
)
print(message.content)
```

> **SGAI 用户注意：** DeepSeek 供应商使用的是 Anthropic 协议。在「管理供应商 → DeepSeek → API Base URL」里填 `http://127.0.0.1:8787/anthropic`（或 `http://127.0.0.1:8787/v1`），点保存后再点验证。只填 URL 不保存，验证仍会使用旧的 `api.deepseek.com/anthropic`。

---

## 3. 预算规则

| 行为 | 说明 |
| --- | --- |
| 达到预算 | 后续请求返回 **HTTP 402**，错误码 `budget_exceeded`，请求不会发往 DeepSeek |
| 周期 | `总额` 不重置；`每日` / `每月` 按北京时间 00:00 重置 |
| 停用 Key | 返回 **HTTP 403**，错误码 `key_disabled` |
| 重置用量 | 在 Key 菜单中选择「重置本期用量」；历史记录保留，只重置当前周期已用金额 |
| 失败请求 | 上游 4xx / 5xx 记为 0 元；网络失败也不计费 |
| 并发 | 请求前会预留估算的输入费用，避免并发请求同时穿过预算；**正在生成中的最后一个请求仍可能让实际金额略超预算** |
| 不限额 | 预算填 `0` 或留空表示只统计、不拦截 |

预算金额以人民币（元）为单位。费用在请求完成后按实际 usage 入账；流式请求以最后一个 SSE chunk 的 usage 为准。

### 为什么最后一个请求可能略超？

请求开始前无法知道最终会生成多少 token，也无法预知上游实际输入 token 数。网关会在请求前预扣一笔保守的输入费用，并在并发时占用额度；但一次已经放行的长输出仍可能越过预算线。下一笔请求会立即被拒绝。需要严格控制上限时，建议给客户端设置合理的 `max_tokens`，并预留少量缓冲。

---

## 4. 计费说明

默认价格来自 DeepSeek 官方中文价格页（快照：2026-12-03），单位：**元 / 百万 tokens**，表中为**空闲时段**价格：

| 模型 | 缓存命中 | 缓存未命中 | 输出 |
| --- | ---: | ---: | ---: |
| `deepseek-flash` | 0.02 | 1.00 | 4.00 |
| `deepseek-v4-pro` | 0.15 | 4.50 | 13.50 |

高峰时段默认 ×2：

- 北京时间周一至周五 `09:00–12:00`、`14:00–18:00`
- 周末全天、其余时段为空闲
- 中国法定节假日**没有**内置识别，会按高峰计价（偏保守，确保预算不被低估）
- 可在「设置 → 计费设置」中修改为「始终按高峰价」或「始终按空闲价」

费用计算：

```text
费用(微元) = 缓存命中 tokens × 命中单价
           + 缓存未命中 tokens × 未命中单价
           + 输出 tokens × 输出单价
```

金额以「微元」整数入账（1 元 = 1,000,000 微元），避免浮点累计误差。上游未返回 usage 时，会按字符数估算并标记「估算计费」；未配置的模型会按已配置模型中的最高单价估算，避免漏计。

> 官方价格可能调整。请以 [DeepSeek 官方价格页](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) 为准，并在设置中同步。本工具不承诺与官方账单完全一致。

---

## 5. 界面
<img width="1915" height="990" alt="image" src="https://github.com/user-attachments/assets/96e14def-ee37-40d7-b36a-9cbffb3b0bdf" />
<img width="1860" height="910" alt="image" src="https://github.com/user-attachments/assets/533cb9b8-980e-44b3-a8d6-7511f4f2eb1c" />

- **总览**：今日 / 本月消费、受管 Key、拦截次数、消费趋势、上游账户余额、Key 预算进度、最近请求
- **API 密钥**：新建、编辑、测试上游连通性、启用 / 停用、重置用量、删除、复制本地 Key
- **请求记录**：按 Key / 状态 / 时间筛选，查看 token、缓存命中、费用、耗时，导出 CSV
- **设置**：网关地址、计费表、峰谷模式、数据文件位置、预算规则说明

「上游账户余额」来自 DeepSeek 的 `/user/balance`，使用**第一个启用中的 Key** 查询。同一个上游账号下的多个 Key 余额相同；如果不同 Key 属于不同账号，这里只显示第一个账号的余额。

---

## 6. 文件与数据

```text
deepseek/
├─ app.py                 # HTTP 服务、网关、管理 API、静态页面
├─ billing.py             # 计费、峰谷价格、预算周期
├─ db.py                  # SQLite 持久化
├─ config.json            # 监听地址、端口、上游地址
├─ data.db                # 运行后生成：Key、用量、设置（含上游 Key 明文）
├─ server.log             # 运行后生成：滚动日志
├─ start.bat              # 启动脚本
├─ 启动.bat               # 中文启动入口
├─ static/
│  ├─ index.html
│  ├─ styles.css
│  ├─ app.js
│  └─ favicon.svg
├─ tests/
│  └─ test_gateway.py     # 模拟上游的端到端测试
└─ README.md
```

### 备份 / 迁移

停止程序后，复制 `data.db` 即可保留全部 Key 和记录。迁移到另一台电脑时一起复制 `data.db` 和 `config.json`。

### 清空数据

停止程序，删除 `data.db`（以及同目录的 `data.db-wal`、`data.db-shm`），重新启动即可。

### 安全提醒

- 默认绑定 `127.0.0.1`，**不要随意改成 `0.0.0.0`**；管理后台没有登录密码，暴露到局域网/公网等于交出全部上游 Key。
- 不要同时运行多个实例共用同一个 `data.db`。预算的并发预留保存在进程内存中，多实例会破坏并发保护，可能导致超额。
- 上游 DeepSeek Key 以明文保存在 `data.db`。请妥善保管，不要上传、不要发给他人。
- 本地 Key 也会在页面中显示，用于复制；不要把管理后台截图发给不可信的人。
- 如果本地 Key 泄漏，删除对应 Key 或整个 `data.db` 即可止损；建议同时到 DeepSeek 平台轮换上游 Key。
- 端口只对本机开放，不依赖防火墙；如修改 `host`，请自行加防火墙或反向代理认证。

---

## 7. 配置

`config.json`：

```json
{
  "host": "127.0.0.1",
  "port": 8787,
  "upstream_base": "https://api.deepseek.com",
  "upstream_timeout": 300,
  "max_body_bytes": 67108864,
  "open_browser": false
}
```

| 字段 | 说明 |
| --- | --- |
| `host` | 监听地址，默认仅本机；改成 `0.0.0.0` 会暴露到局域网 |
| `port` | 管理后台和网关端口，默认 8787 |
| `upstream_base` | DeepSeek API 根地址，默认 `https://api.deepseek.com`；也可指向兼容上游 |
| `upstream_timeout` | 上游连接 / 读取超时（秒），流式长输出可适当加大 |
| `max_body_bytes` | 请求体上限，默认 64 MB |
| `open_browser` | 保留字段；`start.bat` 通过 `--open` 参数打开浏览器 |

命令行参数：

```bat
python app.py --port 8788 --open
python app.py --config D:\path\config.json --db D:\path\data.db
```

修改端口后，管理后台和客户端 Base URL 都要改成新端口。

---

## 8. 管理 API

这些接口供本地面板使用，默认无登录、仅监听本机：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/overview?days=14` | 总览、趋势、预算状态、最近请求 |
| GET | `/api/keys` | Key 列表（不会返回上游 Key） |
| POST | `/api/keys` | 新建 Key |
| PUT | `/api/keys/{id}` | 修改 Key |
| POST | `/api/keys/{id}/toggle` | 启用 / 停用 |
| POST | `/api/keys/{id}/reset` | 重置本期用量 |
| POST | `/api/keys/{id}/test` | 测试上游 Key 连通性 |
| DELETE | `/api/keys/{id}` | 删除 Key |
| GET | `/api/usage` | 请求记录（支持 key_id/status/days/limit/offset） |
| GET | `/api/export.csv` | 导出 CSV（UTF-8 BOM，Excel 可直接打开） |
| GET | `/api/settings` | 计费设置 |
| PUT | `/api/settings` | 保存计费设置 |
| GET | `/api/balance` | 查询首个启用 Key 的上游余额 |
| GET | `/api/health` | 健康检查 |

代理接口：

- `POST /v1/chat/completions`（含流式）
- `POST /v1/completions`（FIM）
- `POST /v1/responses`
- `POST /v1/messages` / `POST /anthropic/v1/messages`（Anthropic 协议，含流式）
- `GET /v1/models`、`GET /anthropic/v1/models`
- 兼容不带 `/v1` 的路径；SGAI 常见的 `/v1` 和根路径 Base URL 也可用

---

## 9. 常见问题

**Q：401 `invalid_api_key`？**  
客户端填的必须是本工具生成的 `sk-dsmon-...` 本地 Key，不是 DeepSeek 官方 Key。官方 Key 只填在「新建 / 编辑 Key」表单里。

**Q：402 `budget_exceeded`？**  
该本地 Key 当前周期预算已用完。可以调高预算、重置本期用量，或等待每日 / 每月重置。总额预算不会自动重置。

**Q：403 `key_disabled`？**  
Key 在后台被停用了，编辑并打开「启用这个 Key」。

**Q：上游错误 401 / 余额读不到？**  
在 Key 的菜单里点「测试」检查上游 Key；或检查 `config.json` 的 `upstream_base` 与网络。代理本身不保存请求体，不会因为上游 Key 错误而泄露本地 Key。

**Q：为什么用了网关，DeepSeek 账单还是比面板高？**  
可能仍有程序直连 DeepSeek；同一个上游 Key 的直连流量无法被本工具统计。请确认所有调用都走本网关。

**Q：能监控多个 DeepSeek 账号吗？**  
可以。每个本地 Key 绑定自己的上游 Key，预算独立计算；总览会把它们汇总。余额卡片只显示第一个启用 Key 所属账号。

**Q：端口 8787 被占用？**  
修改 `config.json` 的 `port`，重新启动；同时修改客户端 Base URL。

**Q：支持 Claude Code / Anthropic 格式吗？**  
支持。OpenAI 兼容客户端用 `http://127.0.0.1:8787/v1`，Anthropic 协议客户端用 `http://127.0.0.1:8787/anthropic`（SGAI 的 DeepSeek 供应商就是 Anthropic 协议）。两种 Base URL 都使用同一个本地 Key；`/v1` 和根路径也会自动兼容 SGAI 的路径拼接方式。

**Q：数据会发到外部吗？**  
不会。面板和统计都在本机；只有代理请求会发往你配置的 `upstream_base`（默认 DeepSeek）。余额查询也只请求 DeepSeek。

---

## 10. 开发与测试

运行全部测试（不需要真实 DeepSeek Key，测试会启动假上游）：

```bat
cd /d D:\桌面\1111\deepseek
python -m unittest discover -s tests -v
```

测试覆盖：

- 非流式 / 流式 usage 解析与计费
- OpenAI 与 Anthropic Messages 协议的流式 / 非流式代理
- 缓存命中 / 未命中 / 峰谷价格 / 未知模型回退 / Claude 模型映射
- 预算拦截、停用、本地 Key 校验
- 上游错误不计费
- 管理 API、设置校验、CSV 导出
- 流式响应缺少 usage 时的估算

---

## 11. 设计取舍

- **零依赖**：只用 Python 标准库，避免 `pip`、Node、数据库服务，双击即可用。
- **本地 SQLite**：单文件、易备份；WAL 模式允许并发读写。
- **本地 Key 与上游 Key 分离**：客户端只拿到 `sk-dsmon-...`，上游 Key 不进入客户端配置，也永远不会通过管理 API 返回。
- **按请求计费**：只有拿到响应 usage 才精确入账；拿不到时宁可按字符偏高估算，也不漏计。
- **保守峰谷**：法定节假日按高峰计价，预算是「不会低估」而不是「精确等于官方账单」。
- **网关而非控制台爬虫**：官方没有按 Key 的用量 API，网关是唯一能同时做到实时拦截和明细统计的方式。

---

如果这个工具帮你守住了预算，记得定期查看 DeepSeek 官方账单做交叉核对；价格或接口变更时，在「设置 → 计费设置」中同步即可。
