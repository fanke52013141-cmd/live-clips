import { useEffect, useState, type ComponentType } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Alert, Button, Space, Spin } from 'antd'
import { studioApi, type StudioProject } from '../services/studioApi'

export type StudioStage = 'review' | 'transcript' | 'render' | 'compliance'
export function studioPath(stage: StudioStage, id?: string) {
  return `/studio/${stage}${id ? '/' + encodeURIComponent(id) : ''}`
}

export interface StudioPageProps {
  pid: string
  projects: StudioProject[]
  refreshProjects: () => void
}

// The URL owns project identity, including on Back and reload. Mount a fresh page for
// each id, so old media, form estimates and late reads cannot be shown on another project.
export function StudioProjectRoute({ page: Page, stage }: { page: ComponentType<StudioPageProps>; stage: StudioStage }) {
  const { id = '' } = useParams()
  return <Scope key={id} pid={id} stage={stage} page={Page} />
}
function Scope({ pid, page: Page, stage }: { pid: string; page: ComponentType<StudioPageProps>; stage: StudioStage }) {
  const [projects, setProjects] = useState<StudioProject[] | null>(null)
  const [error, setError] = useState(false)
  const [reload, setReload] = useState(0)
  useEffect(() => {
    let active = true
    setError(false)
    studioApi.projects().then((ps) => { if (active) setProjects(ps) })
      .catch(() => { if (active) setError(true) })
    return () => { active = false }
  }, [reload])
  if (error) return <div className="stitch-route-notice"><Alert type="error" message="无法读取 SliceStudio 项目，请确认本地服务已启动。"
    action={<Button onClick={() => setReload((n) => n + 1)}>重试</Button>} /></div>
  if (!projects) return <Spin style={{ margin: 40 }} />
  if (pid && !projects.some((p) => p.id === pid)) return <div className="stitch-route-notice"><Alert type="warning" message="在 SliceStudio 中找不到这个项目"
    description="两个工作台的项目编号不通用。请选择已有的审核项目，或在候选审核台导入原片。"
    action={<Link to={studioPath(stage === 'transcript' ? 'review' : stage)}>选择项目</Link>} /></div>
  return <Page pid={pid} projects={projects} refreshProjects={() => setReload((n) => n + 1)} />
}

export function StudioStageLinks({ pid, current }: { pid: string; current: StudioStage }) {
  if (!pid) return null
  const stages: Array<[StudioStage, string]> = [
    ['review', '返回审核台'], ['transcript', '逐字稿'], ['render', '渲染审阅'], ['compliance', '合规发布'],
  ]
  return <Space wrap className="stitch-stage-links">{stages.filter(([s]) => s !== current).map(([s, label]) => (
    <Link key={s} to={studioPath(s, pid)} >{label}</Link>
  ))}</Space>
}
