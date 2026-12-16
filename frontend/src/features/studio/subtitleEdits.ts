import type { RevisionCue } from './subtitleRevisionApi'
import type { RenderJob } from './types'

export type SubtitleChanges = Record<number, string>

export function updateSubtitleText(changes: SubtitleChanges, cue: RevisionCue, text: string): SubtitleChanges {
  const next = { ...changes }
  if (cue.text === text) delete next[cue.id]
  else next[cue.id] = text
  return next
}

/** Replace literally in the current draft, including cues not on the visible page. */
export function replaceSubtitleTerm(
  cues: RevisionCue[], changes: SubtitleChanges, from: string, to: string,
): { changes: SubtitleChanges; count: number } {
  if (!from.trim() || from === to) return { changes, count: 0 }
  const next = { ...changes }
  let count = 0
  for (const cue of cues) {
    const before = changes[cue.id] ?? cue.text
    const after = before.split(from).join(to)
    if (before === after) continue
    count++
    if (after === cue.text) delete next[cue.id]
    else next[cue.id] = after
  }
  return { changes: next, count }
}

export function validSubtitleText(text: string): boolean {
  return !!text.trim() && Array.from(text).length <= 600
}

/** A stale platform binding must be regenerated, even if another historic job is valid again. */
export function subtitleExportState(jobs: RenderJob[], outdatedIds: string[], platformJobId?: string) {
  const ids = new Set(outdatedIds)
  const stale = (job: RenderJob) => !!job.subtitle_outdated || ids.has(job.job_id)
  const stalePlatform = jobs.some(job => job.job_id === platformJobId && stale(job))
  return {
    stale,
    stalePlatform,
    eligible: jobs.filter(job => !stale(job) && !(stalePlatform && job.status === 'completed')),
  }
}
