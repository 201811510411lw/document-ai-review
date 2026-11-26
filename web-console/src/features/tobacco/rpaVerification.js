export function resolveRpaCertificateNo(report, verification) {
  return verification?.certificate_no || report?.tobacco_license_no || ''
}

export function resolveRpaPrecheckFailure(report, verification = null) {
  if (verification?.status || report?.rpa_verification?.status) return ''
  if (report?.oa_error?.code !== 'SOURCE_FILE_PREPARATION_FAILED') return ''
  return report.oa_error.message || 'OA 附件准备失败，未进入官网验真'
}

export function resolveRpaAction({ capability, status, certificateNo }) {
  const visible = !status || status === 'ERROR'
  if (!visible) {
    return { visible: false, enabled: false, reason: '' }
  }
  if (!capability) {
    return { visible: true, enabled: false, reason: '正在读取官网验真能力状态' }
  }
  if (!capability.enabled) {
    return {
      visible: true,
      enabled: false,
      reason: capability.disabled_reason || 'RPA 验真功能未启用',
    }
  }
  if (!certificateNo) {
    return { visible: true, enabled: false, reason: '缺少烟草证许可证号' }
  }
  return { visible: true, enabled: true, reason: '' }
}
