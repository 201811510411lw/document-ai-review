import assert from 'node:assert/strict'
import {
  licenseNoReviewAttempts,
  licenseNoReviewModels,
  resolveLicenseNoReview,
  safeLicenseReviewUrl,
} from '../src/features/tobacco/licenseNoReview.js'

const review = {
  main_model: 'qwen3.8-max',
  review_model: 'qwen3.5-ocr',
  main: {
    license_no: '443037139280',
    license_no_evidence: '许可证号：443037139280',
    metadata: { model: 'qwen3.8-max', attempts: 2 },
  },
  reviewer: {
    license_no: '440307139280',
    license_no_evidence: '许可证号：440307139280',
    metadata: { model: 'qwen3.5-ocr', selected_page: 1 },
  },
  rpa_attempts: [
    { task_id: 'rpa-1', candidate_license_no: '443037139280', status: 'NOT_FOUND' },
    { task_id: 'rpa-2', candidate_license_no: '440307139280', status: 'AUTHENTIC', verified_license_no: '440307139280' },
  ],
}

assert.equal(resolveLicenseNoReview({ license_no_review: review }), review)
assert.equal(resolveLicenseNoReview({ comparison: { license_no_review: review } }), null)
assert.equal(resolveLicenseNoReview({}), null)

assert.deepEqual(licenseNoReviewModels(review), [
  {
    model: 'qwen3.8-max', role: '主模型', license_no: '443037139280',
    evidence: '许可证号：443037139280', metadata: { model: 'qwen3.8-max', attempts: 2 },
  },
  {
    model: 'qwen3.5-ocr', role: '复核模型', license_no: '440307139280',
    evidence: '许可证号：440307139280', metadata: { model: 'qwen3.5-ocr', selected_page: 1 },
  },
])
assert.deepEqual(licenseNoReviewAttempts(review).map((attempt) => ({
  key: attempt.key,
  candidate_license_no: attempt.candidate_license_no,
  verified_license_no: attempt.verified_license_no,
  status: attempt.status,
})), [
  { key: 'attempt-0-443037139280', candidate_license_no: '443037139280', verified_license_no: '—', status: 'NOT_FOUND' },
  { key: 'attempt-1-440307139280', candidate_license_no: '440307139280', verified_license_no: '440307139280', status: 'AUTHENTIC' },
])

assert.equal(safeLicenseReviewUrl('https://example.test/rpa.png'), 'https://example.test/rpa.png')
assert.equal(safeLicenseReviewUrl('data:image/png;base64,AAAA'), 'data:image/png;base64,AAAA')
assert.equal(safeLicenseReviewUrl('javascript:alert(1)'), '')
assert.equal(safeLicenseReviewUrl('data:text/html;base64,AAAA'), '')

console.log('license-no-review tests passed')
