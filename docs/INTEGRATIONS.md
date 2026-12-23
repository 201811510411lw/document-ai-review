# 外部集成

本文只描述当前代码已经实现的集成边界。外部依赖未配置时，OpenAPI operation 仍可能存在，但对应业务链路不可用。

## 集成总览

| 集成 | 当前职责 | 主要失败边界 |
| --- | --- | --- |
| SRM | 提供供应商证照和 SKU 产品报告元数据 | 来源记录缺失、附件缺失或字段不满足筛选条件 |
| StarRocks | 承载同步后的 SRM、批次报告和 OA 来源表 | 连接或查询失败时返回明确错误，不伪造 demo 来源 |
| OA | 提供烟草证一致性审核的流程、门店和附件证据 | 通过 ecology MySQL 实时读取流程和附件；提供专用 token 的异步受理与轮询，并向服务端固定地址回调最终结果 |
| 企业微信 | OAuth 登录、操作人身份和审核通知 | 登录配置不完整或通知发送失败 |
| OCR / LLM | 文本获取、视觉识别、字段抽取和解释 | 只辅助抽取和结构化，不能替代 Domain Rule 作最终裁判 |
| 远程文件 | 下载 PDF/JPEG/PNG 并交给文本层、OCR 或视觉 adapter | 超时、HTTP 非 200、空文件、类型不支持或类型冲突 |
| 影刀 RPA | 烟草证官网验真触发、轮询、查询和 callback 兜底 | 业务负面 `FAILED` 与技术未完成 `ERROR` 必须分开 |

## 配置与鉴权映射

非敏感配置以 [`app-config/app.yaml.example`](../app-config/app.yaml.example) 为模板，Secret 以 [`.env.example`](../.env.example) 为模板。下表列出主要映射；完整键集合由 `app.core.config` 决定。

| 集成 | YAML / Shell 配置 | Secret / 鉴权 |
| --- | --- | --- |
| SRM / StarRocks 来源 | `starrocks.host/port/database`，对应 `STARROCKS_HOST/PORT/DATABASE` | `STARROCKS_USER`、`STARROCKS_PASSWORD` |
| Review Result MySQL | `review_result_mysql.host/port/database`，对应 `REVIEW_RESULT_MYSQL_HOST/PORT/DATABASE` | `REVIEW_RESULT_MYSQL_USER`、`REVIEW_RESULT_MYSQL_PASSWORD` |
| OA ecology 源库 | `oa_source_mysql.host/port/database`，对应 `OA_SOURCE_MYSQL_HOST/PORT/DATABASE`；数据库为 `ecology` | `OA_SOURCE_MYSQL_USER`、`OA_SOURCE_MYSQL_PASSWORD`，应使用只读账号 |
| OA 附件 NAS | `oa_source_files.nas_root/path_mappings`，对应 `OA_NAS_ROOT` 和 JSON 对象 `OA_NAS_PATH_MAPPINGS`；路径映射结果必须位于允许根目录内 | 无 |
| OA 自动审核 | `TOBACCO_CONSISTENCY_OA_BUSINESS_LICENSE_FIELD` 等 `tobacco_consistency.oa_*` 配置来源字段；`OA_AUTO_REVIEW_CALLBACK_URL` / `oa_auto_review.callback_url` 配置结果接收地址 | `OA_AUTO_REVIEW_TOKEN` 用于触发和轮询的 `X-OA-Token`；可选的 `OA_AUTO_REVIEW_CALLBACK_TOKEN` 仅在接收端启用鉴权时用于结果回调，且不得与入站 token 复用 |
| 企业微信 | `wecom.corp_id/agent_id/notification_base_url`，对应 `WECOM_CORP_ID`、`WECOM_AGENT_ID` 等；准入由企微应用可见范围控制 | `WECOM_SECRET`；通知 worker 另用 `WECOM_WORKER_TOKEN` |
| OCR / LLM | provider、模型、超时等；例如 `BUSINESS_LICENSE_VISION_PROVIDER`、`ALIYUN_OCR_API_URL`、`OPENAI_BASE_URL` | `ALIYUN_OCR_APPCODE`、`OPENAI_API_KEY` |
| 影刀 RPA | `rpa_verification.tobacco_license.*`，对应启用开关、base URL、access key ID、`RPA_VERIFICATION_YINDAO_ROBOT_UUID`、精确账号和超时参数 | `RPA_YINDAO_ACCESS_KEY_SECRET` |
| 远程文件 | 当前支持类型和默认下载超时由 adapter 固定，没有独立 YAML 映射 | 只使用来源 URL 本身提供的访问能力 |

Shell 环境变量可覆盖 YAML；dotenv 文件只加载 Secret 白名单。精确优先级和部署方式见[运维手册](OPERATIONS.md)。

## 关键数据映射

| 来源字段或结果 | 应用内映射 |
| --- | --- |
| SRM `typeName='营业执照'` / `食品经营许可证` / `食品生产许可证` | 对应证照 `declared_document_type` 和供应商维度 Source Task |
| SRM `category='sku'`、`typeName='产品报告'` | `declared_document_type='product_report'` 和 SKU 专用 Source Task |
| StarRocks 批次报告行 | `declared_document_type='batch_report'` 的批次 Source Task |
| OA 流程、门店与三个附件字段 | 烟草一致性来源证据；附件识别结果进入双证 Workflow，OA 门店名不替代证照主体字段 |
| 企业微信用户 ID | 工作台会话与人工审核操作人审计；已登录用户可执行人工审核 |
| 影刀任务状态、结构化输出和官网提示 | 明确查无记录映射为 `NOT_FOUND`，缺少可判定证据时不得生成业务负面结论 |

## SRM 与 StarRocks

应用通过 MySQL 协议访问 StarRocks 同步表和 OA ecology 源库。营业执照、食品证照和产品报告 Source Task 从 SRM 同步数据构造；OA 烟草证来源直接查询 ecology。建表脚本只定义应用消费的 StarRocks 表，不负责把源系统数据同步进来，详见 [StarRocks 来源表](sql/README.md)。

产品报告使用 SKU 专用 Source Task：`category='sku'`、`typeName='产品报告'`，不能复用供应商证照 Source Task 的语义。审核结果不写回来源表，而是写入独立的 Review Result MySQL。

## OA 烟草证来源

OA 自动审核和烟草证来源文件接口直接查询 `ecology` MySQL 中的 `formtable_main_283`、`workflow_requestbase`、`workflow_requestlog`、`docdetail`、`docimagefile`、`imagefile` 六张源表，不再等待 StarRocks ODS 同步。`workflow_requestlog` 用于识别申请人本次提交，其他表用于定位流程和附件。应用从允许的 NAS 根目录准备附件，并将文件复制或安全解压到受控数据目录。路径必须位于允许目录内；加密附件、损坏压缩包、缺失文件和越界路径都会产生明确错误。

当 OA 数据库中的绝对路径前缀与容器挂载路径不一致时，通过 `oa_source_files.path_mappings` 显式转换。例如 UAT 可将 `/usr/weaver/datas` 映射到容器内的 `/data/oaec`，生产直接返回 `/data/...` 时不配置映射。服务按最长路径前缀匹配，转换后仍执行规范化和 `nas_root` 边界校验；路径映射不能用于放开 NAS 以外的文件访问。

证照字段必须来自附件识别结果或人工确认，不能使用 OA 门店名称补造主体字段。
OA 自动审核按调用方显式提供的正整数 `workflow_id` 和精确 `requestid` 获取 OA MySQL/NAS 附件，并自动从提交日志区分首次提交、重提和网络重试；当前“烟草商品建档申请”流程传 `614`，
用 `X-OA-Token` 鉴权并受理后台审核，完成后向服务端配置的固定地址 POST 最终结果；
系统不会主动推进 OA 流程，也不会调用请求方传入的任意 callback URL。

## 企业微信

企业微信集成包含 OAuth 登录和审核通知。OAuth 使用应用 `corp_id`、`agent_id` 与 `secret`；准入由企业微信自建应用的可见范围控制。工作台保留真实会话校验，所有有效登录用户均可执行人工通过、驳回、要求补件和 OA 回传重试；这些操作继续保存操作人身份和意见，不再使用应用内审核员或管理员名单限制。

`WECOM_REVIEWER_USER_IDS` 仅控制审核通知的收件人，不参与人工审核鉴权；既有 `WECOM_ADMIN_USER_IDS` 不再用于授权，无需配置。`/auth/profile` 中的 `is_admin` 保留为现有菜单兼容字段，工作台统一显示“工作台用户”，不据此声明用户具有独立的管理员角色。

审核完成后可写入通知队列。通知 worker 是独立入口，必须使用 `WECOM_WORKER_TOKEN`，发送失败会按队列策略重试，最多 3 次。该 token 不等同于 Web Console 会话，也不应放入 YAML。

## OCR、LLM 与远程文件

真实 PDF 优先读取文本层；文本层缺失时再使用 OCR 或视觉解析 adapter。远程下载当前只接受 PDF、JPEG 和 PNG，通过 HTTP 状态、内容和文件类型校验后才进入识别流程。

OCR / LLM 可用于字段抽取、归一化、解释和结构化输出。最终通过、不通过、风险等级和是否进入人工复核由确定性的 Domain Rule 与 `RuleResult` 汇总。

## 影刀 RPA

影刀 RPA 是可选的烟草证官网验真集成。服务按 `data.jobUuid` 轮询结果并保存到 Review Result。

在 `rpa_verification.tobacco_license.yindao.account_names` 配置机器人账号列表。也可设置
`RPA_VERIFICATION_YINDAO_ACCOUNT_NAMES`，支持 JSON 字符串数组或英文逗号分隔的账号。
非空列表优先于旧的 `account_name`。只保留旧字段时继续使用单机模式。

- 账号池使用影刀 `client/list` 分页查询，按配置顺序选择空闲且未占用的账号。无可用账号时每 10 秒重查，单次验真最多 600 秒、6 次派发，每个账号至多尝试一次。
- 池模式向影刀提交 60 秒排队时限，运行时限默认 300 秒。排队满 30 秒且未开始时调用 `job/stop`，再按原 UUID 查询。仅在确认未启动即取消、停止、跳过或技术故障终态时换机。技术故障账号冷却 5 分钟。业务负面、运行后被中断或状态不明确时不换机。
- 审核库按项目既有建表流程创建 `rpa_dispatch_claims` 和 `rpa_dispatch_attempts`。调用影刀前先保存幂等 UUID、任务与账号占用，收到影刀任务 UUID 后立即补记。派发历史仅展示脱敏账号，账号占用最长 15 分钟，未确认的任务占用不会自动解除。遇到 `RPA_DISPATCH_PENDING` 时按 `task_id` 核查派发记录和影刀运行详情，勿直接重新提交。

- `AUTHENTIC`：任务完成且官网证据通过。
- `NOT_FOUND`：官网明确查无记录。对于没有 `verify_status` 的 `finish` 任务，`parameter=false` 且 `result` 或 `exception` 输出项完整匹配“未找到符合条件结果！”时，无需官网请求 ID。允许首尾空白和中英文感叹号差异。检查 `result` 数组与 `robotParams.outputs` 中的同名项，若有冲突、非空 `error_message` 或任务消息（`remark` / `msg`），不做此推断。查无记录后停止该候选派发，未能确定唯一有效号时转人工。
- `FAILED`：任务完成后的业务负面结果；`parameter=false` 还必须有非空 `responseId`。
- `ERROR`：鉴权、配置、超时、协议或结果不完整等技术问题，不能表述为假证。

复核模型由 `OA_AUTO_REVIEW_TOBACCO_LICENSE_QWEN_REVIEW_MODEL` 配置，默认 `qwen3.5-ocr`。前置验真只在确认未执行时允许换机，已执行或执行状态不明时不得重派。两模型异号时，成功候选必须有官网返回号。仅从影刀 `result`、`robotParams.outputs` 及结构化结果的 `verified_license_no`、`official_license_no`、`official_certificate_no`、`license_no` 或 `许可证号` 读取，不能使用输入参数或 `certificate_no` 回填。

不要通过本地测试触发真实 RPA。测试和离线验证应设置 `RPA_VERIFICATION_TOBACCO_ENABLED=false` 或使用替身。

## 安全边界

- Secret 只放 Shell 环境、根 `.env` 或 `ai-service/.env`，不要写入 YAML、日志或文档。
- 不记录 access token、数据库密码、证书内容或完整外部账号信息。
- 远程文件和 OA/NAS 本地文件都必须经过类型与路径边界检查。
- 外部业务负面结果与技术失败分别建模，技术错误不得升级为业务结论。
