---
name: tobacco-license-review
description: 烟草专卖零售许可证单证识别、来源文件准备与基础合规审核规则 Skill。用于维护烟草证字段抽取、OA/StarRocks 附件来源口径、规则校验、人工复核和结构化输出口径。
---

# tobacco-license-review

## 能力边界

用于维护烟草专卖零售许可证单证识别与基础合规审核规则。当前阶段已支持从 OA 同步到 StarRocks 的来源表查询烟草证附件元数据，并从本地 NAS `/data` 解压文件到项目数据目录供前端预览和下载。

本 Skill 维护规则和口径，不直接调用 OCR、LLM、StarRocks、OA、NAS、国家烟草证平台或前端接口。运行时代码负责读取来源数据、解压文件、执行 OCR/LLM、组装 `ReviewResult`。

当前运行时已支持通过影刀 RPA 发起国家烟草证官网真伪核验；本 Skill 只维护验真编排口径，不直接调用官网或影刀接口。

## 当前来源文件准备口径

来源系统为 OA e-cology，StarRocks ODS 表命名为 `_df` 每日全量快照：

```text
ods_oa_ecology_formtable_main_283_df
ods_oa_ecology_workflow_requestbase_df
ods_oa_ecology_docdetail_df
ods_oa_ecology_docimagefile_df
ods_oa_ecology_imagefile_df
```

烟草证流程：

- `workflow_requestbase.WORKFLOWID = 614`。
- 表单主表为 `formtable_main_283`。
- 烟草证附件 ID 字段为 `formtable_main_283.ycxsxkz`。
- 营业执照附件 ID 字段是 `formtable_main_283.yyzz`。该字段可能包含一张单店营业执照，也可能同时包含店中店的烟草持证主体营业执照和加盟店营业执照，不能只按 OA 字段或上传顺序指定角色。
- OA 自动审核从源端 MySQL `formtable_main_283` 读取 `mdms` 和 `mdms1`：仅 `mdms` 非空时为单店 `standard`，仅 `mdms1` 非空时为店中店 `store_in_store`。字段值只表示烟草是否经过收银系统，不影响一致性审核；双空、双非空或同一请求附件行的字段空值位置不一致时返回非重试来源错误，不得回退到附件数量猜测门店模式。
- 同址门牌照片、政府机构地址证明等补充材料来自同一 OA 表单的其他附件字段；当前不预设其技术字段名。没有完成技术字段映射时，不得把地址近似自动判为一致。
- 附件链路：`ycxsxkz -> docdetail.ID -> docimagefile.DOCID/IMAGEFILEID -> imagefile.IMAGEFILEID/FILEREALPATH`。
- OA 文件优先使用本地 NAS 挂载路径 `/data` 读取。
- `ISZIP=1` 时按 zip 解压；`ISENCRYPT=0` 且 `ISAESENCRYPT=0` 时可直接读取。
- 解压后的文件保存到 `ai-service/data/tobacco_license/{store}/{requestid}_{docid}_{imagefile_id}/`。

来源文件准备只负责拿到可预览/下载的证照文件，不代表审核通过。

## 支持的输入

- 证照文件识别结果：`document_classification`、`extracted_fields`、`normalized_fields`。
- OA/StarRocks 来源字段：门店编码、门店名称、流程标题、申请内容、`requestid`、`docid`、`imagefile_id`、`FILEREALPATH`、有效期字段。
- OCR/LLM 原文证据：字段 evidence、OCR 文本片段、页码或图片区域。
- 审核日期。

## 字段抽取要求

OCR/LLM 字段抽取只能依据烟草证图片、PDF 页面或 OCR 文本中的可见文字，不得使用文件名、门店编码、OA 申请内容或来源系统字段猜测补全；无法确认时输出 `null`。

- `document_type`：烟草专卖零售许可证统一输出 `tobacco_license`。
- `document_type_raw`：证照图片上可见的大标题原文，例如“烟草专卖零售许可证”。
- `subject_name`：企业名称、字号名称、经营主体名称。
- `business_address`：经营场所、经营地址。
- `legal_person`：负责人、经营者或法定代表人。
- `license_no`：许可证号、许可证编号。
- `valid_from`：有效期起始日期，规范为 `YYYY-MM-DD`。
- `valid_to`：有效期截止日期，规范为 `YYYY-MM-DD`；无法确认输出 `null`。
- `issue_authority`：发证机关。
- `issue_date`：发证日期、核发日期。
- `ocr_text`：证照图片可见文字，按阅读顺序尽量完整保留。
- `*_evidence`：关键字段的 OCR 原文证据。

不允许因为字段与来源系统不一致就清空识别结果。必须保留 OCR/LLM 识别值，并在规则结果中说明差异。

## 审核规则

### 营业执照与烟草证一致性

- OA 自动审核必须显式传入正整数 `workflow_id`，来源任务由 `workflow_id + requestid` 精确定位，禁止按门店名称、标题包含或最新记录回退；当前“烟草商品建档申请”流程传 `614`。OA 无需传入 `submission_version`：系统从 `workflow_requestlog` 的申请人提交事件推导版本，并保存稳定的 `submission_log_id`；没有提交日志时按首次提交处理。
- OA 的 `store_code` 只用于与来源记录交叉校验，不作为证照字段或模糊查询依据。
- 两类证照子审核完成且业务字段均一致时可自动通过；存在少量字段差异时按下述阈值携带明细流转到 OA 下一节点复核。
- 自动一致性审核通常按字段差异数量决定 OA 流转：证据可靠时，0 项普通字段不匹配返回 `pass`，1..3 项返回 `manual_review` 并进入专用人工审批节点，`>=4` 项返回 `reject`。字段差异只统计证照类型、许可证号、主体名称、经营地址、负责人和有效期等业务字段；子审核状态、证据完整性等过程规则不计入字段差异数量。烟草证明确已过期属于硬性拒绝条件，即使总差异少于 4 项也返回 `reject`。
- 子审核未形成可靠自动结论、关键字段缺少 OCR 原文证据或候选材料冲突时必须优先返回 `manual_review`，不得使用这些不可靠字段触发差异阈值自动驳回。数据库、NAS、主流程 OCR、LLM 或持久化故障返回 `exception`。许可证号复核或官网验真无法确定唯一结果时转人工复核，不参与字段差异阈值计算。
- 领域结果、持久化和轮询接口保留 `pass`、`reject`、`manual_review`、`exception` 四态；当前 OA 接收端只支持 `pass`、`reject`、`exception` 三态。自动审核产生的 `manual_review` 在 callback 中使用非重试 `exception` 进入专用人工审批节点，并携带 `error.code=REVIEW_REQUIRES_MANUAL_REVIEW`、`review_decision=manual_review`、`next_node_review_required=true`、`manual_review_reasons` 和 `manual_review_reason_text`。该传输投影不得改变持久化的业务结论。人工明确要求补件同样映射为非重试 `exception`，但 `next_node_review_required=false`。
- 人工审批 `exception` transport 和 `reject` 回调均必须包含 `mismatch_count`、阈值和结构化 `field_differences`，逐项给出字段名、字段中文名、营业执照侧/期望值、烟草证侧/实际值、差异类型和规则信息，供 OA 下一节点展示和复核。`reject` 回调还必须包含决定性 `reject_reasons`、非空 `suggestion` 和可直接写入 OA 流转意见的 `reject_reason_text`。兼容期内 callback 保留完整 `rule_results`，并为其中的失败规则补充非空 `suggestion`；审核结果和轮询详情继续保留原始完整规则。
- OA 的 `manual_review_reason_text`、`reject_reason_text` 和原因项 `suggestion` 必须使用面向申请人的业务处理建议，说明需要补充或变更的材料以及可执行的下一步。`子审核未形成可靠自动结论`、`证据完整不足` 等内部规则诊断只能保留在原始 `rule_results` 和审计数据中，不得直接写入 OA 流转意见。名称、地址、负责人不一致时使用对应的合规风险与整改建议；证照识别或原文证据不足时提示重新上传清晰、完整原件及需要清晰可见的字段。
- 自动结果同时包含结构化字段差异与证据不足时，OA 流转意见优先展示字段差异对应的合规风险与整改建议；证据不足规则继续保留在完整 `rule_results` 和审计数据中。只有没有结构化字段差异时，流转意见才使用重新上传清晰、完整原件的提示。
- OA 流转意见按当前审核模式和失败字段组装：单店与店中店分别使用对应的主体名称、经营地址、法定代表人/负责人说明；审核通过的字段不得出现在 `manual_review_reason_text` 或 `reject_reason_text` 中，多个失败字段按字段分段展示。
- 自动审核 `pass` 回调必须包含非空 `pass_reason_text`，按单店或店中店模式明确说明 OCR 已校验通过的证照类型、许可证号、主体名称、经营地址、法定代表人/负责人和烟草证有效期等范围，供 OA 直接写入通过备注。人工复核通过时使用人工复核结论，不得把原有字段差异描述成 OCR 一致。
- OA 同一 `submission_log_id` 的重复调用必须按推导出的 `workflow_id + requestid + submission_version` 幂等返回，不重复执行文件下载、OCR 或 RPA。驳回后申请人重新提交会产生新的提交日志，系统自动创建新 Review Task、重新读取当前附件并执行 OCR；普通网络重试复用同一日志和任务。
- OA 触发接口受理后在后台执行审核，最终三态 callback 传输投影必须携带原始 `workflow_id`、`requestid`、`submission_version` 和 `store_code`；回调投递失败或三态映射不得改变已经形成并持久化的四态业务审核结论。
- 人工通过的领域结果为 `pass`，摘要必须明确为人工复核通过；人工驳回为 `reject`，必须携带人工填写的驳回原因；要求补件的领域结果必须保持 `manual_review` 并携带补件要求，只允许在 OA 三态 callback 投影中映射为专用、非重试的 `exception`。
- 回调的 HTTP 2xx 只证明传输送达。响应正文明确表示失败时必须记为失败；空响应或无法识别的 2xx 响应必须标记为业务未确认，不得宣称 OA 节点已经推进。
- 每次新回调必须保留可审计记录，包括脱敏后的目标地址、实际请求 JSON、触发来源、尝试次数、HTTP 状态、限长响应正文、业务接受状态、错误和时间；不得保存 Authorization、token、cookie、密码或其他凭据。

一致性审核支持两种互斥模式，OA 自动审核以源端 MySQL 的 `mdms` / `mdms1` 为模式事实源：

- `standard`：单店模式。上传一张营业执照和一张烟草证；两证主体名称、经营地址、负责人必须一致，且两证主体名称必须与 OA 提供的加盟商名称一致。OA 未提供真实加盟商名称时进入人工复核，禁止使用门店名称猜测。
- `store_in_store`：店中店模式。上传烟草持证主体营业执照、加盟店营业执照和烟草证。烟草持证主体可以与加盟商不同，不强制二者主体名称或负责人一致。

店中店规则：

- 烟草持证主体营业执照与烟草证的主体名称、负责人、经营地址必须一致。
- 加盟店营业执照不与烟草证比较主体名称和负责人；它用于证明零食有鸣经营主体及经营场所。
- 烟草持证主体营业执照、加盟店营业执照和烟草证的经营地址必须标准化后一致。地址叫法不同但实为同一经营场所时，必须提交能同时对应两个门牌号的门店照片，或派出所、房管局、社区委员会等机构出具的同址证明，并进入人工复核。
- 地址只存在包含、近似或模糊相似时不得自动通过。明确不同或无法判断时进入人工复核。
- 两张不同营业执照中，主体名称和负责人同时与烟草证唯一匹配的一张标记为烟草持证主体营业执照，另一张标记为加盟店营业执照。无法唯一分配、候选超过两张或候选冲突时进入人工复核。
- 单店检测到第二张不同主体营业执照时不能自动通过，应提示确认是否误选门店模式。

### 官网真伪核验编排

- OA 自动审核和控制台创建审核先使用 `qwen3.8-max` 识别烟草证，再使用 `qwen3.5-ocr` 对许可证号进行独立复核；两个模型的识别结果由上层流程决定影刀 RPA 官网验真候选，营业执照识别和两证/三证一致性规则在可靠验真通过后执行。
- 烟草证送验号码必须为 12 位数字（0–9），不得截断、补位或猜测。两个模型均成功读到号码时保留原始读数，只对格式合格的号码去重送验。仅一个合格时按单候选处理，均不合格时不送验并转人工复核。控制台明确确认的号码不合格时不回退到模型读数。
- 单候选明确验真成功可继续，若有官网返回号则必须匹配。两个不同的合格候选分别验真，仅在一个成功、官网返回号码与该候选一致、另一个为明确业务负面时继续。双成功、双失败或任一结果不明确均转人工。
- 每次尝试保留候选许可证号、任务 ID、状态、官网返回许可证号和结果证据。影刀输出的 `licenseNumber` 属于官网返回号，提交值不得当作官网返回号。
- 烟草证附件抽取子流程设置 `skip_rpa_verification=true`，由上层前置验真统一控制调用，避免重复启动机器人。
- 影刀任务 `finish` 且 `parameter=false`、无明确 `verify_status` 时，若 `result` 或 `exception` 明确返回官网提示“未找到符合条件结果！”，其他输出无冲突且无技术错误，即使没有官网请求 ID 也按 `NOT_FOUND` 处理。停止换机重试，提示核对许可证号和烟草证原件，不认定为假证。仅缺少请求 ID 不能推断官网查无记录。
- 仅有的候选或全部候选返回 `FAILED`、`SUSPECTED` 或 `NOT_FOUND` 时转人工复核，保存验真结果和人工复核原因，停止后续营业执照识别及一致性校验。报告中未执行的校验项标记为未执行，不生成虚假的字段差异，也不得自动驳回。
- RPA 返回 `ERROR`、超时、结果不明确或官网返回信息无法与候选号码对应时转人工复核并停止后续审核；技术故障和候选号码不确定都不能直接判定证照无效。
- 按以上规则选定唯一通过的候选后，使用其号码和对应原文证据继续原有一致性校验；真伪通过不代表两证信息一致、有效期合规或最终审核通过。
- RPA 未启用时仅在两模型同号或控制台已明确确认号码时跳过验真，异号且未确认则转人工。许可证号缺失或烟草证候选冲突时不调用 RPA，由后续完整性/证据规则进入人工复核或异常处理。
- OA 进度在验真期间显示正在进行官网验真；同一提交事件复用已有结果。已执行 RPA 后保存失败时保留任务占用，避免立即重试重复调用。
- 独立烟草证审核不设置跳过标记时，仍可执行其工作流中的官网验真节点。单证验真技术异常应进入人工复核，不能视为证照无效或自动通过。
- 同一次逻辑验真可包含多次受控派发。只选账号池中空闲且未被占用的机器人，没有空闲机器人时每 10 秒重查，不计入尝试次数。单次验真最多派发 6 次，总时限 600 秒。
- 排队 30 秒后仅对尚未开始的任务请求停止，必须查询原任务确认终态。取消或停止且无执行迹象时可换机，停止中、结果未知或已开始后被中断均不得自动重派。已完成时使用原任务结果，不因官网明确未通过而重试。
- 启动请求丢失响应时仅可用原幂等 UUID 重放。每次换机使用新的幂等 UUID，保留原任务与账号记录。迟到的机器人回调仅作为该次派发的证据，不覆盖后续审核结论。

### 证照类型

- `document_type=tobacco_license` 时通过。
- 无法确认是烟草专卖零售许可证时进入人工复核，风险等级 `HIGH`。

### 关键字段完整性

- 必须识别到 `subject_name`、`business_address`、`legal_person`、`license_no`。
- 任一关键字段缺失时进入人工复核，风险等级 `MEDIUM`。
- 有识别值但缺少对应 OCR 原文证据时，不允许自动通过，进入人工复核。

### 有效期

- `valid_to` 未识别到时，当前基础审核按长期有效处理并记录 `assumed_long_term=true`；后续接入外部核验后应重新评估。
- `valid_to` 有值但无法解析时进入人工复核，风险等级 `MEDIUM`。
- `valid_to` 小于审核日期时判定已过期，风险等级 `HIGH`，OA 自动审核直接返回 `reject`，不受普通字段差异数量阈值限制。
- `valid_to` 距审核日期 0 到 30 天内时判定临期，风险等级 `MEDIUM`。
- `valid_to` 距审核日期超过 30 天时通过。

### 来源文件可用性

- StarRocks 未查到门店烟草证附件记录时，不创建自动审核通过结果。
- StarRocks、审核结果数据库或 NAS 不可用时必须返回真实错误，不得回退到内置 demo 门店、报告或附件。
- `FILEREALPATH` 为空、本地 NAS 文件不存在、zip 无法解压或附件加密时，进入人工复核或返回来源文件准备失败。
- OA zip 内文件无扩展名时，可使用 `imagefile.IMAGEFILENAME` 或 `docimagefile.IMAGEFILENAME` 作为落盘文件名。
- `yyzz` 附件中标题或文件名明确包含“承诺函”的材料属于补充材料，不进入营业执照 OCR 候选或两证字段比对；该预过滤只用于排除明确的非证照材料，不得用文件名推断或补全证照字段。

## 输出要求

LLM 根据本 Skill 执行规则时，只输出结构化 JSON：

```json
{
  "document_type": "tobacco_license",
  "status": "REVIEWED | PENDING_MANUAL_REVIEW | FAILED",
  "risk_level": "NONE | MEDIUM | HIGH",
  "needs_manual_review": false,
  "summary": "烟草证规则校验通过",
  "manual_review_reasons": [],
  "rule_results": [
    {
      "rule_code": "TOBACCO_LICENSE_TYPE_MATCH",
      "rule_name": "烟草证类型匹配",
      "passed": true,
      "risk_level_on_failure": "HIGH",
      "message": "材料已识别为烟草专卖零售许可证",
      "details": {
        "expected": "tobacco_license",
        "actual": "tobacco_license",
        "evidence": "OCR 原文证据"
      }
    }
  ]
}
```

全部规则通过且 `needs_manual_review=false` 时，`risk_level` 必须为 `NONE`。存在字段缺失、证据不足、临期或来源文件异常时，根据规则输出 `MEDIUM` 或 `HIGH`。

## 人工复核边界

- 无法确认文件是烟草专卖零售许可证。
- 主体名称、经营场所、负责人或许可证号缺失。
- 关键字段缺少 OCR 原文证据。
- 有效期无法解析、已过期或临期。
- 来源附件缺失、加密、无法读取或无法解压。
- OCR/LLM 证据不足以支持自动通过。

## 与 Python Runtime 的关系

当前 runtime 入口为 `ai-service/app/use_cases/tobacco_license/use_case.py`，工作流为 `ai-service/app/workflows/tobacco_license/`。现有基础规则代码仍在 workflow 中；后续将 LLM/Skill 规则审核接入烟草证时，应以本 Skill 为业务规则来源。

当前来源文件准备接口为 `POST /api/v1/tobacco-license/source-files/from-starrocks`，实现位于 `ai-service/app/api/tobacco_license_sources.py`、`ai-service/app/integrations/starrocks/tobacco_license_sources.py` 和 `ai-service/app/services/tobacco_license_files.py`。
