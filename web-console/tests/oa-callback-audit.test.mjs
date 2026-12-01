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
assert.equal(callbackSuccessMessage('已人工通过', acknowledged), '已人工通过，本地已保存，OA 已接受')

const unconfirmed = { status: 'SENT', business_accepted: null }
assert.equal(callbackStatusMeta(unconfirmed).label, 'HTTP 已投递，业务未确认')
assert.match(callbackSuccessMessage('已驳回', unconfirmed), /本地已保存.*尚未确认/)
assert.match(callbackSuccessMessage('已要求补件'), /本地已保存.*状态未知/)
assert.match(callbackSuccessMessage('已要求补件', { status: 'PENDING' }), /回传处理中/)
assert.match(callbackSuccessMessage('已驳回', { status: 'FAILED' }), /本地已保存.*回传失败/)

// Older deliveries can contain an explicit OA denial despite being recorded as SENT.
for (const status of ['SENT', 'FAILED']) {
  const permissionDenied = {
    status,
    business_accepted: status === 'FAILED' ? false : null,
    response_body: { code: 'NO_PERMISSION', errMsg: {} },
  }
  assert.deepEqual(callbackStatusMeta(permissionDenied), { label: 'OA 权限不足', type: 'danger' })
  assert.match(callbackSuccessMessage('已驳回', permissionDenied), /本地已保存.*OA 回传失败.*NO_PERMISSION.*当前节点/)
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
assert.equal(canRetryCallback(manualReport), true)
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
