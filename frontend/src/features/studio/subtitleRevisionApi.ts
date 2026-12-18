import api from '../../services/api'
import { isDesktopDownload, saveLocalFile } from './nativeDownload'

export type RevisionCue = { id: number; start: number; end: number; text: string }
export type SubtitleRevision = {
  revision: string
  cues: RevisionCue[]
  edited: boolean
  source_changed: boolean
  outdated_job_ids: string[]
}

const url = (projectId: string) => `/studio/${encodeURIComponent(projectId)}/subtitle-revision`
export const subtitleRevisionApi = {
  read: (projectId: string, signal?: AbortSignal): Promise<SubtitleRevision> => api.get(url(projectId), { signal }),
  confirm: (projectId: string, revision: string, changes: Record<number, string>): Promise<SubtitleRevision> =>
    api.put(url(projectId), { revision, changes }),
  restore: (projectId: string, revision: string): Promise<SubtitleRevision> =>
    api.post(url(projectId) + '/restore', { revision }),
  async download(projectId: string, revision: string, draftId?: string) {
    const params = new URLSearchParams({ revision })
    if (draftId) params.set('draft_id', draftId)
    const path = `${url(projectId)}/srt?${params}`
    if (isDesktopDownload()) return saveLocalFile(path)
    const body = await api.get<unknown, Blob>(path, { responseType: 'blob' })
    const href = URL.createObjectURL(body)
    try {
      const link = document.createElement('a')
      link.href = href
      link.download = draftId ? 'clip-subtitles.srt' : 'project-subtitles.srt'
      document.body.append(link)
      try { link.click() } finally { link.remove() }
    } finally {
      setTimeout(() => URL.revokeObjectURL(href), 1000)
    }
  },
}
