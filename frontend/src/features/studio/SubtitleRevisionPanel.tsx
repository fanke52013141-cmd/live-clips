import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Btn, Dialog } from '../../ui'
import { isDesktopDownload } from './nativeDownload'
import { replaceSubtitleTerm, updateSubtitleText, validSubtitleText, type SubtitleChanges } from './subtitleEdits'
import { subtitleRevisionApi, type SubtitleRevision } from './subtitleRevisionApi'
import { subtitleRevisionCopy } from './subtitleRevisionCopy'
import './subtitle-revision.css'

const PAGE = 30
function clock(seconds: number) {
  const ms = Math.round(seconds * 1000)
  const whole = Math.floor(ms / 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(Math.floor(whole / 3600))}:${pad(Math.floor(whole / 60) % 60)}:${pad(whole % 60)}.${String(ms % 1000).padStart(3, '0')}`
}

export default function SubtitleRevisionPanel({ projectId, draftId, dirtyDraft, scenes, onClose, onTrack }: {
  projectId: string
  draftId: string
  dirtyDraft: boolean
  scenes: { start: number; end: number }[]
  onClose: () => void
  onTrack: (track: SubtitleRevision) => void
}) {
  const { t, i18n } = useTranslation()
  const copy = subtitleRevisionCopy(i18n.language)
  const [track, setTrack] = useState<SubtitleRevision>()
  const [changes, setChanges] = useState<SubtitleChanges>({})
  const [version, setVersion] = useState(0)
  const [status, setStatus] = useState<'loading' | 'ready' | 'failed'>('loading')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [confirm, setConfirm] = useState<'restore' | 'discard' | 'reload' | null>(null)
  const [search, setSearch] = useState('')
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [page, setPage] = useState(0)
  const pending = Object.values(changes)
  const edited = pending.length > 0
  const invalid = pending.some(text => !validSubtitleText(text))
  const cues = track?.cues || []
  const query = search.trim().toLocaleLowerCase()
  const filtered = query ? cues.filter(cue => cue.text.toLocaleLowerCase().includes(query)) : cues
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE))
  const shownPage = Math.min(page, pageCount - 1)
  const visible = filtered.slice(shownPage * PAGE, (shownPage + 1) * PAGE)
  const clipHasCues = cues.some(cue => scenes.some(scene => cue.start < scene.end && cue.end > scene.start))
  const replacement = replaceSubtitleTerm(cues, changes, from, to)
  useEffect(() => {
    const controller = new AbortController()
    subtitleRevisionApi.read(projectId, controller.signal).then(result => {
      if (!controller.signal.aborted) { setTrack(result); setStatus('ready') }
    }).catch(() => { if (!controller.signal.aborted) setStatus('failed') })
    return () => controller.abort()
  }, [projectId, version])
  useEffect(() => {
    if (!edited) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [edited])

  const close = () => {
    if (!busy) { if (edited) setConfirm('discard'); else onClose() }
  }
  const reload = () => {
    setStatus('loading'); setError(''); setNotice(''); setConfirm(null); setChanges({}); setPage(0)
    setVersion(n => n + 1)
  }
  const save = async (restore: boolean) => {
    if (!track || busy || (!restore && (!edited || invalid))) return
    setError(''); setNotice(''); setBusy(restore ? 'restore' : 'save')
    try {
      const result = await (restore ? subtitleRevisionApi.restore(projectId, track.revision)
        : subtitleRevisionApi.confirm(projectId, track.revision, changes))
      setTrack(result); setChanges({}); setConfirm(null); setNotice(t('已保存')); onTrack(result)
    } catch {
      setConfirm(null); setError(copy.conflict)
    } finally { setBusy('') }
  }
  const download = async (clip: boolean) => {
    if (!track || edited || busy) return
    setBusy(clip ? 'clip' : 'srt'); setError(''); setNotice('')
    try {
      await subtitleRevisionApi.download(projectId, track.revision, clip ? draftId : undefined)
      if (isDesktopDownload()) setNotice(t('已保存到下载文件夹'))
    } catch { setError(t('下载失败，请稍后重试')) }
    finally { setBusy('') }
  }
  return <Dialog open onClose={close} title={copy.title} description={copy.intro}
    footer={confirm
      ? <div className="studio-actions"><Btn disabled={!!busy} onClick={() => setConfirm(null)}>{t('取消')}</Btn>
        <Btn variant="cta" loading={busy === 'restore'} onClick={() => {
          if (confirm === 'discard') onClose(); else if (confirm === 'reload') reload(); else void save(true)
        }}>{confirm === 'discard' ? t('关闭') : confirm === 'reload' ? copy.reload : copy.restore}</Btn></div>
      : <div className="studio-actions"><Btn disabled={!!busy} onClick={close}>{t('关闭')}</Btn>
        <Btn variant="cta" loading={busy === 'save'} disabled={!!busy || !edited || invalid || status !== 'ready'} onClick={() => void save(false)}>{copy.confirm}</Btn></div>}>
    {status === 'loading' && <p role="status">{t('加载中')}…</p>}
    {status === 'failed' && <div className="studio-actions"><p role="alert">{t('加载失败')}</p><Btn onClick={reload}>{t('重试')}</Btn></div>}
    {confirm && <p role="alert">{confirm === 'restore' ? copy.restoreCheck : copy.discardCheck}</p>}
    {status === 'ready' && <>
      {track?.source_changed && <p role="status">{copy.sourceChanged}</p>}
      {!cues.length && <p>{copy.noCues}</p>}
      {!!cues.length && <fieldset className="studio-subtitle-controls" disabled={!!busy || !!confirm}>
        <div className="studio-subtitle-fields">
          <input aria-label={copy.search} type="search" placeholder={copy.search} value={search} onChange={event => { setSearch(event.target.value); setPage(0) }} />
          <div className="studio-subtitle-batch">
            <input aria-label={copy.find} placeholder={copy.find} value={from} maxLength={100} onChange={event => setFrom(event.target.value)} />
            <input aria-label={copy.replace} placeholder={copy.replace} value={to} maxLength={600} onChange={event => setTo(event.target.value)} />
            <Btn size="sm" disabled={!replacement.count} onClick={() => setChanges(replacement.changes)}>{copy.replaceAll}{replacement.count ? ` · ${replacement.count}` : ''}</Btn>
          </div>
        </div>
        <div className="studio-subtitle-cues">
          {visible.map(cue => {
            const value = changes[cue.id] ?? cue.text
            return <label className="studio-subtitle-cue" key={cue.id}><span className="ac-mono">{clock(cue.start)}–{clock(cue.end)}</span>
              <textarea rows={2} value={value} aria-invalid={changes[cue.id] !== undefined && !validSubtitleText(value)}
                onChange={event => setChanges(current => updateSubtitleText(current, cue, event.target.value))} />
            </label>
          })}
          {!visible.length && <p>{copy.noMatch}</p>}
        </div>
        {pageCount > 1 && <div className="studio-actions studio-subtitle-pagination">
          <Btn size="sm" disabled={shownPage === 0} onClick={() => setPage(shownPage - 1)}>{copy.previous}</Btn>
          <span className="ac-mono">{shownPage + 1} / {pageCount}</span>
          <Btn size="sm" disabled={shownPage + 1 === pageCount} onClick={() => setPage(shownPage + 1)}>{copy.next}</Btn>
        </div>}
        {edited && <p role="status">{copy.pending}：{pending.length}</p>}
        {invalid && <p role="alert">{copy.invalid}</p>}
        <div className="studio-actions studio-subtitle-pagination">
          <Btn size="sm" disabled={edited} loading={busy === 'srt'} onClick={() => void download(false)}>{copy.projectSrt}</Btn>
          <Btn size="sm" disabled={edited || dirtyDraft || !clipHasCues} loading={busy === 'clip'} onClick={() => void download(true)}>{copy.clipSrt}</Btn>
          {(track?.edited || track?.source_changed) && <Btn size="sm" variant="text" onClick={() => setConfirm('restore')}>{copy.restore}</Btn>}
        </div>
      </fieldset>}
    </>}
    {notice && <p role="status">{notice}</p>}
    {error && <div className="studio-actions"><p role="alert">{error}</p><Btn disabled={!!busy} size="sm" onClick={() => edited ? setConfirm('reload') : reload()}>{copy.reload}</Btn></div>}
  </Dialog>
}
