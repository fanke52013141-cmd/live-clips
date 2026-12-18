import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { t } from '../../i18n'
import { Btn, Dialog, Section, fmtDuration } from '../../ui'
import { telemetryId } from '../../analytics/workflow'
import { errorText, studioApi } from './api'
import { platformLabel } from './platformLabel'
import type { Draft, OutputVariant, ReviewAction, ReviewDecision, ReviewRequest, Scene } from './types'

export const reviewDecision = (row: OutputVariant): ReviewDecision =>
  row.review_decision ?? (row.status === 'on_demand' ? 'pending' : 'adopted')
export const reviewRevision = (row: OutputVariant): number => row.review_revision ?? 1
const canRetry = (row: OutputVariant) => reviewDecision(row) === 'adopted' && row.status === 'failed'
const MAX_BATCH = 100

const labels: Record<ReviewDecision, string> = {
  pending: '待审核', adopted: '已采纳', rejected: '已拒绝', withdrawn: '已撤回',
}

function isConflict(error: unknown) {
  return typeof error === 'object' && error !== null && (error as { response?: { status?: number } }).response?.status === 409
}

export default function CandidateReviewPanel({ projectId, reviewAttemptId, variants, drafts, onPreview, onChanged }: {
  projectId: string
  reviewAttemptId: string
  variants: OutputVariant[]
  drafts: Draft[]
  onPreview: (scene: Scene) => void
  onChanged: (rows?: OutputVariant[]) => void
}) {
  useTranslation()
  const [selected, setSelected] = useState<Map<string, number>>(() => new Map())
  const [busy, setBusy] = useState<ReviewAction | null>(null)
  const [error, setError] = useState('')
  const [withdrawing, setWithdrawing] = useState<OutputVariant[] | null>(null)
  const sending = useRef(false)
  // Preserve an uncertain submission's key. Retrying a lost HTTP response must not render twice.
  const tokens = useRef(new Map<string, string>())
  const rows = variants.filter(row => row.produced_by_attempt === reviewAttemptId)
  const pending = rows.filter(row => reviewDecision(row) === 'pending')
  const selectedRow = (row: OutputVariant) => selected.get(row.id) === reviewRevision(row)
  const selectedPending = pending.filter(selectedRow)
  const adopted = rows.filter(row => reviewDecision(row) === 'adopted')
  const selectedAdopted = adopted.filter(selectedRow)
  const failures = rows.filter(canRetry)
  const selectedFailures = failures.filter(selectedRow)
  const details = new Map(drafts.map(draft => [draft.id, draft]))
  const platforms = [...new Set(rows.map(row => row.strategy_id))]

  function toggle(row: OutputVariant) {
    setSelected(previous => {
      const next = new Map(previous)
      if (next.get(row.id) === reviewRevision(row)) next.delete(row.id)
      else next.set(row.id, reviewRevision(row))
      return next
    })
  }

  function withinBatch(items: OutputVariant[]) {
    if (items.length > MAX_BATCH) {
      setError(t('单次最多处理 {{count}} 项，请取消部分选择。', { count: MAX_BATCH }))
      return false
    }
    return items.length > 0
  }

  function askToWithdraw(items: OutputVariant[]) {
    if (!sending.current && withinBatch(items)) {
      setError('')
      setWithdrawing(items)
    }
  }

  async function send(action: ReviewAction, items: OutputVariant[]) {
    if (sending.current || !withinBatch(items)) return
    const targets = items.map(row => ({ variant_id: row.id, review_revision: reviewRevision(row) }))
      .sort((a, b) => a.variant_id.localeCompare(b.variant_id))
    const signature = JSON.stringify([reviewAttemptId, action, targets])
    const key = tokens.current.get(signature) ?? `r-${telemetryId()}`
    tokens.current.set(signature, key)
    const body: ReviewRequest = { review_attempt_id: reviewAttemptId, action, idempotency_key: key, variants: targets }
    sending.current = true
    setBusy(action)
    setError('')
    try {
      const result = await studioApi.reviewCandidates(projectId, body)
      tokens.current.delete(signature)
      setSelected(previous => {
        const next = new Map(previous)
        targets.forEach(row => next.delete(row.variant_id))
        return next
      })
      setWithdrawing(null)
      onChanged(result.variants)
    } catch (issue) {
      if (isConflict(issue)) {
        tokens.current.delete(signature)
        setSelected(new Map())
        setWithdrawing(null)
        setError(t('候选状态已变化，请重新选择。'))
        onChanged()
      } else {
        setError(t(errorText(issue)))
      }
    } finally {
      sending.current = false
      setBusy(null)
    }
  }

  if (rows.length === 0) return null
  return <Section id="section-review" title={t('本轮候选审核')} count={rows.length}
    description={t('先看原片。只有你确认的版本才会开始生成。')}>
    <ul className="studio-review-platforms">
      {platforms.map(platform => {
        const queue = pending.filter(row => row.strategy_id === platform)
        return <li key={platform}>
          <b>{platformLabel(platform)}</b>
          <span className="studio-muted">{t('待审 {{pending}} · 已选 {{selected}} · 失败 {{failed}}', {
            pending: queue.length, selected: rows.filter(row => row.strategy_id === platform && selectedRow(row)).length,
            failed: failures.filter(row => row.strategy_id === platform).length,
          })}</span>
        </li>
      })}
    </ul>
    <div className="studio-actions studio-review-toolbar">
      {pending.length > 0 && <>
        <label className="studio-review-check"><input type="checkbox" checked={selectedPending.length === pending.length}
          disabled={!!busy} onChange={event => {
            const select = event.target.checked
            setSelected(previous => {
              const next = new Map(previous)
              pending.forEach(row => select ? next.set(row.id, reviewRevision(row)) : next.delete(row.id))
              return next
            })
          }} />{t('全选待审')}</label>
        <Btn variant="cta" disabled={!!busy || !selectedPending.length} onClick={() => void send('adopt', selectedPending)}>
          {t('采纳所选（{{count}}）', { count: selectedPending.length })}
        </Btn>
        <Btn disabled={!!busy || !selectedPending.length} onClick={() => void send('reject', selectedPending)}>
          {t('拒绝所选（{{count}}）', { count: selectedPending.length })}
        </Btn>
      </>}
      {adopted.length > 0 && <Btn disabled={!!busy || !selectedAdopted.length} onClick={() => askToWithdraw(selectedAdopted)}>
        {t('撤回所选（{{count}}）', { count: selectedAdopted.length })}
      </Btn>}
      {failures.length > 0 && <Btn disabled={!!busy || !selectedFailures.length} onClick={() => void send('retry', selectedFailures)}>
        {t('仅重试所选失败项（{{count}}）', { count: selectedFailures.length })}
      </Btn>}
    </div>
    {error && !withdrawing && <p role="alert" className="studio-error">{error}</p>}
    <div className="ac-grid-3 studio-result-grid">
      {rows.map(row => {
        const draft = details.get(row.draft_id)
        const label = draft?.title || platformLabel(row.strategy_id)
        const decision = reviewDecision(row)
        const failed = canRetry(row)
        return <article key={row.id} className="ac-card studio-output-card">
          <div className="ac-card-body">
            <h3 className="ac-card-title">{label}</h3>
            <p className="studio-muted">{platformLabel(row.strategy_id)} · {failed ? t('生成失败') : t(labels[decision])}</p>
            {draft?.scenes.map(scene => <div key={scene.id} className="studio-row">
              <div><span className="ac-mono">{fmtDuration(scene.start)}–{fmtDuration(scene.end)}</span>
                {scene.evidence && <p className="studio-muted">{scene.evidence}</p>}</div>
              <Btn size="sm" onClick={() => onPreview(scene)}>{t('查看原片')}</Btn>
            </div>)}
            {(decision === 'pending' || decision === 'adopted') && <label className="studio-review-check">
              <input type="checkbox" disabled={!!busy} checked={selectedRow(row)} onChange={() => toggle(row)} />
              {decision === 'pending' ? t('选择候选：{{title}}', { title: label }) : t('选择成片：{{title}}', { title: label })}
            </label>}
            <div className="studio-actions">
              {decision === 'pending' && <>
                <Btn size="sm" disabled={!!busy || !draft} onClick={() => void send('adopt', [row])}>{t('确认并生成这条')}</Btn>
                <Btn size="sm" variant="text" disabled={!!busy} onClick={() => void send('reject', [row])}>{t('拒绝候选')}</Btn>
              </>}
              {failed && <Btn size="sm" disabled={!!busy} onClick={() => void send('retry', [row])}>{t('重试这条')}</Btn>}
              {decision === 'adopted' && <Btn size="sm" variant="text" disabled={!!busy} onClick={() => askToWithdraw([row])}>{t('撤回采纳')}</Btn>}
              {(decision === 'rejected' || decision === 'withdrawn') && <Btn size="sm" disabled={!!busy || !draft} onClick={() => void send('adopt', [row])}>
                {t('重新采纳并生成')}
              </Btn>}
            </div>
          </div>
        </article>
      })}
    </div>
    <Dialog open={!!withdrawing} onClose={() => !busy && setWithdrawing(null)} title={t('撤回采纳')}
      description={t('撤回后不再提供站内下载，已下载的文件不会被删除。')}
      footer={<div className="studio-actions">
        <Btn disabled={!!busy} onClick={() => setWithdrawing(null)}>{t('取消')}</Btn>
        <Btn variant="cta" loading={busy === 'withdraw'} disabled={!!busy} onClick={() => withdrawing && void send('withdraw', withdrawing)}>{t('确认撤回')}</Btn>
      </div>}>
      {withdrawing && <ul>{withdrawing.map(row => <li key={row.id}>{details.get(row.draft_id)?.title} · {platformLabel(row.strategy_id)}</li>)}</ul>}
      {error && <p role="alert" className="studio-error">{error}</p>}
    </Dialog>
  </Section>
}
