const ACTIONS = {
  APPROVE: {
    title: '确认人工通过',
    placeholder: '可填写人工核对依据',
    success: '已人工通过',
    commentRequired: false,
  },
  REJECT: {
    title: '确认驳回',
    placeholder: '请填写驳回原因',
    success: '已驳回',
    commentRequired: true,
  },
  REQUEST_MORE_INFO: {
    title: '确认要求补件',
    placeholder: '请填写需要补充的材料',
    success: '已要求补件',
    commentRequired: true,
  },
}

export function manualActionConfig(decision) {
  return ACTIONS[decision] || ACTIONS.APPROVE
}

export function callbackRecords(report) {
  const history = Array.isArray(report?.oa_callback_history)
    ? report.oa_callback_history.filter(Boolean)
    : []
  if (history.length) return [...history].reverse()
  return report?.oa_callback ? [{ ...report.oa_callback, legacy: true }] : []
}

export function manualDecision(report) {
  const decision = report?.manual_review?.decision
  if (decision) return decision
  return report?.manual_review_decision || null
}

export function hasCompletedManualDecision(report) {
  const status = String(report?.manual_review?.status || report?.manual_review_status || '').toUpperCase()
  return Boolean(manualDecision(report)) && (!status || status === 'COMPLETED')
}

export function hasManualDecision(report) {
  return hasCompletedManualDecision(report)
}

export function canRetryCallback(report) {
  if (!report?.oa?.requestid || report?.processing_status === 'processing') return false
  const latest = callbackRecords(report)[0]
  if (!latest) return false
  if (latest.status === 'FAILED' || latest.business_accepted === false) return true
  return latest.status === 'SENT'
    && latest.business_accepted !== true
}

function isOaPermissionDenied(record) {
  return String(record?.response_body?.code || '').trim().toUpperCase() === 'NO_PERMISSION'
    || record?.error === 'OA callback business response rejected payload: NO_PERMISSION'
}

export function callbackStatusMeta(record) {
  if (isOaPermissionDenied(record)) {
    return { label: 'OA 权限不足', type: 'danger' }
  }
  if (record?.status === 'FAILED' || record?.business_accepted === false) {
    return { label: '发送失败', type: 'danger' }
  }
  if (record?.status === 'PENDING') {
    return { label: '发送中', type: 'primary' }
  }
  if (record?.business_accepted === true) {
    return { label: 'OA 已接受', type: 'success' }
  }
  if (record?.status === 'SENT') {
    return { label: 'HTTP 已投递，业务未确认', type: 'warning' }
  }
  return { label: '状态未知', type: 'default' }
}

export function callbackTriggerLabel(trigger) {
  return {
    auto_review: '自动审核完成',
    manual_review: '人工处置',
    manual_retry: '手动重新回调',
    recovery: '后台恢复重试',
  }[trigger] || '历史回调'
}

export function callbackDecisionLabel(record) {
  return {
    pass: '通过',
    reject: '驳回',
    manual_review: '人工复核 / 补件',
    exception: '技术异常',
  }[record?.request_payload?.result?.data?.decision] || '-'
}

export function formatAuditJson(value) {
  if (value == null || value === '') return '-'
  if (typeof value === 'string') return value
  return JSON.stringify(value, null, 2)
}

export function callbackSuccessMessage(baseMessage, callback) {
  if (!callback) {
    return `${baseMessage}，本地已保存，OA 回传状态未知`
  }
  if (isOaPermissionDenied(callback)) {
    return `${baseMessage}，本地已保存，但 OA 回传失败（NO_PERMISSION），请检查 OA 接口账号及当前节点的操作权限`
  }
  if (callback.status === 'PENDING') {
    return `${baseMessage}，本地已保存，OA 回传处理中`
  }
  if (callback?.status === 'FAILED' || callback?.business_accepted === false) {
    return `${baseMessage}，本地已保存，但 OA 回传失败`
  }
  if (callback?.business_accepted === true) {
    return `${baseMessage}，本地已保存，OA 已接受`
  }
  return `${baseMessage}，本地已保存，HTTP 已投递，OA 尚未确认`
}
