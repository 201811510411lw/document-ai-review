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

const MANUAL_OUTCOMES = {
  approved: { action: '审批', local: '人工通过', accepted: 'OA 已接收审批', icon: 'success' },
  rejected: { action: '驳回', local: '人工驳回', accepted: 'OA 已接收驳回', icon: 'cross' },
  request_more_info: { action: '补件', local: '待补件', accepted: 'OA 已接收补件', icon: 'warning-o' },
}

export function normalizedManualDecision(decision) {
  return {
    APPROVE: 'approved',
    REJECT: 'rejected',
    REQUEST_MORE_INFO: 'request_more_info',
  }[decision] || decision
}

function callbackMatchesDecision(record, decision) {
  if (record?.trigger === 'auto_review') return false
  const data = record?.request_payload?.result?.data
  const callbackDecision = data?.decision
  if (!callbackDecision) return true
  if (decision === 'request_more_info') {
    return callbackDecision === 'manual_review'
      || (callbackDecision === 'exception' && (
        data.review_decision === 'manual_review'
        || data.error?.code === 'REVIEW_REQUIRES_MANUAL_REVIEW'
      ))
  }
  return callbackDecision === {
    approved: 'pass', rejected: 'reject',
  }[decision]
}

export function manualOutcomeMeta(report, callbackOverride) {
  if (!hasCompletedManualDecision(report)) return null
  const decision = normalizedManualDecision(manualDecision(report))
  const outcome = MANUAL_OUTCOMES[decision]
  if (!outcome) return null
  if (!report?.oa?.requestid && !callbackOverride) {
    return { label: outcome.local, tone: decision === 'approved' ? 'passed' : decision === 'rejected' ? 'failed' : 'pending', icon: outcome.icon, hint: '' }
  }

  const records = report?.oa_callback
    ? [report.oa_callback, ...callbackRecords(report)]
    : callbackRecords(report)
  const latestManualRecord = records.find((item) => item?.trigger !== 'auto_review')
  const record = callbackOverride === undefined
    ? (callbackMatchesDecision(latestManualRecord, decision) ? latestManualRecord : null)
    : callbackOverride
  if (record && (isOaPermissionDenied(record) || record.status === 'FAILED' || record.business_accepted === false)) {
    return {
      label: `${outcome.action}失败`, tone: 'failed', icon: 'cross',
      hint: `${outcome.action}失败，需到 OA 处理；本地人工决定已保存`,
    }
  }
  if (record?.business_accepted === true && record.status !== 'PENDING') {
    return {
      label: outcome.accepted, tone: decision === 'rejected' ? 'failed' : 'passed', icon: outcome.icon,
      hint: `本地人工决定已保存，OA 已接收${outcome.action}回传；请在 OA 核对节点处理结果`,
    }
  }
  return {
    label: `${outcome.action}待确认`, tone: 'pending', icon: 'warning-o',
    hint: `本地人工决定已保存，OA ${outcome.action}回传尚未确认，请到 OA 核对`,
  }
}

export function canRetryCallback(report) {
  if (!report?.oa?.requestid || report?.processing_status === 'processing') return false
  if (normalizedManualDecision(report?.manual_review?.action || report?.manual_review?.decision)) return false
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
  const action = {
    '已人工通过': '审批决定',
    '已驳回': '驳回决定',
    '已要求补件': '补件决定',
    'OA 回调已重新发送': 'OA 回调重试',
  }[baseMessage] || baseMessage
  const saved = action === 'OA 回调重试' ? '回调结果已保存' : '本地决定已保存'
  const failure = action === 'OA 回调重试' ? 'OA 回调重试失败' : `${action.replace('决定', '')}失败`
  if (!callback) {
    return `${action}，${saved}，OA 回传状态未知，需到 OA 核对`
  }
  if (isOaPermissionDenied(callback)) {
    return `${failure}，需到 OA 处理；${saved}。OA 回传失败（NO_PERMISSION），请检查接口账号及当前节点的操作权限`
  }
  if (callback.status === 'PENDING') {
    return `${action}，${saved}，OA 回传处理中`
  }
  if (callback?.status === 'FAILED' || callback?.business_accepted === false) {
    return `${failure}，需到 OA 处理；${saved}。OA 回传失败`
  }
  if (callback?.business_accepted === true) {
    return `${action}，${saved}，OA 已接收回传，请在 OA 核对节点处理结果`
  }
  return `${action}，${saved}，HTTP 已投递，OA 尚未确认，需到 OA 核对`
}
