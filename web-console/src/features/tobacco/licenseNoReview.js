export function resolveLicenseNoReview(report) {
  return report?.license_no_review && typeof report.license_no_review === 'object'
    ? report.license_no_review
    : null
}

export function licenseNoReviewModels(review) {
  if (!review || typeof review !== 'object') return []
  const main = review.main
  const reviewer = review.reviewer
  return [
    modelRow(main, review.main_model, '主模型'),
    modelRow(reviewer, review.review_model, '复核模型'),
  ].filter(Boolean)
}

export function licenseNoReviewAttempts(review) {
  if (!review || !Array.isArray(review.rpa_attempts)) return []
  return review.rpa_attempts.map((attempt, index) => ({
    ...attempt,
    key: `attempt-${index}-${attempt.candidate_license_no || 'unknown'}`,
    candidate_license_no: attempt.candidate_license_no || '—',
    verified_license_no: attempt.verified_license_no || '—',
    status: attempt.status || '—',
  }))
}

function modelRow(value, model, role) {
  if (value == null) return null
  const fields = typeof value === 'string' ? { license_no: value } : (value || {})
  const metadata = fields.metadata || {}
  return {
    model: model || '—',
    role,
    license_no: fields.license_no || '—',
    evidence: fields.license_no_evidence || '—',
    metadata,
  }
}

export function safeLicenseReviewUrl(value) {
  const url = String(value || '').trim()
  if (/^https?:\/\//i.test(url)) return url
  if (/^data:image\/(?:png|jpeg|jpg);base64,[a-z0-9+/=]+$/i.test(url)) return url
  return ''
}
