import { computed, ref } from 'vue'
import { callbackSuccessMessage, manualActionConfig } from './oaCallbackAudit.js'

export const reviewCheckItems = [
  { key: 'original', label: '已核对上传的证照原件' },
  { key: 'rpa', label: '已核对官网验真结果或截图' },
  { key: 'fields', label: '已核对字段差异与规则说明' },
]

export function useTobaccoManualReview({ submit, onSaved, refresh }) {
  const visible = ref(false)
  const loading = ref(false)
  const decision = ref('APPROVE')
  const comment = ref('')
  const checks = ref({})
  const error = ref('')
  const notice = ref('')
  const callbackResult = ref(null)
  const config = computed(() => manualActionConfig(decision.value))
  const checksComplete = computed(() => reviewCheckItems.every((item) => checks.value[item.key]))
  const checksPartial = computed(() => !checksComplete.value && reviewCheckItems.some((item) => checks.value[item.key]))

  function toggleAll(checked) {
    if (loading.value) return
    checks.value = Object.fromEntries(reviewCheckItems.map((item) => [item.key, checked]))
  }

  function open(action) {
    if (loading.value) return
    decision.value = action
    comment.value = ''
    toggleAll(false)
    error.value = ''
    notice.value = ''
    callbackResult.value = null
    visible.value = true
  }

  async function beforeClose(action) {
    if (loading.value) return false
    if (action !== 'confirm') return true
    error.value = ''
    if (!checksComplete.value) {
      error.value = '请先确认原件、官网验真和字段差异均已核对'
      return false
    }
    if (config.value.commentRequired && !comment.value.trim()) {
      error.value = '请填写处理说明'
      return false
    }
    loading.value = true
    try {
      let response
      try {
        response = await submit(decision.value, comment.value.trim())
      } catch (cause) {
        error.value = cause.code === 'REQUEST_TIMEOUT'
          ? '请求超时，处理结果尚未确认，请刷新报告核对后再操作'
          : cause.message || '人工复核提交失败，请重试'
        return false
      }
      callbackResult.value = response.oa_callback || null
      onSaved(response, decision.value)
      notice.value = callbackSuccessMessage(config.value.success, response.oa_callback)
      try {
        await refresh()
      } catch {
        notice.value += '；报告刷新失败，请刷新页面核对'
      }
      return true
    } finally {
      loading.value = false
    }
  }

  return { visible, loading, decision, comment, checks, error, notice, callbackResult, config, checksComplete, checksPartial, toggleAll, open, beforeClose }
}
