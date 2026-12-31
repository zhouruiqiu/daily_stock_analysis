# 通知能力基线

本文档记录通知能力 P0-P7 终态：渠道、配置 key、GitHub Actions 映射、Web 设置元数据、CLI 诊断口径、Web 一键测试、自定义 Webhook Body 模板语义、通知路由策略、降噪机制、聚合报告失败隔离、ntfy / Gotify 一等渠道、WebPush / Apprise 评估，以及本地 / Docker / GitHub Actions / Desktop 场景化配置说明。P0 只做基线与只读诊断；P1 增加 Web 单渠道真实测试；P2 产品化现有 Body 模板；P3 增加 report / alert / system_error 路由；P4 增加进程内降噪；P5 强化测试诊断和聚合报告逐渠道失败隔离；P6-A 新增 ntfy；P6-C 新增 Gotify；P6-D 只评估 WebPush / Apprise；P7 收口文档与 Actions env 对照表自动化，不新增运行时依赖、配置入口、per-URL 模板、跨进程持久化、真实每日摘要或重试循环。

## 渠道基线

| 渠道 | 类型 | Minimal key | Advanced key | 说明 |
| --- | --- | --- | --- | --- |
| 钉钉 Webhook | 静态配置 | `DINGTALK_WEBHOOK_URL` | `DINGTALK_SECRET` | 支持加签安全方式，已接入 Web UI 设置页与单渠道测试。 |
| 企业微信 | 静态配置 | `WECHAT_WEBHOOK_URL` | `WECHAT_MSG_TYPE` | 配置后参与批量通知发送 |
| 企业微信应用消息 | 静态配置 | `WECHAT_WORK_CORPID`, `WECHAT_WORK_AGENTID`, `WECHAT_WORK_SECRET` | `WECHAT_WORK_TOUSER`, `WECHAT_WORK_MSG_TYPE`, `WECHAT_WORK_MAX_BYTES` | 走「微信插件」可同步至个人微信；发送方 IP 须在应用「企业可信 IP」白名单（否则 errcode 60020） |
| 飞书 Webhook / App Bot | 静态配置 | `FEISHU_WEBHOOK_URL` 或 `FEISHU_APP_ID` + `FEISHU_APP_SECRET` + `FEISHU_CHAT_ID` | `FEISHU_WEBHOOK_SECRET`, `FEISHU_WEBHOOK_KEYWORD`, `FEISHU_RECEIVE_ID_TYPE`, `FEISHU_DOMAIN` | Webhook URL 优先；未配置 Webhook 时，App Bot 三元组可主动向指定群/用户推送。`FEISHU_STREAM_ENABLED` 仅代表事件订阅 / Stream Bot，不参与主动通知配置完成判断 |
| Telegram | 静态配置 | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | `TELEGRAM_MESSAGE_THREAD_ID` | token 与 chat id 必须同时存在 |
| 邮件 | 静态配置 | `EMAIL_SENDER`, `EMAIL_PASSWORD` | `EMAIL_RECEIVERS`, `EMAIL_SENDER_NAME` | `EMAIL_RECEIVERS` 留空时发给自己 |
| Pushover | 静态配置 | `PUSHOVER_USER_KEY`, `PUSHOVER_API_TOKEN` | - | 两个 key 必须同时存在 |
| ntfy | 静态配置 | `NTFY_URL` | `NTFY_TOKEN`, `WEBHOOK_VERIFY_SSL` | `NTFY_URL` 必须包含 topic path，例如 `https://ntfy.sh/my-topic` |
| Gotify | 静态配置 | `GOTIFY_URL`, `GOTIFY_TOKEN` | `WEBHOOK_VERIFY_SSL` | `GOTIFY_URL` 是 server base URL，不包含 `/message`；token 通过 `X-Gotify-Key` Header 发送 |
| PushPlus | 静态配置 | `PUSHPLUS_TOKEN` | `PUSHPLUS_TOPIC` | `PUSHPLUS_TOPIC` 仅在 token 存在时生效 |
| Server酱3 | 静态配置 | `SERVERCHAN3_SENDKEY` | - | 手机 App 推送，支持 Server酱 Max（`scx-`）/ Server酱³（`sctp`）/ Turbo（`SCT`）SendKey 自动路由 |
| 自定义 Webhook | 静态配置 | `CUSTOM_WEBHOOK_URLS` | `CUSTOM_WEBHOOK_BEARER_TOKEN`, `CUSTOM_WEBHOOK_BODY_TEMPLATE`, `WEBHOOK_VERIFY_SSL` | 支持多个 URL，逗号分隔 |
| Discord | 静态配置 | `DISCORD_WEBHOOK_URL` 或 `DISCORD_BOT_TOKEN` + `DISCORD_MAIN_CHANNEL_ID` | `DISCORD_INTERACTIONS_PUBLIC_KEY` | Webhook 与 Bot 均可启用发送 |
| Slack | 静态配置 | `SLACK_WEBHOOK_URL` 或 `SLACK_BOT_TOKEN` + `SLACK_CHANNEL_ID` | - | Bot 优先用于文本与图片同频道发送 |
| AstrBot | 静态配置 | `ASTRBOT_URL` | `ASTRBOT_TOKEN`, `WEBHOOK_VERIFY_SSL` | `ASTRBOT_TOKEN` 可选 |
| `UNKNOWN` | 兜底枚举 | - | - | 仅为未知渠道兜底，不由静态环境变量启用 |
| 钉钉会话 | 运行时上下文 | - | - | 从来源消息上下文提取，无法仅由 `.env` 静态判断 |
| 飞书会话 | 运行时上下文 | - | - | 从来源消息上下文提取，交互式命令结果仅回到来源会话 |
| Telegram 会话 | 运行时上下文 | - | - | 从来源消息上下文提取，交互式命令结果仅回到来源会话 |

Discord 长报告发送复用现有分片链路：单条 `content` 运行时不会超过 Discord 2000 字符限制，Webhook 与 Bot API 都会逐片发送并在片与片之间短暂等待；遇到 429 时按 Discord 返回的 `retry_after` 或 `Retry-After` 做有限重试，避免中途限流后只收到前半段报告。

Telegram 文本消息遇到 HTTP 429 时，优先按 [Bot API 的 `parameters.retry_after`](https://core.telegram.org/bots/api#responseparameters) 等待；该字段不可用时使用 `Retry-After` 响应头，再回退到指数退避。每条消息仍最多尝试 3 次，最后一次失败后不再等待或重试。

## Minimal / Advanced 分层

- Minimal key：足以启用一个通知渠道的最小配置。
- Advanced key：只影响认证、安全、格式、线程、群组、证书校验或展示行为，不能单独启用渠道。
- P3 的 `NOTIFICATION_*_CHANNELS` 属于 Advanced key：只收窄已启用渠道，不会单独启用渠道。
- P4 的 `NOTIFICATION_DEDUP_TTL_SECONDS`、`NOTIFICATION_COOLDOWN_SECONDS`、`NOTIFICATION_QUIET_HOURS`、`NOTIFICATION_TIMEZONE`、`NOTIFICATION_MIN_SEVERITY`、`NOTIFICATION_DAILY_DIGEST_ENABLED` 属于 Advanced key：只影响已启用静态渠道的发送策略，不会单独启用渠道。
- `REPORT_SHOW_LLM_MODEL` 是报告展示开关：默认 `true` 时在通知报告底部显示本次分析使用的 LLM 模型，设为 `false` 时隐藏。该参数仅影响报告渲染，不会更改运行时的 provider/model/Base URL、LiteLLM 路由、模型保存、迁移或清理逻辑；回退方式为改回 `true` 或删除该变量。
- `WEBHOOK_VERIFY_SSL` 是读取该配置的 webhook-style HTTPS 通知请求共用的证书校验开关。
- WebPush、Apprise、更细粒度路由、跨进程降噪和真实每日摘要暂不进入运行时实现；相关配置如未来引入，应先更新本文档、`.env.example`、Web 元数据与回归测试。
- Bark 保持 custom webhook 基线，不新增 `BARK_*` 一等配置。
- 飞书 App Bot 发送路径复用 `requirements.txt` 中已有的 `lark-oapi>=1.0.0`，不是新增依赖；标准源码安装、Docker、GitHub Actions daily workflow 和桌面构建链路均通过 `pip install -r requirements.txt` 安装。官方依据：[Feishu message create OpenAPI](https://open.feishu.cn/document/server-docs/im-v1/message/create)、[lark-oapi PyPI](https://pypi.org/project/lark-oapi/)、[SDK repo](https://github.com/larksuite/oapi-sdk-python)。App Bot 文件上传依赖同一 SDK 的 `im.v1.file.create` API，官方文档：[Feishu file create OpenAPI](https://open.feishu.cn/document/server-docs/im-v1/file/create)。

## 报告渲染与分片

分析主流程（单股推送、批量日报、大盘复盘与合并推送）在发送时从内存结果实时派生只读 `DashboardReportViewModel` / `MarketReviewViewModel`（`src/services/report_viewmodel.py`，零数据库迁移、不新增环境变量），在保留全量内容的前提下按渠道原生能力渲染；直接调用 `send(markdown)` 或未提供 ViewModel 时继续沿用兼容 Markdown 渲染与分片路径：

- **Email**：使用响应式金融研报卡片 HTML（`templates/email_report.html.j2` + `src/services/email_card_renderer.py`），在手机 375px 与桌面 900px 均以卡片与 2×2 网格呈现全部信息（点位、风险、归因进度条、分组清单、行情/均线、财务/板块、指数与题材），零横向裁切且远低于 Gmail ~102KB 上限；无 ViewModel 时仍走 `markdown_to_html_document`（已补 viewport 与防数字竖排）。
- **飞书（Webhook / App Bot）**：升级为 Card JSON 2.0（`schema: "2.0"`，需飞书客户端 **≥7.20**），使用语义配色 Header、`text_tag_list` 状态胶囊、中性浅灰 `column_set` 2×2 点位网格（搭配语义 `<text_tag>` 与字体色）及原生 `collapsible_panel` 分层折叠（主屏 3 秒扫读核心决策与止损，详情折叠保留全量，无需公网 Web URL）；若接口明确拒收 2.0 卡片则自动降级回 Card 1.0 发送。工作台按钮的配置见[飞书完整指南](full-guide.md#飞书)。
- **Telegram**：升级为 `parse_mode="HTML"`，大盘指数使用对齐 `<pre>` 紧凑表，个股采用粗体价格/止损层级与 `<blockquote expandable>` 折叠次要详情，严守 UTF-16 4096 上限并在解析失败时自动降级纯文本。
- **企业微信（Webhook / AI Bot）**：`WECHAT_MSG_TYPE=markdown` 与 `wecom_aibot` 均接入 ViewModel 语义配色版式（`src/services/wecom_markdown_renderer.py`），原生使用 `<font color="info|warning|comment">` 区分涨跌/警示/次要信息、以 `>` 引用块呈现核心结论与风险警报，并按大盘/个股模块语义分片（严控 4096 UTF-8 字节）；纯 Markdown 经 `format_wechat_markdown()` 消除管道表格裸露，`text` 模式保持既有兼容路径。
- **PushPlus**：提供 ViewModel 且单封机构研报卡片 HTML `<= 19.5KB` 时直接复用 `render_email_card_html()` 以 `template="html"` 发送，超限或无 ViewModel 自动无缝回退原有 `template="markdown"` 分片路径。
- **钉钉 / Discord / Slack / Gotify / Pushover / Bark / Server酱³**：钉钉（含自定义 Webhook 钉钉分支）先压平管道表格并按 `json.dumps(..., ensure_ascii=True)` 线缆字节严控 `<= 20,000B` 分片；Discord（含自定义 Webhook Discord 分支）先压平管道表格并按 2000 字符完整分片（不再硬截断 1900 字丢尾）；Slack（含自定义 Webhook Slack 分支）经 `format_slack_mrkdwn()` 转义控制字符并输出清洁 Block Kit；Gotify 压平管道表格避免 Android 端裸露竖线；Pushover 与 Bark 先压平表格再转清爽纯文本；Server酱³ 校验响应 `code`/`errno` 业务错误码并提取紧凑 `short` 摘要。

兼容性排除说明：
- `send_feishu_file()` 通过 App Bot 上传文件，Webhook 模式回退为发送文件内容文本。
- `model_used` 只在报告渲染末尾展示，不参与 provider/model/base_url 的 runtime 选择、保存、清理或迁移。若某次 CI 扫描到“provider/API 兼容迁移”类关键词，命中范围应优先回归到测试夹具中的 `model_used` 示例与报告快照 fixture（`tests/fixtures/notification_reports/*.md`），以及 `src/notification.py` 对 `report_show_llm_model` 的仅展示开关逻辑。
- `REPORT_SHOW_LLM_MODEL` 与 `report_renderer_enabled` 均为展示/降级策略开关：关闭仅影响报告可见结构，不会触发配置迁移或运行时参数回退；回退方式为恢复 `true`（或移除该项）或恢复默认配置。

关联板块渲染保持报告正文生成阶段处理：没有行业/概念涨跌榜信号时，推送报告沿用原有单行样式，例如 `通信线缆及配套 / 通信设备 / 通信 / 江苏板块 / 科技风格`，不额外展示“类型”列。只有命中 `fundamental_context.boards.data` / `sector_rankings` 或 `fundamental_context.concept_boards.data` / `concept_rankings` 的领涨/领跌信号时，才使用表格展示“板块 / 类型 / 板块表现 / 板块涨跌幅”，其中“类型”列用于标明“行业板块”或“概念板块”。该逻辑仅影响报告展示，不改变 provider/model/Base URL、LiteLLM 路由、模型保存、迁移或清理逻辑。

## GitHub Actions 映射

仓库自带 `.github/workflows/00-daily-analysis.yml` 只显式导入固定变量名。P0/P3/P4/P6 已把 Body 模板、安全项、PushPlus topic、路由、降噪、ntfy 和 Gotify 等通知 key 纳入默认 workflow。下面的表格由 `scripts/generate_notification_actions_env_table.py` 从 workflow `env:` 和通知诊断元数据生成，避免手写对照表和真实 Actions 映射继续漂移。

<!-- notification-actions-env-table:start -->

| Key | Tier | Channel / feature | Actions source | Default |
| --- | --- | --- | --- | --- |
| `WECHAT_WEBHOOK_URL` | minimal | wechat | Secret | - |
| `WECHAT_MSG_TYPE` | advanced | wechat | Variable or Secret | `markdown` |
| `FEISHU_WEBHOOK_URL` | minimal | feishu | Secret | - |
| `FEISHU_WEBHOOK_SECRET` | advanced | feishu | Secret | - |
| `FEISHU_WEBHOOK_KEYWORD` | advanced | feishu | Variable or Secret | - |
| `DINGTALK_WEBHOOK_URL` | minimal | dingtalk | Secret | - |
| `DINGTALK_SECRET` | advanced | dingtalk | Secret | - |
| `TELEGRAM_BOT_TOKEN` | minimal | telegram | Secret | - |
| `TELEGRAM_CHAT_ID` | minimal | telegram | Secret | - |
| `TELEGRAM_MESSAGE_THREAD_ID` | advanced | telegram | Secret | - |
| `EMAIL_SENDER` | minimal | email | Variable or Secret | - |
| `EMAIL_PASSWORD` | minimal | email | Secret | - |
| `EMAIL_RECEIVERS` | advanced | email | Variable or Secret | - |
| `EMAIL_SENDER_NAME` | advanced | email | Variable or Secret | `daily_stock_analysis股票分析助手` |
| `PUSHOVER_USER_KEY` | minimal | pushover | Secret | - |
| `PUSHOVER_API_TOKEN` | minimal | pushover | Secret | - |
| `NTFY_URL` | minimal | ntfy | Secret | - |
| `NTFY_TOKEN` | advanced | ntfy | Secret | - |
| `GOTIFY_URL` | minimal | gotify | Secret | - |
| `GOTIFY_TOKEN` | minimal | gotify | Secret | - |
| `PUSHPLUS_TOKEN` | minimal | pushplus | Secret | - |
| `PUSHPLUS_TOPIC` | advanced | pushplus | Variable or Secret | - |
| `CUSTOM_WEBHOOK_URLS` | minimal | custom | Secret | - |
| `CUSTOM_WEBHOOK_BEARER_TOKEN` | advanced | custom | Secret | - |
| `CUSTOM_WEBHOOK_BODY_TEMPLATE` | advanced | custom | Variable or Secret | - |
| `WEBHOOK_VERIFY_SSL` | advanced | ntfy, gotify, custom, astrbot | Variable or Secret | `true` |
| `DISCORD_WEBHOOK_URL` | minimal | discord | Secret | - |
| `DISCORD_BOT_TOKEN` | minimal | discord | Secret | - |
| `DISCORD_MAIN_CHANNEL_ID` | minimal | discord | Secret | - |
| `FEISHU_APP_ID` | minimal | feishu | Secret | - |
| `FEISHU_APP_SECRET` | minimal | feishu | Secret | - |
| `FEISHU_CHAT_ID` | minimal | feishu | Variable or Secret | - |
| `FEISHU_RECEIVE_ID_TYPE` | advanced | feishu | Variable or Secret | - |
| `FEISHU_DOMAIN` | advanced | feishu | Variable or Secret | - |
| `FEISHU_SEND_AS_FILE` | advanced | feishu | Variable or Secret | - |
| `ASTRBOT_URL` | minimal | astrbot | Secret | - |
| `ASTRBOT_TOKEN` | advanced | astrbot | Secret | - |
| `SERVERCHAN3_SENDKEY` | minimal | serverchan3 | Secret | - |
| `SLACK_WEBHOOK_URL` | minimal | slack | Secret | - |
| `SLACK_BOT_TOKEN` | minimal | slack | Secret | - |
| `SLACK_CHANNEL_ID` | minimal | slack | Secret | - |
| `NOTIFICATION_REPORT_CHANNELS` | advanced | routing | Variable or Secret | - |
| `NOTIFICATION_ALERT_CHANNELS` | advanced | routing | Variable or Secret | - |
| `NOTIFICATION_SYSTEM_ERROR_CHANNELS` | advanced | routing | Variable or Secret | - |
| `NOTIFICATION_DEDUP_TTL_SECONDS` | advanced | noise | Variable or Secret | `0` |
| `NOTIFICATION_COOLDOWN_SECONDS` | advanced | noise | Variable or Secret | `0` |
| `NOTIFICATION_QUIET_HOURS` | advanced | noise | Variable or Secret | - |
| `NOTIFICATION_TIMEZONE` | advanced | noise | Variable or Secret | - |
| `NOTIFICATION_MIN_SEVERITY` | advanced | noise | Variable or Secret | - |
| `NOTIFICATION_DAILY_DIGEST_ENABLED` | advanced | noise | Variable or Secret | `false` |

<!-- notification-actions-env-table:end -->

默认 workflow 仍不映射 `MARKDOWN_TO_IMAGE_CHANNELS` 与 `MERGE_EMAIL_NOTIFICATION`。它们是发送形态或聚合行为开关，不是渠道凭证；在 Actions 中自动开始读取同名 Secret/Variable 会引入额外行为变化。

## 图片报告分享模板

配置 `MARKDOWN_TO_IMAGE_CHANNELS` 后，个股分析、聚合报告与大盘复盘会沿用现有通知路由，在转图阶段套用 1080px 宽的品牌分享模板。单只个股按“结论—点位—技术—风险—持仓”生成决策卡，大盘按“信号—指数—宽度—强弱板块—资金观察—重点跟踪—策略—风险”生成复盘卡；多股报告保留聚合布局。底部展示 GitHub 仓库地址、可选的小红书账号区域，以及“仅供研究交流，不构成投资建议”的风险提示。

- 小红书 URL、昵称与二维码路径可由 `SHARE_IMAGE_XIAOHONGSHU_*` 配置覆盖；二维码下方只显示昵称，不显示数字 ID。全部留空时显示内置二维码和昵称 `@霸天土小豆`。二维码转图时嵌入 HTML，不依赖外部图片服务或运行时网络。
- 模板只展示报告已有的 0–100 评分、八态动作和 `battle_plan.sniper_points` 点位；理想/次优买入点、止损位和目标位会使用专门的高对比交易卡片，不生成额外评分或多空占比。
- 结构化字段、缺失值行为、个股/大盘映射和本地预览示例见 [分享图片模板与数据填充](share-images.md)。
- `wkhtmltoimage`、`markdown-to-file` 与 `playwright` 使用同一份海报 HTML；现有 `MD2IMG_ENGINE`、`MARKDOWN_TO_IMAGE_MAX_CHARS` 和转换失败后回退文本的行为不变。Playwright 模式需先安装 Web 依赖并执行 `npx playwright install chromium`。
- 模板按正文长度生成长图，不会为适配固定画幅而截断报告。内容超过 `MARKDOWN_TO_IMAGE_MAX_CHARS` 时仍跳过转图。
- GitHub Actions 默认仍不映射 `MARKDOWN_TO_IMAGE_CHANNELS`；如需在 fork 的工作流中启用，应显式补充环境变量映射并安装所选转图工具。

## CLI 诊断

```bash
python main.py --check-notify
```

该命令只读配置，不发送通知，不写入 `.env`。它会在配置加载和日志初始化后立即执行，完成后直接退出，不再进入 Web、调度、大盘复盘或默认分析流程。

- 返回码 `0`：没有 error 级诊断。
- 返回码 `1`：存在 error，例如 0 个静态通知渠道已配置，或成对 key 只配置了一半。

## Web 一键测试

Web 设置页的“通知渠道”分类提供单渠道测试入口。测试会使用当前页面草稿值合成临时配置，发送一条真实测试通知，但不会保存 `.env`，也不会修改运行时全局配置。

- 测试范围：15 个静态通知渠道，不包含 `UNKNOWN` 和运行时上下文渠道。
- 普通渠道：返回单次发送结果、耗时和通用错误码。
- 自定义 Webhook：按 URL 顺序返回 attempts，展示每个 URL 的成功/失败、HTTP 状态、耗时和错误码；多个 URL 部分成功时，顶层 message 会标出成功数 / 总数。
- 返回结果会脱敏 token、secret、password、Bearer、完整 webhook query 和疑似 path token。
- 配置缺失或发送失败返回 `success=false`，不会影响已保存配置和默认分析流程。

## 自定义 Webhook Body 模板

`CUSTOM_WEBHOOK_BODY_TEMPLATE` 是自定义 Webhook 的全局 JSON body 模板。配置后，它会先于 URL 自动识别生效，因此会覆盖 Bark、Slack、Discord、钉钉等自动 payload。未配置时仍使用原有 URL 自动识别；渲染后不是合法 JSON object 时会记录错误并回退默认 payload，不中断主通知流程。

可用占位符：

- `$content_json`：JSON 转义后的通知正文，推荐默认使用。
- `$title_json`：JSON 转义后的通知标题，推荐默认使用。
- `$content` / `$title`：原始字符串，不做 JSON 转义。正文含双引号、反斜杠或换行时可能导致 JSON 无效并触发 fallback。

Docker Compose 部署中，Web 设置页保存该模板到 `.env` 时会自动把应用占位符写成 `$$content_json`、`$$title_json`、`$$content`、`$$title`，避免 Compose 将其当作宿主环境变量展开为空；应用运行时会还原为单个 `$` 占位符。若手工编辑 Docker 使用的 `.env`，也请按 `$$content_json` 形式保存。

该特性仅影响通知体渲染，不涉及 LLM `provider` / `model` / `base URL` / LiteLLM 路由的保存、迁移或清理语义；若某次结构化扫描出现 provider/API 兼容语义命中，命中范围应退回到本文件的报告模型展示与通知配置分离说明，而不是本次 webhook 修复链路本身。

通用 webhook 示例：

```env
CUSTOM_WEBHOOK_BODY_TEMPLATE={"title":$title_json,"content":$content_json}
```

Bark 通过 custom webhook 使用时，直接把 Bark endpoint 放入 `CUSTOM_WEBHOOK_URLS`，不需要额外 `BARK_*` 配置。未配置全局模板时，系统会按 `api.day.app` 自动生成 `title` / `body` / `group`；如果配置全局模板，需要自己写出 Bark body：

```env
CUSTOM_WEBHOOK_URLS=https://api.day.app/YOUR_BARK_KEY
```

```env
CUSTOM_WEBHOOK_BODY_TEMPLATE={"title":$title_json,"body":$content_json,"group":"stock"}
```

Bark 经 APNs 下发，单条通知的完整 payload 上限为 4096 字节，超限时 Bark 服务端返回 HTTP 500，手机收不到消息。因此主机名为 `api.day.app` 的 Webhook，其最终 payload（含全局模板渲染结果）中的 `body` 字段会按 JSON 编码后约 3000 字节截断并以 `...` 结尾，中文报告约保留 1000 字；完整报告请在 Web 页面或其他渠道查看。自建 Bark 服务 URL 不会被自动识别，需自行控制正文长度。

AstrBot 已是一等通知渠道，优先使用 `ASTRBOT_URL` 和可选的 `ASTRBOT_TOKEN`。只有需要把 AstrBot 兼容端点放入 `CUSTOM_WEBHOOK_URLS` 时，才使用 custom webhook 模板，例如：

```env
CUSTOM_WEBHOOK_BODY_TEMPLATE={"content":$content_json}
```

ntfy 已是一等通知渠道，优先使用 `NTFY_URL` 和可选的 `NTFY_TOKEN`。`NTFY_URL` 表示完整 topic endpoint，例如 `https://ntfy.sh/my-topic` 或 `https://self-hosted:port/my-topic`；系统会解析最后一个 path segment 作为 topic，并向 server root 发送 JSON publish：

```env
NTFY_URL=https://ntfy.sh/my-topic
NTFY_TOKEN=
```

ntfy 服务端默认 `message-size-limit` 为 4096 字节：超过上限的消息不再作为正文展示，JSON 请求体超过上限 2 倍（8192 字节）会被直接以 HTTP 413 拒收。因此超长报告会按章节边界拆成多条消息依次发送，每条正文不超过 3900 字节，标题追加 `(1/N)` 分页，请求体使用 UTF-8 JSON；任意一条发送失败时该渠道整体记为失败，其余分页仍会继续发送。短消息仍只发送一条，标题不变。

Gotify 已是一等通知渠道，优先使用 `GOTIFY_URL` 和 `GOTIFY_TOKEN`。`GOTIFY_URL` 表示 Gotify server base URL，可包含反向代理 path prefix，但不包含 `/message`；系统发送时会拼接固定 `/message` API，并通过 `X-Gotify-Key` Header 发送 application token。`NTFY_URL` 是完整 topic endpoint，而 `GOTIFY_URL` 是 server base URL，这是两个服务 API 设计差异导致的刻意选择：

```env
GOTIFY_URL=https://gotify.example
GOTIFY_TOKEN=app-token
```

```env
# 反向代理 path prefix 示例；实际请求会发送到 https://example.com/gotify/message
GOTIFY_URL=https://example.com/gotify
GOTIFY_TOKEN=app-token
```

NapCat / OneBot HTTP API 需要按实际 endpoint 和目标类型调整。下面只是常见 body 形态示例，`user_id`、`group_id`、URL 路径和鉴权方式都应以你的 NapCat 配置为准：

```env
# 私聊：CUSTOM_WEBHOOK_URLS=http://127.0.0.1:3000/send_private_msg
CUSTOM_WEBHOOK_BODY_TEMPLATE={"user_id":123456,"message":$content_json}
```

```env
# 群聊：CUSTOM_WEBHOOK_URLS=http://127.0.0.1:3000/send_group_msg
CUSTOM_WEBHOOK_BODY_TEMPLATE={"group_id":123456789,"message":$content_json}
```

## 通知路由策略

P3 新增三类通知路由配置：

| 路由类型 | 配置 key | 当前生产者 |
| --- | --- | --- |
| `report` | `NOTIFICATION_REPORT_CHANNELS` | 单股推送、聚合日报、大盘复盘、合并推送、飞书文档成功链接 |
| `alert` | `NOTIFICATION_ALERT_CHANNELS` | EventMonitor 触发通知、盘内自选盯盘速报 |
| `system_error` | `NOTIFICATION_SYSTEM_ERROR_CHANNELS` | 预留能力；当前不新增自动系统错误生产者 |

配置值为逗号分隔渠道枚举：`wechat,wechat_work_app,dingtalk,feishu,telegram,email,pushover,ntfy,gotify,pushplus,serverchan3,custom,discord,slack,astrbot`。

- 留空或未配置：保持旧行为，发送到所有已配置静态渠道。
- 非空：只发送到路由列表与已配置渠道的交集；交集为空时不会 fallback 到全渠道。
- `send_to_context()` 不受路由限制，机器人会话上下文仍会收到触发任务的回复。
- 交互式命令（钉钉会话、飞书会话、Telegram）带有来源上下文时，会跳过 `FEISHU_WEBHOOK_URL` 等静态通知渠道；`SCHEDULE`、CLI、API 或无来源上下文的任务仍按 report 路由发送。
- 路由过滤发生在 Markdown 转图片前，`MARKDOWN_TO_IMAGE_CHANNELS` 只对路由后的渠道子集生效。
- `MERGE_EMAIL_NOTIFICATION` 不需要额外配置；只要 `email` 仍在 report 路由后的渠道中，现有合并邮件行为保持不变。
- `--check-notify` 会把未知渠道值报为 error，把合法但未启用的路由目标报为 warning。

### 盘内自选盯盘

推荐将轻量盯盘作为独立进程运行，避免启用每日完整分析调度：

```bash
python main.py --intraday-watch-only
```

需设置 `INTRADAY_WATCH_ENABLED=true`；执行间隔由
`INTRADAY_WATCH_INTERVAL_MINUTES` 控制，默认 30 分钟。调度以 09:30 和
13:30 为起点对齐墙上时钟，不会从上一轮完成时间开始延迟。每轮都会从当前
`.env` 重新读取 `STOCK_LIST`，因此 Web 保存自选后无需重启盯盘服务。
该任务不调用 LLM、不抓新闻，并通过 `alert` 路由推送；午休、盘后、休市和市场
阶段判断失败时只记录跳过日志，不发送消息。

同一独立进程还可启用 `INTRADAY_MARKET_MONITOR_ENABLED=true`，默认每 10
分钟对上证、深证和创业板指数取样。连续 3 个样本中至少 2 个指数同向，且累计
涨跌幅中位数达到 `INTRADAY_MARKET_TREND_THRESHOLD_PCT`（默认 0.35%）时，
只在“持续上涨/持续下跌/恢复中性”状态切换时推送。若至少 2 个核心指数相对昨收
跌幅达到 `INTRADAY_MARKET_DROP_ALERT_PCT`（默认 1.5%），则立即进入持续下跌
状态并推送，不要求盘中连续 3 个采样点严格单调下降。

启用 `INTRADAY_SCREENING_ENABLED=true` 后，系统会在
交易日 09:45 固定执行一次 `dragon_board` 强势题材选股；此外还会在
`INTRADAY_SCREENING_TIMES`（默认 10:00,14:00）动态选股：持续上涨使用
`dragon_board`，持续下跌使用 `low_volatility_quality`，中性震荡使用
`shrink_pullback`，并将最多 `INTRADAY_SCREENING_MAX_RESULTS`（默认 5）只候选股
通过 `alert` 路由推送。09:45 固定任务不受大盘状态映射影响；选股与大盘监控都会
跳过非交易日。

每只股票的速报同时给出确定性综合评分、建议、风险等级和主要加减分原因，不调用
LLM。数据库中存在持仓时，评分仍由技术面 70 分和成本/浮盈亏 30 分组成，但推送
不展示成本、持仓盈亏、账户金额、持仓数量或由成本推导的防守位。此类明细只在登录后的 Web 查看；非持仓自选使用归一化技术评分，
明确标记为“自选观察”，不会使用“继续持有”等持仓措辞。持仓读取失败时整轮自动
降级为技术观察。真实持仓的有效实时价低于前两个有效支撑位中的最近支撑时，会在
原盯盘推送中置顶显示 `🚨【跌破支撑】`、现价、支撑位和跌破幅度；实时行情缺失时
不会使用日 K 收盘价误触发。评分只是规则化风险提示，不构成投资建议，也不能替代
仓位和账户整体风险管理。

大盘状态变化、周期盯盘和动态选股通知生成后即时发送（`bypass_digest=True`），
不再缓冲到三份综合简报，也不提高严重级别来绕过其他降噪规则。采样和推送频率配置
保持不变：大盘默认每 10 分钟采样、状态变化才推送，持仓盯盘默认每 30 分钟。
盯盘消息使用“结论/风险 → 公开现价涨跌 → 主要理由 → 技术与支撑压力”的紧凑排版；
超长消息沿用编号分片，并优先按股票段落拆分，不提供交互式翻页。

启用 `STRATEGY_EVALUATION_ENABLED=true` 后，系统按策略数据时点在交易日 09:25、
09:45、10:00 分三批运行，并通过 `alert` 路由发送每日 Top N 摘要；每周最后一个
交易日（按交易日历判断，不固定等同周五）15:10 完成收益评测后按已启用的最长期限发送周榜，默认 T+5。盘前时间与开盘或盘中任务相同时，两批均会执行。
评测与后验任务在后台 worker 执行，通知成功或失败会写入对应评测批次状态。
合并简报将全策略消息归到“策略评测”。日报区分行情不可用、策略异常和正常空选，盘中缺少同期基准时提示无法排名。动态选股提示切换备用源或缓存滞后，不展示供应商异常链接。周榜使用最近 20 个到期批次的净超额、波动和连续跑输提示，详见[评测口径](screening-engine.md#全策略评测与策略排行榜)。

同时启用 `PORTFOLIO_TRADING_PLAN_ENABLED=true` 与通知聚合后，15:15 会在发送收盘
综合简报前生成一次只读组合交易计划，作为“持仓盯盘”事件合并到同一条企微消息。
交易计划推送仅包含定性风险状态、逐股规则动作及不涉及账户隐私的理由；净资产、
现金、成本、持仓数量和个人盈亏/回撤数值仅在 Web 展示。旧待发摘要如含账户明细，
发送前替换为隐私提示，避免升级后补发旧金额。交易计划明确声明不构成
收益保证或自动交易指令。计划生成失败不会阻断已经缓冲的其他收盘事件。

收盘计划沿用本轮盯盘的大盘状态，大盘持续下跌时暂停新增仓位。指定账户不可用时返回 400，不会转用其他账户。Web 交易计划按持仓市值从大到小分配可新增额度，受单股、最低现金、组合目标仓位和已识别行业净值占比上限（默认 30%）共同限制。浮亏、支撑失守、行情不足和 8% 回撤锁定时不提供补仓额度。行业优先取持仓字段，其次读取 `INDUSTRY_MAP_FILES` 与明确标为行业的板块。缺失会注明，未识别的部分可能导致低估集中度。最近 60 个交易日内至少有 20 组同日有效日收益且相关系数达到 0.80 时，Web 提示同向波动风险，不自动卖出。行业和相关性明细不进入群简报。

`STRATEGY_EVALUATION_DAILY_NOTIFY` 控制分时摘要与收盘检查通知，`STRATEGY_EVALUATION_WEEKLY_NOTIFY` 控制每周最后一个交易日的周榜。两项同时开启时，收盘检查和周榜共用一条消息。最近 3 个完整日扣费后超额均为负的策略会被标记，规则不会自动停用。错过时点的补跑条件见[评测说明](screening-engine.md#全策略评测与策略排行榜)。

交易计划缺少可靠估值时沿用上次风险状态，缺少有效大盘信号时暂停新增。单日亏损触及 1.5% 时当日停止新增，周回撤触及 4% 时本周目标仓位上限为 40%，组合回撤达到 8% 时同时禁止新增并将目标上限设为 40%。群简报仅提示限制状态，个人成交变化、持仓行业和共同题材仅在 Web 展示。

## 聚合报告失败隔离

P5 强化聚合报告通知路径的失败边界：`_send_notifications()` 在 report 路由过滤后对每个静态通知渠道单独发送。某个渠道抛异常会记录日志并视为该渠道失败，但不会跳过后续渠道，也不会中断分析主流程。

- 邮件按 receiver group 单独隔离；某个收件人分组失败时，后续分组仍会继续发送。
- 任一静态渠道发送成功时，P4 降噪 reservation 会写入正式记录；全部静态渠道失败或抛异常时，会释放 reservation。
- `send_to_context()` 仍独立于静态渠道 route 和降噪记录，用于回复触发任务的 Bot 会话上下文。

#1390 P6 的决策信号摘要沿用同一失败隔离边界：分析报告通知和告警通知只追加低敏 `decision_signal_summary` 摘要（动作、周期、理由、观察条件、风险和来源报告），不会输出 signal `metadata`、`evidence`、raw diagnostics 或 webhook/token。告警通知发送失败只记录通知尝试或 dispatch fallback，不回滚已经写入的 trigger 或 DecisionSignal。

DecisionSignal 通知摘要字段、敏感信息边界、迁移与回滚说明见 [DecisionSignal 决策信号专题](decision-signals.md)。

## 通知降噪机制

P4 新增进程内降噪，只影响静态配置渠道，不影响 `send_to_context()` 的机器人触发会话回执。默认所有配置关闭，未设置时保持旧行为。

| 配置 key | 默认值 | 说明 |
| --- | --- | --- |
| `NOTIFICATION_DEDUP_TTL_SECONDS` | `0` | 同一稳定去重 key 在 TTL 内只发送一次；`0` 关闭 |
| `NOTIFICATION_COOLDOWN_SECONDS` | `0` | 同一冷却 key 在窗口内限频；`0` 关闭 |
| `NOTIFICATION_QUIET_HOURS` | 空 | 静默时段，格式 `HH:MM-HH:MM`，支持跨午夜 |
| `NOTIFICATION_TIMEZONE` | 空 | 静默时段时区，如 `Asia/Shanghai`；留空使用 Python 运行时本地时区（通常由进程 `TZ` 或系统时区决定） |
| `NOTIFICATION_MIN_SEVERITY` | 空 | `info`, `warning`, `error`, `critical`；留空不过滤 |
| `NOTIFICATION_DAILY_DIGEST_ENABLED` | `false` | 预留配置；当前不会发送每日摘要或持久化摘要内容 |

严重级别默认值：

- `report`：`info`
- `alert`：`warning`
- `system_error`：`error`
- 未知或未设置路由：`info`

实现边界：

- 去重 / 冷却状态是当前 Python 进程内 dict，适用于 `main.py` 单进程和 `--serve` 单 worker。
- `uvicorn --workers N`、多容器或多台机器场景下状态不共享，降噪为 per-worker 近似生效。
- pipeline 单股和聚合报告路径使用稳定 key，避免报告内生成时间变化击穿去重；其他未显式传入 `dedup_key` 的 report 通知按内容 hash 去重。
- 未显式传入 `cooldown_key` 的调用按路由和严重级别共享默认冷却槽位，例如 report / info 的普通通知会共用同一个槽位。
- 同一进程内相同 key 的并发发送会先占用短生命周期 in-flight 槽位，避免突发重复发送；静态渠道全部失败时释放该槽位，不写入正式去重 / 冷却状态。
- 降噪判断异常时 fail-open：记录日志并继续发送静态渠道。
- `NOTIFICATION_TIMEZONE` 留空时使用 `datetime.now().astimezone()` 解析到的运行时本地时区；Actions / Docker 场景建议显式配置 `NOTIFICATION_TIMEZONE` 以避免时区歧义。

## WebPush / Apprise 评估

P6-D 只做设计评估，不新增依赖、`.env` 配置或运行时通知路径。结论是两者都不适合在本轮直接混入渠道实现 PR。

WebPush 后续如要实现，需要先单独设计订阅生命周期与安全边界：

- 需要 Web 前端注册 Service Worker；Service Worker / `PushManager.subscribe()` 依赖 secure context，生产环境通常必须走 HTTPS，本地开发可使用 localhost。
- 需要 VAPID 公私钥；订阅时要下发 public key，服务端发送时要持有 private key 并保护好密钥轮换策略。
- 需要浏览器权限交互，订阅必须由用户手势触发，不能在后台静默开启。
- `PushSubscription` 包含 endpoint 和加密 key，endpoint 属于 capability URL，应按 secret 处理并脱敏展示。
- 需要持久化订阅、处理订阅失效和设备解绑；当前 `.env` / 单进程配置模型不适合直接塞多个用户/设备订阅。
- 提交、删除、更新订阅的 API 要有认证和 CSRF 防护，不能只靠前端隐藏入口。

Apprise 后续如要引入，应先作为可选依赖评估，而不是默认依赖：

- Apprise 是通用通知库，覆盖面广，但会与当前已有 WeChat、Telegram、Discord、Slack、ntfy、Gotify、Pushover 等一等渠道重叠。
- 需要评估依赖体积、安装失败路径、Docker 镜像膨胀、GitHub Actions 依赖缓存和可选 extras 策略。
- secret 传递不能直接暴露完整 Apprise URL；需要统一脱敏、Web 测试目标遮罩和错误日志过滤。
- 发送失败应隔离在 Apprise 渠道内，不能影响已有渠道的失败隔离语义。
- 如果采用 Apprise，建议先新增单独 experimental channel 或 CLI-only spike，再决定是否纳入 Web 设置页和 Actions env。

## 本地配置

本地运行优先使用项目根目录 `.env`。复制 `.env.example` 后填写至少一个 minimal key 即可启用对应静态通知渠道；advanced key 只改变认证、安全、格式、路由或降噪行为，不会单独启用渠道。

```bash
python main.py --check-notify
```

`--check-notify` 是只读诊断：不发送通知、不写 `.env`、不进入分析流程。配置好 WebUI 后，也可以在系统设置页用单渠道测试发送真实测试消息；该测试只使用页面草稿临时配置，不保存 `.env`。

## Docker

Docker 场景可通过 `--env-file .env` / Compose `env_file` 注入通知相关环境变量。不要把宿主机 `.env` 作为单文件 bind mount 覆盖容器内 `/app/.env`，否则 Web 设置页保存配置时可能因 Docker mount point 限制导致原子替换或权限问题。新版 Web 设置页会在活跃 `.env` 缺少某些键时展示启动注入的同名环境变量作为兜底；如果需要让 WebUI 保存后的通知配置在容器重建后继续保留，请将 `ENV_FILE` 指向 `/app/data/runtime.env` 等可写数据卷文件，并同步更新或移除启动环境中的同名旧值，避免重启后被覆盖。

降噪静默时段建议显式配置 `NOTIFICATION_TIMEZONE`，避免容器默认时区与预期不一致。自签名内网 webhook 可临时使用 `WEBHOOK_VERIFY_SSL=false`，但不要在公网链路关闭证书校验。

## GitHub Actions

默认 `00-daily-analysis.yml` 只读取表格中显式映射的 Secret / Variable。新增 repository Secret 或 Variable 后，只有变量名已经出现在 workflow `env:` 中才会进入运行进程；`STOCK_GROUP_N` / `EMAIL_GROUP_N` 这类任意编号变量不会自动导入。

Secret 适合 token、password、webhook URL 等敏感项；Variable 适合 `WECHAT_MSG_TYPE`、`EMAIL_SENDER_NAME`、路由、降噪窗口和时区这类非敏感行为配置。`MARKDOWN_TO_IMAGE_CHANNELS` 与 `MERGE_EMAIL_NOTIFICATION` 默认不映射，如需在自己的 fork 中使用，应显式修改 workflow 并补充对应测试。

## Desktop

桌面端复用 Web 设置页的通知配置和单渠道测试入口。通知测试会发送真实测试消息，但只使用当前页面草稿值，不会自动保存；需要持久化时仍需点击保存配置。

桌面端可通过配置导出 / 导入恢复 `.env`。回滚某个通知渠道时，清空该渠道 minimal key 并保存即可；advanced key 留存不会单独启用渠道，但建议同步清理以减少后续排障噪音。

## 回滚方式

- 本地 / Docker：恢复旧 `.env`，或删除对应渠道 minimal key 后重启进程。
- GitHub Actions：清空或删除对应 Secret / Variable；未映射的 key 不会进入 workflow 运行进程。
- Desktop：使用配置备份导入旧 `.env`，或在设置页清空对应渠道配置并保存。
- 版本回退：P6/P7 新增的 `NTFY_*`、`GOTIFY_*`、路由和降噪 key 在旧版本中会被忽略；若要避免误导，应同时从 `.env` 或 Actions 配置中移除。

## 通知聚合简报

策略评测等普通 `alert` 通知可按固定时点合并为综合简报。大盘状态变化、周期盯盘和动态选股保持即时发送。默认关闭，未启用时保持逐条立即发送的旧行为。

| 配置 key | 默认值 | 说明 |
| --- | --- | --- |
| `NOTIFICATION_DIGEST_ENABLED` | `false` | 开启后 `alert` 路由普通事件缓冲进 `notification_digest_events` 表，等待简报时点合并发送 |
| `NOTIFICATION_DIGEST_TIMES` | `10:05,11:35,15:15` | 简报时点（HH:MM 逗号分隔），到点合并待发事件，超出每份上限时分批发送 |
| `NOTIFICATION_DIGEST_MAX_EVENTS` | `30` | 每份简报最多包含的事件数，优先安排持仓计划和大盘事件 |

行为边界：

- **紧急旁路**：`severity=critical`（或 `urgent`/`emergency`）以及内容命中「相对昨收大幅下跌 / 跌破支撑 / 数据源全部不可用」标记的通知不缓冲，仍然立即发送。简报本体自身以 `critical` 级别发送，天然绕过缓冲，不会递归聚合。
- **去重**：按 `dedup_key`（未传时按路由+内容 hash）去重，未发送的重复事件只保留一条。
- **可靠投递**：评测通知入队标记为 `queued`。每批至少一个渠道接受后，仅为该批事件写入 `sent_at`，并更新关联评测或复盘的发送状态。全部渠道失败时停止本轮发送，该批和后续待发项在下一时点重试。渠道接受不代表用户已读。
- **顺序**：噪音抑制（去重 / 冷却 / 静默时段）先于聚合判断，被降噪拦截的通知不会进入简报。
- **失败兜底**：聚合缓冲自身出错时 fail-open，原通知按普通路径立即发送。
- **适用范围**：仅拦截 `route_type=alert` 的静态渠道推送；`report` 路由（分析报告）、机器人会话回执不受影响。
- 调度依赖 `main.py --schedule` / `--intraday-watch-only` 的墙上时钟循环；时点匹配同一分钟内幂等（claim 一次）。

## 每日模拟推荐

开启 `DAILY_PICKS_ENABLED=true` 后，早报、收盘复盘、周榜和模拟风险提醒会分别发送到已配置且获 `alert` 路由允许的企业微信群机器人（`wechat`）和企业微信应用（`wechat_work_app`）。只启用其中一个渠道时只发到该渠道。应用沿用 `WECHAT_WORK_TOUSER` 指定的接收范围，默认 `@all` 为全部可见成员。系统按交易日、消息类型和渠道记录发送结果。再次触发时只重试未成功的渠道，升级前已完成的任务不会自动补发。渠道接受请求不代表成员已读。

选股消息直接发送，不再逐策略推送或重复进入合并简报。持仓盯盘等独立通知保持原设置。每日 09:15 推荐、16:30 收益复盘沿用 `STRATEGY_EVALUATION_DAILY_NOTIFY`，每周最后一个交易日 17:30 周报沿用 `STRATEGY_EVALUATION_WEEKLY_NOTIFY`。盘中沪深 300 跌幅达到 1.5%、关注股跌幅达到 3% 或 09:45 涨幅达到 5% 时单独提醒，同一事件每日一次。行业轮动 1.1 在早报逐只标明高开达到 3% 跳过、09:35 后模拟入场。早报按入选顺序编号，逐只列出评分、行业、策略、观察区间和突破参考价。风险相同时在顶部统一列出，不同时逐只标明。数据说明放在末尾。复盘展示收益率及当日新入场的模拟止损、止盈参考价，不发送账户金额、股数、实际持仓成本或盈亏金额。推送失败会在对应时间窗口内重试。

早报附模拟退出日期和条件。参考价显示到分，止损向下取整、止盈向上取整。自 T+1 起，调度器在交易时段每分钟检查当日高低价。相对模拟入场价触及 −5% 或 +10% 时发送一次模拟退出提醒，标注触线时间所在的检查时段、参考线和检查时行情。触线后价格可能已经回到区间内。提醒不代表真实成交。同一股票当天只提醒首次检测到的退出信号，停牌和一字跌停时不假定能够卖出。收盘按日线复核，日内先后顺序不明时仍采用原定的保守结算规则。

自 T+5 当日 14:30 起，将尚未触发且仍持有的到期股票合并提醒一次，不能退出的持仓顺延至后续交易日。止损、止盈和到期提醒按现有企微渠道分别去重。若仅需停用 15:15 收盘综合简报，可配置 `NOTIFICATION_DIGEST_TIMES=10:05,11:35`，收盘评测、独立风险提醒与 16:30 模拟复盘仍照常执行。
