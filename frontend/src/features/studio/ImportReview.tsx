import { useTranslation } from 'react-i18next'
import { t } from '../../i18n'
import { useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { Btn } from '../../ui'
import PipelineSteps from '../../ui/PipelineSteps'
import { useWorkspace } from './useWorkspace'
import { studioApi, errorText } from './api'
import PlanSummary from './PlanSummary'
import { sourceFailure } from './importReadiness'
import { browserCookieRecovery, stageBrowserCookieRecovery } from './browserCookieRecovery'
import { analysisFailureText } from './failureAction'
import './studio.css'

export default function ImportReview() {
  useTranslation()
  const { id } = useParams()
  const navigate = useNavigate()
  const { workspace, error, loaded, refresh } = useWorkspace(id)
  const [actionError,setActionError]=useState('')
  const [busy,setBusy]=useState(false)
  // The project retains its import options even if the first screening failed before creating a plan.
  const retry=async()=>{if(!id)return;setBusy(true);setActionError('');try{await studioApi.retry(id,{retry_kind:'same'});refresh()}catch(e){setActionError(t(errorText(e)))}finally{setBusy(false)}}
  const running=workspace.analysis?.status==='running'
  const producing=running&&workspace.analysis?.phase==='production'
  if(!id)return null
  // 流程步骤条（frontend/DESIGN.md「流程感」）：方案确认=步骤 2；
  // 制作已开始（producing）则推进到渲染/终审由详情页步骤条接管
  const reviewIndex = producing ? 5 : 1
  return <main className="ac-page studio-import-review">
    <PipelineSteps currentIndex={reviewIndex} />
    <button className="ac-back" onClick={()=>navigate('/')}>{t("‹ 项目")}</button>
    <h1 className="ac-title">{t("确认要做什么")}</h1>
    <p className="studio-muted">{t(workspace.generation?.review_before_render ? "先确认制作方案，再从候选里挑选要生成的片段。" : "AI 先看一遍素材给出建议；你确认后才开始正式剪辑。")}</p>
    {running?<div className="studio-import-box"><h2>{producing?t("制作已经开始"):t("正在快速识别素材")}</h2><p className="studio-muted">{producing?t("可进入项目查看进度。"):t("先判断适合制作的类型，完成后由你确认；此时不会开始正式剪辑。")}</p>{producing&&<Btn variant="cta" onClick={()=>navigate(`/project/${id}`)}>{t("查看制作进度")}</Btn>}</div>:<PlanSummary projectId={id} plan={workspace.plan} status={workspace.analysis?.status} onChanged={refresh} onStarted={()=>navigate(`/project/${id}`)}/>}
    {(error||actionError||workspace.analysis?.status==='failed')&&<p role="alert" className="studio-error">{t(actionError||error||analysisFailureText(workspace.analysis?.error, workspace.analysis, workspace.generation))}</p>}
    {!running&&workspace.analysis?.status==='failed'&&browserCookieRecovery(workspace.analysis.error_code, workspace.analysis.error)&&<p className="studio-muted">{t("下一步：回到导入，选择一个已登录的浏览器后再生成。")}</p>}
    {!running&&workspace.analysis?.status==='failed'&&browserCookieRecovery(workspace.analysis.error_code, workspace.analysis.error)?<div className="studio-actions"><Btn variant="cta" size="sm" onClick={()=>navigate(stageBrowserCookieRecovery())}>{t("选择已登录的浏览器")}</Btn><Btn size="sm" onClick={()=>navigate('/')}>{t("换一个视频")}</Btn></div>:!running&&workspace.analysis?.status==='failed'&&sourceFailure(workspace.analysis.error_code)?<div className="studio-actions"><Btn size="sm" onClick={()=>navigate('/')}>{t("换一个视频")}</Btn></div>:!running&&(workspace.analysis?.status==='failed'||(loaded&&!workspace.plan))&&<div className="studio-actions"><Btn size="sm" loading={busy} onClick={retry}>{t("重新识别")}</Btn><Btn size="sm" onClick={()=>navigate('/settings?section=ai')}>{t("模型设置")}</Btn></div>}
    {workspace.plan&&<details className="studio-details"><summary>{t("查看导入的素材")}</summary><video controls preload="metadata" className="studio-source-video" src={studioApi.source(id)}/></details>}
  </main>
}
