import assert from 'node:assert/strict'
import { useTobaccoManualReview } from '../src/features/tobacco/manualReview.js'

const submitted = []
const saved = []
let refreshCount = 0
let failRefresh = false
let finishSubmit
const form = useTobaccoManualReview({
  submit: (decision, comment) => {
    submitted.push({ decision, comment })
    return new Promise((resolve, reject) => { finishSubmit = { resolve, reject } })
  },
  onSaved: (response, decision) => saved.push({ response, decision }),
  refresh: async () => {
    refreshCount++
    if (failRefresh) throw new Error('详情接口不可用')
  },
})

form.open('REJECT')
assert.equal(form.checksComplete.value, false)
assert.equal(await form.beforeClose('confirm'), false)
assert.match(form.error.value, /请先确认/)
assert.equal(submitted.length, 0)
form.checks.value.original = true
assert.equal(form.checksPartial.value, true)
form.toggleAll(true)
assert.equal(form.checksComplete.value, true)
assert.equal(form.checksPartial.value, false)
form.checks.value.fields = false
assert.equal(form.checksComplete.value, false)
assert.equal(form.checksPartial.value, true)
form.toggleAll(false)
assert.equal(form.checksPartial.value, false)
assert.deepEqual(Object.values(form.checks.value), [false, false, false])
form.toggleAll(true)
form.comment.value = '   '
assert.equal(await form.beforeClose('confirm'), false)
assert.equal(form.error.value, '请填写处理说明')

form.comment.value = ' 测试驳回 '
let pending = form.beforeClose('confirm')
assert.equal(form.loading.value, true)
assert.equal(form.error.value, '')
assert.equal(await form.beforeClose('confirm'), false)
assert.equal(await form.beforeClose('cancel'), false)
form.open('APPROVE')
form.toggleAll(false)
assert.equal(form.decision.value, 'REJECT')
assert.equal(form.checksComplete.value, true)
assert.deepEqual(submitted, [{ decision: 'REJECT', comment: '测试驳回' }])
finishSubmit.reject(new Error('当前用户没有人工审核权限'))
assert.equal(await pending, false)
assert.equal(form.loading.value, false)
assert.equal(form.error.value, '当前用户没有人工审核权限', '错误必须保留在表单状态中，不能只依赖 Toast')
assert.equal(saved.length, 0)
assert.equal(refreshCount, 0)
assert.equal(form.comment.value, ' 测试驳回 ')

pending = form.beforeClose('confirm')
const oaDenial = {
  status: 'FAILED',
  http_status: 200,
  business_accepted: false,
  response_body: { code: 'NO_PERMISSION', errMsg: {}, reqFailMsg: {} },
}
finishSubmit.resolve({ oa_callback: oaDenial })
assert.equal(await pending, true)
assert.equal(saved.length, 1)
assert.equal(saved[0].decision, 'REJECT')
assert.equal(refreshCount, 1)
assert.match(form.notice.value, /^驳回失败，需到 OA 处理；本地决定已保存/)
assert.deepEqual(form.callbackResult.value, oaDenial)
assert.equal(form.loading.value, false)

form.open('REQUEST_MORE_INFO')
assert.equal(form.error.value, '')
assert.equal(form.notice.value, '')
assert.equal(form.callbackResult.value, null)
assert.equal(form.comment.value, '')
assert.equal(form.checksComplete.value, false)
form.toggleAll(true)
assert.equal(await form.beforeClose('confirm'), false)
assert.equal(form.error.value, '请填写处理说明')

form.open('APPROVE')
form.toggleAll(true)
pending = form.beforeClose('confirm')
finishSubmit.reject(Object.assign(new Error('超时'), { code: 'REQUEST_TIMEOUT' }))
assert.equal(await pending, false)
assert.match(form.error.value, /处理结果尚未确认.*刷新报告/)

failRefresh = true
pending = form.beforeClose('confirm')
const oaAccepted = {
  status: 'SENT',
  business_accepted: true,
  http_status: 200,
  response_body: { code: 'SUCCESS' },
}
finishSubmit.resolve({ oa_callback: oaAccepted })
assert.equal(await pending, true, '已保存的处置不能因详情刷新失败被误报为提交失败')
assert.equal(saved.length, 2)
assert.match(form.notice.value, /^审批决定，本地决定已保存，OA 已接收回传.*报告刷新失败/)
assert.equal(form.error.value, '')
assert.deepEqual(form.callbackResult.value, oaAccepted, 'OA 响应必须独立保留，不受报告刷新失败影响')
assert.equal(await form.beforeClose('cancel'), true)

console.log('tobacco manual review tests passed')
