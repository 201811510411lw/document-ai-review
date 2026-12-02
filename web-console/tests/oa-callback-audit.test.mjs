import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  callbackDecisionLabel,
  callbackRecords,
  callbackStatusMeta,
  callbackSuccessMessage,
  canRetryCallback,
  hasManualDecision,
  manualActionConfig,
  manualOutcomeMeta,
} from '../src/features/tobacco/oaCallbackAudit.js'

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')
const detailSource = fs.readFileSync(
  path.join(repoRoot, 'web-console/src/views/TobaccoReportDetail.vue'),
  'utf8',
)

assert.equal(manualActionConfig('REJECT').commentRequired, true)
assert.equal(manualActionConfig('REQUEST_MORE_INFO').commentRequired, true)
assert.equal(manualActionConfig('APPROVE').commentRequired, false)

const acknowledged = {
  status: 'SENT',
  business_accepted: true,
  request_payload: { result: { data: { decision: 'pass' } } },
}
assert.deepEqual(callbackStatusMeta(acknowledged), { label: 'OA 已接受', type: 'success' })
assert.equal(callbackDecisionLabel(acknowledged), '通过')
assert.match(callbackSuccessMessage('已人工通过', acknowledged), /^审批决定，本地决定已保存，OA 已接收回传/)

const unconfirmed = { status: 'SENT', business_accepted: null }
assert.equal(callbackStatusMeta(unconfirmed).label, 'HTTP 已投递，业务未确认')
assert.match(callbackSuccessMessage('已驳回', unconfirmed), /本地决定已保存.*尚未确认/)
assert.match(callbackSuccessMessage('已要求补件'), /本地决定已保存.*状态未知/)
assert.match(callbackSuccessMessage('已要求补件', { status: 'PENDING' }), /回传处理中/)
assert.match(callbackSuccessMessage('已驳回', { status: 'FAILED' }), /^驳回失败，需到 OA 处理；本地决定已保存/)
assert.match(callbackSuccessMessage('已人工通过', { status: 'FAILED' }), /^审批失败，需到 OA 处理；本地决定已保存/)
assert.match(callbackSuccessMessage('OA 回调已重新发送', { status: 'FAILED' }), /^OA 回调重试失败，需到 OA 处理/)

// Older deliveries can contain an explicit OA denial despite being recorded as SENT.
for (const status of ['SENT', 'FAILED']) {
  const permissionDenied = {
    status,
    business_accepted: status === 'FAILED' ? false : null,
    response_body: { code: 'NO_PERMISSION', errMsg: {} },
  }
  assert.deepEqual(callbackStatusMeta(permissionDenied), { label: 'OA 权限不足', type: 'danger' })
  assert.match(callbackSuccessMessage('已驳回', permissionDenied), /^驳回失败，需到 OA 处理；本地决定已保存.*NO_PERMISSION.*当前节点/)
}
const longDenial = {
  status: 'FAILED',
  business_accepted: false,
  error: 'OA callback business response rejected payload: NO_PERMISSION',
  response_body: '{"code":"NO_PERMISSION","errMsg":"truncated...',
}
assert.equal(callbackStatusMeta(longDenial).label, 'OA 权限不足')
assert.match(callbackSuccessMessage('已驳回', longDenial), /NO_PERMISSION/)

const manualReport = {
  processing_status: 'failed',
  manual_review: { status: 'COMPLETED', decision: 'rejected' },
  oa: { requestid: 'req-1' },
  oa_callback_history: [{ status: 'SENT', business_accepted: null }],
}
assert.equal(hasManualDecision(manualReport), true)
assert.equal(canRetryCallback(manualReport), false)
assert.equal(canRetryCallback({
  ...manualReport,
  manual_review: { status: 'PENDING', decision: null },
}), true)
assert.equal(canRetryCallback({
  ...manualReport,
  oa_callback_history: [{ status: 'FAILED', business_accepted: false }],
  manual_review: { status: 'PENDING', decision: null },
}), true)
assert.equal(canRetryCallback({
  ...manualReport,
  oa_callback_history: [{ status: 'SENT', business_accepted: true }],
}), false)

const decidedReport = (decision, callbacks, oa = { requestid: 'req-1' }) => ({
  manual_review: { status: 'COMPLETED', decision },
  oa,
  oa_callback_history: callbacks,
})
const oldAutoSuccess = { ...acknowledged, trigger: 'auto_review' }
const rejectedCallback = { ...longDenial, trigger: 'manual_review' }
const deniedReport = decidedReport('rejected', [oldAutoSuccess, rejectedCallback])
assert.deepEqual(manualOutcomeMeta(deniedReport), {
  label: '驳回失败', tone: 'failed', icon: 'cross',
  hint: '驳回失败，需到 OA 处理；本地人工决定已保存',
})
assert.equal(manualOutcomeMeta(decidedReport('APPROVE', [{ status: 'FAILED', business_accepted: false }])).label, '审批失败')
assert.equal(manualOutcomeMeta(decidedReport('request_more_info', [{ status: 'FAILED' }])).label, '补件失败')
const moreInfoPayload = { result: { data: { decision: 'exception', review_decision: 'manual_review', error: { code: 'REVIEW_REQUIRES_MANUAL_REVIEW' } } } }
assert.equal(manualOutcomeMeta(decidedReport('request_more_info', [{ status: 'FAILED', trigger: 'manual_review', request_payload: moreInfoPayload }])).label, '补件失败')
assert.equal(manualOutcomeMeta(decidedReport('request_more_info', [{ status: 'SENT', business_accepted: true, trigger: 'manual_review', request_payload: moreInfoPayload }])).label, 'OA 已接收补件')
assert.equal(manualOutcomeMeta(decidedReport('rejected', [oldAutoSuccess])).label, '驳回待确认')
assert.equal(manualOutcomeMeta(decidedReport('approved', [{ status: 'PENDING' }])).label, '审批待确认')
assert.equal(manualOutcomeMeta(decidedReport('approved', [{ status: 'PENDING', business_accepted: true }])).label, '审批待确认')
assert.equal(manualOutcomeMeta(decidedReport('request_more_info', [{ status: 'SENT', business_accepted: null }])).label, '补件待确认')
const acceptedMeta = manualOutcomeMeta(decidedReport('approved', [{ ...acknowledged, trigger: 'manual_review' }]))
assert.equal(acceptedMeta.label, 'OA 已接收审批')
assert.match(acceptedMeta.hint, /OA 已接收.*请在 OA 核对节点处理结果/)
assert.equal(manualOutcomeMeta(decidedReport('rejected', [oldAutoSuccess]), rejectedCallback).label, '驳回失败')
assert.equal(manualOutcomeMeta(decidedReport('rejected', [oldAutoSuccess]), null).label, '驳回待确认')
assert.equal(manualOutcomeMeta(decidedReport('rejected', [{ status: 'SENT', business_accepted: true, trigger: 'manual_review' }, { status: 'PENDING', trigger: 'manual_retry' }])).label, '驳回待确认')
assert.equal(manualOutcomeMeta({ ...decidedReport('rejected', [oldAutoSuccess]), oa_callback: rejectedCallback }).label, '驳回失败')
assert.equal(manualOutcomeMeta(decidedReport('rejected', [], null)).label, '人工驳回')
assert.equal(manualOutcomeMeta(decidedReport('approved', [], null)).label, '人工通过')
assert.equal(manualOutcomeMeta({ manual_review: { status: 'PENDING', decision: 'rejected' } }), null)

const legacy = callbackRecords({ oa_callback: { status: 'SENT' } })
assert.equal(legacy[0].legacy, true)
assert.deepEqual(
  callbackRecords({ oa_callback_history: [{ updated_at: 'old' }, { updated_at: 'new' }] }),
  [{ updated_at: 'new' }, { updated_at: 'old' }],
)

assert.match(detailSource, /OA 回调记录/)
assert.match(detailSource, />重试 OA 回传<\/van-button>/)
assert.doesNotMatch(detailSource, /manual-actions[\s\S]*重试 OA 回传/)
assert.match(detailSource, /request_payload/)
assert.match(detailSource, /response_body/)
assert.match(detailSource, /van-dialog/)

console.log('oa callback audit tests passed')
