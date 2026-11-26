import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

import {
  resolveRpaAction,
  resolveRpaCertificateNo,
  resolveRpaPrecheckFailure,
} from '../src/features/tobacco/rpaVerification.js'


assert.equal(
  resolveRpaCertificateNo(
    { tobacco_license_no: '510100100001', tobacco_license_name: '测试烟草商行' },
    null,
  ),
  '510100100001',
)
assert.equal(
  resolveRpaCertificateNo(
    { tobacco_license_no: '510100100001' },
    { certificate_no: '510100100099' },
  ),
  '510100100099',
)
assert.equal(
  resolveRpaCertificateNo({ tobacco_license_name: '测试烟草商行' }, null),
  '',
)

assert.deepEqual(
  resolveRpaAction({ capability: null, status: null, certificateNo: '510100100001' }),
  { visible: true, enabled: false, reason: '正在读取官网验真能力状态' },
)
assert.deepEqual(
  resolveRpaAction({
    capability: { enabled: false, disabled_reason: 'RPA 验真功能未启用' },
    status: null,
    certificateNo: '510100100001',
  }),
  { visible: true, enabled: false, reason: 'RPA 验真功能未启用' },
)
assert.deepEqual(
  resolveRpaAction({
    capability: { enabled: true },
    status: null,
    certificateNo: '',
  }),
  { visible: true, enabled: false, reason: '缺少烟草证许可证号' },
)
assert.deepEqual(
  resolveRpaAction({
    capability: { enabled: true },
    status: null,
    certificateNo: '510100100001',
  }),
  { visible: true, enabled: true, reason: '' },
)
assert.deepEqual(
  resolveRpaAction({
    capability: { enabled: true },
    status: 'AUTHENTIC',
    certificateNo: '510100100001',
  }),
  { visible: false, enabled: false, reason: '' },
)
assert.equal(
  resolveRpaPrecheckFailure({
    oa_error: {
      code: 'SOURCE_FILE_PREPARATION_FAILED',
      message: 'OA 附件准备失败，未进入官网验真',
    },
  }),
  'OA 附件准备失败，未进入官网验真',
)
assert.equal(
  resolveRpaPrecheckFailure({
    oa_error: { code: 'SOURCE_FILE_PREPARATION_FAILED' },
    rpa_verification: { status: 'AUTHENTIC' },
  }),
  '',
)
assert.equal(
  resolveRpaPrecheckFailure(
    { oa_error: { code: 'SOURCE_FILE_PREPARATION_FAILED' } },
    { status: 'AUTHENTIC' },
  ),
  '',
)
assert.deepEqual(
  resolveRpaAction({
    capability: { enabled: true },
    status: 'FAILED',
    certificateNo: '510100100001',
  }),
  { visible: false, enabled: false, reason: '' },
)

const repoRoot = path.resolve(fileURLToPath(new URL('../..', import.meta.url)))
const apiSource = readFileSync(path.join(repoRoot, 'web-console/src/api/index.js'), 'utf8')
const rpaSource = readFileSync(
  path.join(repoRoot, 'web-console/src/features/tobacco/rpaVerification.js'),
  'utf8',
)
const detailSource = readFileSync(
  path.join(repoRoot, 'web-console/src/views/TobaccoReportDetail.vue'),
  'utf8',
)

assert.match(
  apiSource,
  /getCapability\(\)[\s\S]*rpa-verify-capability/,
  'rpaApi should expose the backend capability endpoint',
)
assert.match(
  detailSource,
  /rpaApi\.getCapability\(\)/,
  'Tobacco report detail should load the backend RPA capability',
)
assert.doesNotMatch(
  detailSource,
  /rpaApi\.triggerVerify/,
  'Tobacco report detail must not expose a manual re-verification entry; RPA runs once from the backend',
)
assert.match(
  detailSource,
  /if \(error\.status !== 404\)[\s\S]*showToast\(error\.message \|\| '加载核对报告失败'\)/,
  'Tobacco report detail should not show a Toast when its empty state handles a missing report',
)
assert.match(
  detailSource,
  /rpaStatus === 'FAILED'[\s\S]*官网验真未通过/,
  'Tobacco report detail should distinguish verification failure from execution error',
)
assert.match(
  detailSource,
  /rpaStatus === 'ERROR'[\s\S]*验真未完成或执行异常/,
  'Tobacco report detail should describe missing results as an execution error',
)
assert.match(
  detailSource,
  /v-else-if="rpaPrecheckFailure"[\s\S]*\{\{ rpaPrecheckFailure \}\}/,
  'Tobacco report detail should explain that source preparation blocked RPA',
)
assert.match(
  rpaSource,
  /SOURCE_FILE_PREPARATION_FAILED[\s\S]*OA 附件准备失败，未进入官网验真/,
  'RPA precheck failure should use an explicit source preparation message',
)
assert.match(
  detailSource,
  /imageUrl: rpaScreenshotUrl/,
  'Tobacco report detail should offer the RPA screenshot as a selectable evidence pane',
)
assert.doesNotMatch(
  detailSource,
  /rpa-screenshot__image/,
  'Tobacco report detail should not render a duplicate inline RPA screenshot',
)
