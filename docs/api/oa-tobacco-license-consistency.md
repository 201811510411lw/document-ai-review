# OA 烟草证一致性自动审核接口

## 触发审核

`POST /api/v1/tobacco-license-consistency/oa-auto-review`

请求头：`Content-Type: application/json`、`X-OA-Token: <shared-secret>`。

```json
{
  "requestid": 584412,
  "store_code": "00001",
  "store_name": "示例门店",
  "franchisee_name": "成都示例商贸有限公司",
  "workflow_id": 614
}
```

`requestid`、`store_code` 和正整数 `workflow_id` 均为必填。单店自动审核还应提供
`franchisee_name`，用于核对证照主体与加盟商主体；缺失时进入人工复核，服务不会使用
`store_name` 猜测企业主体。当前“烟草商品建档申请”流程
传 `614`；接口使用调用方提供的流程 ID 精确查询来源记录。为兼容现有 OA 调用，
`callback_url` 可传空字符串并会被忽略，非空 URL 会被拒绝；接口不接受证照字段。
OA 无需传入 `submission_version`。系统使用 `workflow_id + requestid` 查询
`workflow_requestlog`，以最新申请人提交事件的 `LOGID` 作为稳定的 `submission_log_id`，并按提交
事件顺序推导从 `1` 开始的 `submission_version`。首次提交任务 ID 为
`tc-oa-{workflow_id}-{requestid}`，版本 `2+` 的任务 ID 为
`tc-oa-{workflow_id}-{requestid}-s{submission_version}`。同一提交日志的重复调用由结果库幂等占位
保护，不重复执行文件下载、OCR 或 RPA；驳回后用户重新提交产生新日志，系统创建新任务并重新读取
当前附件执行 OCR。没有提交日志时按首次提交处理；日志查询失败时接口返回 `503`，不会误用旧结果。
为兼容诊断调用，接口仍接受显式正整数 `submission_version`，正常 OA 集成不应传该字段。

系统从 OA 源端 MySQL `formtable_main_283` 读取门店模式：仅 `mdms` 非空时按单店审核，仅 `mdms1`
非空时按店中店审核；字段具体值仅表示烟草是否经过收银系统，不参与证照一致性结论。双空、
双非空或同一请求附件行的字段空值位置不一致时返回非重试来源错误，不再根据附件数量猜测模式。
店中店模式下，系统尝试把主体名称和负责人同时与烟草证唯一匹配的一张营业执照分配为烟草持证
主体营业执照，另一张分配为加盟店营业执照。无法唯一分配、候选超过两张或材料冲突时进入人工复核。店中店不要求加盟店
营业执照与烟草持证主体同名或负责人相同，但三份证照地址必须标准化一致；地址仅近似、包含或存在
不同门牌写法时，必须凭门牌照片或政府同址证明人工确认。

并发请求由结果库中的原子任务占位协调。触发响应不包含最终审核决定：

```json
{
  "code": 0,
  "message": "accepted",
  "data": {
    "status": "processing",
    "task_id": "tc-oa-614-584412",
    "workflow_id": 614,
    "submission_version": 1
  }
}
```

## 结果回调

审核完成后，服务使用 `application/json`，向服务端配置的 `oa_auto_review.callback_url` 发起
`POST`。仅在配置 `OA_AUTO_REVIEW_CALLBACK_TOKEN` 时，服务才在 `X-OA-Callback-Token` 请求头中
携带独立回调密钥。当前 UAT 地址为
`https://oa.lsym.cn:8080/api/bicallback/result`。请求体如下：

```json
{
  "workflow_id": 614,
  "requestid": 584412,
  "submission_version": 1,
  "store_code": "00001",
  "result": {
    "code": 0,
    "message": "success",
    "data": {
      "decision": "pass",
      "task_id": "tc-oa-614-584412",
      "summary": "营业执照与烟草证一致性校验通过",
      "pass_reason_text": "OCR审核通过：已确认上传材料为有效的营业执照和烟草专卖零售许可证；烟草证许可证号已成功识别；《营业执照》与《烟草证》的主体名称、经营地址、法定代表人/负责人均对应一致；证照主体名称与OA加盟商名称一致；烟草证在有效期内。",
      "mismatch_count": 0,
      "mismatch_rejection_threshold": 4,
      "field_differences": [],
      "next_node_review_required": false,
      "rpa_verification": {
        "status": "AUTHENTIC",
        "certificate_no": "510100000001",
        "verified_at": "2026-10-27T10:00:00+00:00",
        "result_label": "官网验真通过",
        "screenshot_url": "https://files.example.test/rpa/verify.png"
      },
      "view_url": "iVBORw0KGgoAAA...",
      "rule_results": [
        {
          "rule_code": "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
          "rule_name": "主体名称一致",
          "passed": true,
          "risk_level_on_failure": "MEDIUM",
          "message": "主体名称一致通过",
          "details": {
            "field": "subject_name",
            "expected": "成都示例商贸有限公司",
            "actual": "成都示例商贸有限公司",
            "difference": null
          }
        }
      ],
      "needs_manual_review": false
    }
  }
}
```

网络错误、HTTP 408/429 和 5xx 最多尝试三次。HTTP 2xx 只表示请求已送达；响应 JSON
明确返回失败时，本次回调仍记为失败。空响应或无法识别的响应记为“HTTP 已投递、OA 业务未确认”。
审核详情保存并展示回调目标、实际请求 JSON、尝试次数、HTTP 状态、脱敏且限长的响应正文、
业务接受状态和错误。历史版本未保存的请求正文不会被重建为真实发送记录。
OA 应按 `task_id` 幂等消费可能重复的回调，并使用服务端返回的 `submission_version` 关联本次提交，根据
`result.data.decision` 执行流程分支。旧版本迟到的回调不得覆盖较新提交版本的流程状态。
callback 是面向 OA 的兼容投影；兼容期内继续发送完整 `rule_results`，并为其中所有失败规则
补充非空 `suggestion`，避免现有 OA 接收端读取旧字段时异常或显示 `null`。完整原始规则执行
结果仍保存在审核结果中，并可通过轮询/详情接口查看。自动通过时必须把
`pass_reason_text` 写入通过备注，OA 退回时必须把
`reject_reason_text` 写入流转意见，人工处理时写入 `manual_review_reason_text`；“建议”字段
优先读取对应原因项的 `suggestion`，旧实现可从失败规则的 `suggestion` 兼容读取。这三个面向 OA
的文本位置统一使用可执行的业务处理建议，不得直接展示“子审核未形成可靠自动结论”或
“证据完整不足”等内部诊断；内部诊断继续保留在完整 `rule_results` 中供审计排障。
`data.rpa_verification` 同时提供官网验真状态和来源 `screenshot_url`，不包含影刀原始响应。
OA callback 会把截图地址、Data URL 或裸 Base64 统一转换为裸 Base64：`pass` 和 `reject` 放在
`data.view_url`，`exception` 以及自动 `manual_review` 映射结果放在 `data.error.view_url`。
截图不再追加到评价文本。
领域结果和轮询接口保留四态；当前 OA callback 接收端只支持三态。自动审核产生的
`manual_review` 在 callback 中映射为 `decision=exception`，并携带
`error.code=REVIEW_REQUIRES_MANUAL_REVIEW`、`retryable=false`、
`review_decision=manual_review`、`next_node_review_required=true` 以及完整人工处理原因，
由 OA 进入专用人工审批节点。人工明确要求补件时同样使用非重试 `exception`，但设置
`next_node_review_required=false`。

字段差异拒绝阈值为 4。证据可靠时，0 项普通字段不匹配返回 `pass`，1..3 项返回
`manual_review` 并由 callback transport `exception` 流转到专用人工审批节点；`>=4` 项返回
`reject`。子审核未就绪、关键证据缺失或候选
冲突时优先返回 `manual_review`，不得用不可靠字段触发自动驳回。烟草证明确已过期属于硬性拒绝条件，
即使总差异少于 4 项也返回 `reject`。证照类型、许可证号、主体名称、经营地址、
负责人和有效期纳入字段差异计数，过程状态和证据完整性规则不计数。`field_differences`
逐项提供 `field`、`field_label`、`expected`、`actual`、`difference`、`rule_code`、
`rule_name` 和 `message`，放行与驳回回调都会携带该列表。

先用 `qwen3.8-max` 抽取烟草证，再用 `qwen3.5-ocr` 独立读取许可证号。两次识别同号时只验真一次，
官网明确成功且无冲突才继续。异号时分别验真，只有一个候选成功且官网返回号与之相符、另一个明确为
`FAILED`、`SUSPECTED` 或 `NOT_FOUND` 时，采用成功号码及其原文证据继续审核。
无成功、双成功、超时、技术异常或无法确认结果均转人工，停止营业执照识别和一致性核对。
未启用 RPA 时，同号可跳过验真，异号转人工。官网验真通过不代表最终审核通过。

`decision` 取值：

- `pass`：证据可靠且没有字段差异，表示自动审核通过；`pass_reason_text` 按单店或店中店模式
  说明 OCR 已完成并通过的字段校验范围，可直接写入 OA 通过备注。
- `reject`：字段差异达到 4 项或烟草证明确已过期；OA 退回申请人。
  自动拒绝摘要使用“`一致性核对未通过，共 N 项问题`”，`reject_reasons` 逐项保留
  `rule_code`、`rule_name`、`message`、`suggestion` 和完整 `details`，`reject_reason_text`
  提供可直接写入 OA 流转意见的合并文本。
- `manual_review`：证据可靠但存在 1..3 项普通字段差异，或子审核未就绪、关键证据缺失、
  候选冲突等不能自动形成结论的领域结果。callback 使用带
  `REVIEW_REQUIRES_MANUAL_REVIEW` 的非重试 `exception`；自动人工复核进入专用人工审批节点，
  人工处置通过独立流程接口执行。
- `exception`：callback 传输层同时承载两类结果。`error.code=REVIEW_REQUIRES_MANUAL_REVIEW`
  且 `retryable=false` 时进入人工审批；其他情况表示 StarRocks、NAS、OCR、LLM、
  持久化等技术失败，OA 可根据 `data.error.retryable` 决定是否重试。领域结果仍分别保留
  `manual_review` 和 `exception`。

控制台人工驳回和要求补件必须填写处理说明。人工处置使用企微会话映射出的 OA 用户身份，
通过 OA 标准 `submitRequest` / `rejectRequest` 操作当前流程，不调用机器人 `bicallback`。
认证、账号映射与失败处理见 [人工流程认证与操作](oa-manual-workflow.md)。

触发请求已被正常受理时 `code` 为 `0`；鉴权失败返回 HTTP 401，参数校验失败返回
HTTP 422，回调地址未配置返回 HTTP 503。最终 `exception` 作为回调业务结果发送。

## 本地调用样例

仓库提供 OA 调用方模拟脚本，用于在不改动 OA 系统的前提下验证鉴权、触发和轮询契约。
该脚本不会伪造 StarRocks、NAS 或 OCR 数据，需使用真实可用的 OA `requestid` 与门店编码。

```bash
cd ai-service
export OA_AUTO_REVIEW_TOKEN='<shared-secret>'
python scripts/oa_auto_review_smoke_test.py \
  --base-url http://127.0.0.1:8000 \
  --requestid 584412 \
  --store-code 00001 \
  --poll
```

Windows PowerShell 可改为 `$env:OA_AUTO_REVIEW_TOKEN = '<shared-secret>'`。只有触发响应为
`REVIEW_IN_PROGRESS` 时，`--poll` 才会继续请求结果接口。

## 轮询结果

`GET /api/v1/tobacco-license-consistency/reviews/{task_id}/oa-result`

请求头：`X-OA-Token: <shared-secret>`。响应使用相同的
`code / message / data` 包装，最终决策位于 `data.callback.decision`。
已完成人工决定的任务返回 HTTP `409` 和 `OA_MANUAL_ACTION_NOT_REPLAYABLE`，不再向机器人提供人工决定。

## 运维配置

```dotenv
OA_AUTO_REVIEW_TOKEN=<strong-random-secret>
# 可选：仅在 OA 回调接收端启用鉴权后配置。
# OA_AUTO_REVIEW_CALLBACK_TOKEN=<strong-random-callback-secret>
```

```yaml
oa_auto_review:
  callback_url: https://oa.lsym.cn:8080/api/bicallback/result
```

OA 调用地址必须指向实际部署且 OA 网络可达的服务，Pod 也必须能够访问回调地址。
当前后台任务不是持久化队列；Pod 在审核或投递期间重启可能中断回调，此时 OA 使用轮询接口
恢复结果。回调应使用 HTTPS；当前 UAT 接收端未启用鉴权，服务发送无认证回调。接收端未来启用
鉴权时，双方必须配置独立的 `OA_AUTO_REVIEW_CALLBACK_TOKEN`，且不得复用入站 token。
