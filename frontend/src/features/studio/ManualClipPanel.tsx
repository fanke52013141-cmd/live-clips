import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { t } from '../../i18n'
import api from '../../services/api'
import { Btn, Dialog, ProgressLine, fmtDuration } from '../../ui'
import { errorText, studioApi } from './api'

type Props = { projectId?: string; onCreated?: (projectId: string, draftId: string) => void }
type Receipt = { project_id: string; draft_id: string }
const seconds = (value: number) => String(Math.round(value * 1000) / 1000)

function timingError(start: number, end: number, duration?: number) {
  if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end - start < .1 - 1e-9) {
    return t('镜头起止无效，每段至少 0.1 秒')
  }
  if (duration !== undefined && end > duration + .001) return t('镜头终点超出原视频时长')
  if (end - start > 1800) return t('单条成片不能超过 30 分钟')
  return ''
}

export default function ManualClipPanel(props: Props) {
  useTranslation()
  const [open, setOpen] = useState(false)
  return <>
    <Btn onClick={() => setOpen(true)}>{props.projectId ? t('手动选段') : t('本地手剪 · 无需模型')}</Btn>
    {open && <CutDialog key={props.projectId ?? 'upload'} {...props} onClose={() => setOpen(false)} />}
  </>
}

function CutDialog({ projectId, onCreated, onClose }: Props & { onClose: () => void }) {
  useTranslation()
  const navigate = useNavigate()
  const [file, setFile] = useState<File>()
  const [url, setUrl] = useState('')
  const [title, setTitle] = useState('')
  const [start, setStart] = useState('0')
  const [end, setEnd] = useState('')
  const [duration, setDuration] = useState<number>()
  const [previewFailed, setPreviewFailed] = useState(false)
  const [error, setError] = useState('')
  const [progress, setProgress] = useState<number>()
  const player = useRef<HTMLVideoElement>(null)
  const request = useRef<AbortController>()
  const previewing = useRef(false)
  const lastAttempt = useRef<{ signature: string; key: string }>()
  const source = projectId ? studioApi.source(projectId) : url
  const from = start.trim() ? Number(start) : NaN
  const to = end.trim() ? Number(end) : NaN
  const invalid = timingError(from, to, duration)
  const busy = progress !== undefined

  useEffect(() => {
    if (!file) return
    const objectUrl = URL.createObjectURL(file)
    setUrl(objectUrl)
    return () => URL.revokeObjectURL(objectUrl)
  }, [file])
  useEffect(() => () => request.current?.abort(), [])

  const chooseFile = (next?: File) => {
    if (!next || next === file) return
    setPreviewFailed(false)
    setUrl('')
    setDuration(undefined)
    setStart('0')
    setEnd('')
    setTitle('')
    lastAttempt.current = undefined
    previewing.current = false
    if (!next.size || !/\.(mp4|mov|mkv|webm|avi)$/i.test(next.name)) {
      setFile(undefined)
      setError(t('请选择非空的 MP4、MOV、MKV、WebM 或 AVI 视频'))
      return
    }
    setError('')
    setFile(next)
    setTitle(next.name.replace(/\.[^.]+$/, '').slice(0, 200))
  }

  const updatePoint = (point: 'start' | 'end', value: string) => {
    previewing.current = false
    setError('')
    if (point === 'start') setStart(value)
    else setEnd(value)
  }

  const preview = async () => {
    const el = player.current
    if (!el || invalid || busy) return
    previewing.current = true
    try {
      el.currentTime = from
      await el.play()
    } catch {
      previewing.current = false
      setPreviewFailed(true)
    }
  }

  const submit = async () => {
    if (request.current || invalid || (!projectId && !file)) return
    const controller = new AbortController()
    request.current = controller
    player.current?.pause()
    setError('')
    setProgress(0)
    // Reuse the key on a lost-response retry. A new choice is a new edit.
    const signature = JSON.stringify([from, to, title.trim()])
    if (lastAttempt.current?.signature !== signature) {
      const key = globalThis.crypto?.randomUUID?.() ?? `cut-${Date.now()}-${Math.random().toString(36).slice(2)}`
      lastAttempt.current = { signature, key }
    }
    const values = { start: from, end: to, title: title.trim(), idempotency_key: lastAttempt.current.key }
    const options = { signal: controller.signal, retry: false }
    try {
      let receipt: Receipt
      if (projectId) {
        receipt = await api.post(`/studio/${projectId}/manual/drafts`, values, options)
      } else {
        const form = new FormData()
        form.append('video', file!)
        for (const [key, value] of Object.entries(values)) form.append(key, String(value))
        receipt = await api.post('/studio/manual/import', form, {
          ...options, headers: { 'Content-Type': 'multipart/form-data' }, timeout: 15 * 60 * 1000,
          onUploadProgress: event => {
            if (!controller.signal.aborted && event.total) setProgress(Math.round(100 * event.loaded / event.total))
          },
        })
      }
      if (controller.signal.aborted) return
      onClose()
      if (onCreated) onCreated(receipt.project_id, receipt.draft_id)
      else navigate(`/project/${receipt.project_id}/studio/${receipt.draft_id}`)
    } catch (reason) {
      if (!controller.signal.aborted) setError(t(errorText(reason)))
    } finally {
      request.current = undefined
      if (!controller.signal.aborted) setProgress(undefined)
    }
  }

  return <Dialog open title={t('手动选段')} onClose={() => { if (!busy) onClose() }}
    description={t('直接从原视频截取一段，不转写、不调用模型。静音视频也能剪。')}
    footer={<div className="studio-actions">
      <Btn disabled={busy} onClick={onClose}>{t('取消')}</Btn>
      <Btn variant="cta" loading={busy} disabled={!!invalid || !(projectId || file)} onClick={submit}>
        {t('创建草稿并编辑')}
      </Btn>
    </div>}>
    <fieldset className="studio-fieldset" disabled={busy}>
      {!projectId && <label className={file ? 'studio-field' : 'studio-file'}>
        {t('请选择视频文件')}
        <input type="file" accept=".mp4,.mov,.mkv,.webm,.avi" onChange={e => chooseFile(e.target.files?.[0])} />
      </label>}
      {source && <>
        <video key={source} ref={player} controls playsInline preload="metadata" className="studio-source-video"
          style={{ maxHeight: '26vh' }} src={source}
          onLoadedMetadata={event => {
            const length = event.currentTarget.duration
            if (Number.isFinite(length) && length > 0) {
              setDuration(length)
              setEnd(previous => previous || seconds(Math.min(30, length)))
            } else setPreviewFailed(true)
          }}
          onTimeUpdate={event => {
            const el = event.currentTarget
            if (previewing.current && el.currentTime >= to) {
              previewing.current = false
              el.pause()
            }
          }}
          onPause={() => { previewing.current = false }}
          onError={() => setPreviewFailed(true)} />
        {previewFailed && <p className="studio-muted" role="status">{t('当前格式无法预览，仍可输入秒数，由本机校验原视频。')}</p>}
        <div className="studio-row">
          {(['start', 'end'] as const).map(point => <div key={point} style={{ flex: '1 1 125px', minWidth: 0 }}>
            <label className="studio-field">
              {point === 'start' ? t('入点（秒）') : t('出点（秒）')}
              <input type="number" min={0} max={duration} step="0.1" value={point === 'start' ? start : end}
                onChange={e => updatePoint(point, e.target.value)} />
            </label>
            <Btn size="sm" disabled={previewFailed || !duration} onClick={() => {
              if (player.current) updatePoint(point, seconds(player.current.currentTime))
            }}>{point === 'start' ? t('当前位置设为入点') : t('当前位置设为出点')}</Btn>
          </div>)}
        </div>
        <label className="studio-field">{t('标题')}
          <input maxLength={200} value={title} placeholder={t('手剪草稿')}
            onChange={e => { setError(''); setTitle(e.target.value) }} />
        </label>
        <div className="studio-row">
          <span className="studio-muted">
            {duration !== undefined && t('原素材 {{duration}}', { duration: fmtDuration(duration) })}
            {!invalid && ` · ${t('已选 {{duration}} 秒', { duration: seconds(to - from) })}`}
          </span>
          <Btn size="sm" disabled={!!invalid || previewFailed || !duration} onClick={preview}>{t('预览选段')}</Btn>
        </div>
        {invalid && (end !== '' || duration !== undefined) && <p role="alert" className="studio-error">{invalid}</p>}
      </>}
    </fieldset>
    {busy && <ProgressLine percent={progress} busy={!!projectId || progress === 100} />}
    {error && <p role="alert" className="studio-error">{error}</p>}
  </Dialog>
}
