import { useTranslation } from 'react-i18next'
import { getLocale } from '../../i18n'
import StudioDownloadLink from './StudioDownloadLink'
import { Link } from 'react-router-dom'
import { RenderJob } from './types'
import { Btn, Dialog, ProgressLine } from '../../ui'
export default function ExportHistory({ projectId, jobs, open, onClose }: { projectId: string; jobs: RenderJob[]; open: boolean; onClose: () => void }) {
  const { t } = useTranslation()
  return <Dialog open={open} onClose={onClose} title={t('导出记录')} description={t('保留每次导出的成片与草稿版本。')}
    footer={<div className="studio-actions"><Btn onClick={onClose}>{t('关闭')}</Btn></div>}>
    <div className="stitch-export-history">
    {!jobs.length && <p className="studio-muted">{t('还没有导出记录，选一条成片即可导出。')}</p>}
    {jobs.map(job => <div key={job.job_id} className="studio-history-row"><div className="stitch-history-heading"><b>{job.title}</b><span className="stitch-history-version">V{job.revision}</span></div><span className="studio-muted">{new Date(job.created_at).toLocaleString(getLocale())}</span>
      {job.status === 'completed' ? <><div className="studio-actions"><StudioDownloadLink className="ac-btn" projectId={projectId} jobId={job.job_id}/><Link className="ac-btn ac-btn--cta" to={`/project/${projectId}/publish/studio-${job.job_id}`}>{t('发布这版成片')}</Link></div>{job.result?.warnings?.map(w => <p className="studio-muted" key={w}>{t(w)}</p>)}</> : job.status === 'failed' ? <p className="studio-error">{t(job.error || '')}</p> : <><ProgressLine percent={job.percent} /><span className="studio-muted">{t(job.status === 'queued' ? '排队中' : '正在渲染')} · {job.percent}%</span></>}
    </div>)}
    </div>
  </Dialog>
}
