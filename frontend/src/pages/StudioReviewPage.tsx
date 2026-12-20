// SliceStudio 候选审核台（P1-6c 核心页）。
// 理念：AI 出候选（clips0 只读），人工采纳/否决/精修落 clips1，全程可溯源。
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useLocation, useNavigate } from 'react-router-dom'
import { studioPath, StudioStageLinks, type StudioPageProps } from '../components/StudioProjectRoute'
import {
  Alert, Button, Card, Form, Input, InputNumber, Modal, Select, Space, Tag, message,
} from 'antd'
import {
  StudioCandidate, StudioTask, candidateOrigin, fmtMs, studioApi,
} from '../services/studioApi'
import StudioTimelinePanel from '../components/StudioTimelinePanel'
import StudioCandidateTable, { type StudioCandidateColumn } from '../features/studio/StudioCandidateTable'

const USER = 'reviewer' // P1 单用户；多用户鉴权随上游 JWT 缝合

type Tracks = Record<string, { bucket_ms: number; series: Record<string, number[]> }>

export default function StudioReviewPage({ pid, projects, refreshProjects }: StudioPageProps) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const location = useLocation()
  const fromUpstream = !pid && new URLSearchParams(location.search).get('from') === 'autoclip'
  const suggestedName = fromUpstream && typeof location.state?.suggestedName === 'string' ? location.state.suggestedName : undefined
  const setPid = (v: string) => navigate(studioPath('review', v))
  const [clips0, setClips0] = useState<StudioCandidate[]>([])
  const [clips1, setClips1] = useState<StudioCandidate[]>([])
  const [task, setTask] = useState<StudioTask | null>(null)
  const [pendingRun, setPendingRun] = useState<{ priorId?: string; since: number; submitted: boolean } | null>(null)
  const [createOpen, setCreateOpen] = useState(false)
  const [adoptTarget, setAdoptTarget] = useState<StudioCandidate | null>(null)
  const [rejectTarget, setRejectTarget] = useState<StudioCandidate | null>(null)
  const [editTarget, setEditTarget] = useState<StudioCandidate | null>(null)
  const [transcriptEngine, setTranscriptEngine] = useState('')
  const [words, setWords] = useState<{ text: string; start_ms: number; end_ms: number }[]>([])
  const [signals, setSignals] = useState<Tracks | null>(null)
  const [waveform, setWaveform] = useState<number[] | null>(null)
  const [materialId, setMaterialId] = useState<string | null>(null)
  const [durationMs, setDurationMs] = useState(0)
  const [createForm] = Form.useForm()
  const [adoptForm] = Form.useForm()
  const [rejectForm] = Form.useForm()
  const [editForm] = Form.useForm()
  const timer = useRef<number | null>(null)
  const refreshSequence = useRef(0)

  const refresh = useCallback(async (target?: string) => {
    const p = target ?? pid
    if (!p) return
    const requestId = ++refreshSequence.current
    try {
      const [c0, c1, t, tr, sig, mats, wf] = await Promise.all([
        studioApi.candidates(p, 'clips0'),
        studioApi.candidates(p, 'clips1'),
        studioApi.task(p),
        studioApi.transcript(p),
        studioApi.signals(p),
        studioApi.materials(),
        studioApi.waveform(p).catch(() => null),
      ])
      if (requestId !== refreshSequence.current) return
      setClips0(c0)
      setClips1(c1)
      setTask(t)
      setPendingRun((pending) => pending?.submitted && t?.kind === 'analyze' && t.id !== pending.priorId ? null : pending)
      setTranscriptEngine(tr?.engine ?? '')
      setWords(((tr?.words || []) as { text?: string; w?: string; start_ms: number; end_ms: number }[])
        .map((w) => ({ text: w.text ?? w.w ?? '', start_ms: w.start_ms, end_ms: w.end_ms })))
      setSignals(sig)
      setWaveform(wf?.peaks ?? null)
      const proj = projects.find((x) => x.id === p)
      const mat = mats.find((m) => m.id === proj?.material_id)
      setMaterialId(mat?.id ?? null)
      setDurationMs(mat?.duration_ms ?? 0)
    } catch (e) {
      if (requestId !== refreshSequence.current) return
      message.error(`加载失败: ${(e as Error).message}（请确认 studio API 已启动）`)
    }
  }, [pid, projects])

  useEffect(() => { void refresh() }, [refresh])

  // POST 的启动回执可能早于任务入库。连续查询直到看到本轮任务，不能把旧任务
  // 或暂时的 null 当作结束（快速新建项目后立即运行时尤其容易触发）。
  const running = !!task && !['done', 'failed', 'cancelled'].includes(task.status)
  useEffect(() => {
    if (!pid || (!running && !pendingRun?.submitted)) return
    timer.current = window.setInterval(() => {
      if (pendingRun && Date.now() - pendingRun.since > 30_000) {
        setPendingRun(null)
        message.warning('暂未读到本轮分析状态，请刷新确认，不要重复提交。')
        return
      }
      void refresh()
    }, 1500)
    return () => { if (timer.current) window.clearInterval(timer.current) }
  }, [running, pendingRun, pid, refresh])

  const doRun = async () => {
    if (!pid || running || pendingRun) return
    setPendingRun({ since: Date.now(), submitted: false })
    try {
      const prior = await studioApi.task(pid)
      await studioApi.run(pid)
      setPendingRun({ priorId: prior?.id, since: Date.now(), submitted: true })
      message.success('管线已启动')
      void refresh()
    } catch (e) {
      setPendingRun(null)
      message.error((e as Error).message)
    }
  }

  const prog = task?.progress
  const taskMessage = task?.status === 'cancelled' ? t('任务已取消')
    : task?.status === 'failed' ? t('任务失败')
    : task?.status === 'done' ? t('任务已完成')
    : prog ? `${prog.stage ?? task?.stage}: ${prog.done ?? 0}/${prog.total ?? 0} ${prog.unit ?? ''} ${prog.message ?? ''}`
    : t('任务处理中')

  const doCreate = async () => {
    const v = await createForm.validateFields()
    try {
      const m = await studioApi.ingestMaterial(v.file_path, v.danmaku_path)
      const p = await studioApi.createProject({
        material_id: m.id, name: v.name, live_type: v.live_type,
        intent: v.intent, background: v.background,
      })
      message.success('项目已创建')
      setCreateOpen(false)
      createForm.resetFields()
      setPid(p.id)
    } catch (e) {
      message.error((e as Error).message)
    }
  }

  const doAdopt = async () => {
    if (!adoptTarget) return
    const v = await adoptForm.validateFields()
    try {
      await studioApi.adopt(adoptTarget.id, {
        user: USER, start_ms: v.start_ms, end_ms: v.end_ms, title: v.title,
      })
      message.success('已采纳为 clips1')
      setAdoptTarget(null)
      void refresh()
    } catch (e) { message.error((e as Error).message) }
  }

  const doReject = async () => {
    if (!rejectTarget) return
    const v = await rejectForm.validateFields()
    try {
      await studioApi.reject(rejectTarget.id, USER, v.reason)
      message.success('已否决（留痕）')
      setRejectTarget(null)
      void refresh()
    } catch (e) { message.error((e as Error).message) }
  }

  const doEdit = async () => {
    if (!editTarget) return
    const v = await editForm.validateFields()
    const { teaser_quote, mood, ...rest } = v
    const hp = { ...(editTarget.hook_plan || {}) }
    if (typeof teaser_quote === 'string') {
      if (teaser_quote.trim()) hp.teaser_quote = teaser_quote.trim()
      else delete hp.teaser_quote
    }
    if (typeof mood === 'string' && mood) {
      hp.mood = mood
    }
    try {
      await studioApi.patchClips1(editTarget.id, { user: USER, ...rest, hook_plan: hp })
      message.success('已精修')
      setEditTarget(null)
      void refresh()
    } catch (e) { message.error((e as Error).message) }
  }

  const weak = (c: StudioCandidate) =>
    !!(c.scores && (c.scores as Record<string, unknown>).not_recommended)

  function displayTitle(value: string | null, candidate: StudioCandidate) {
    const parent = candidate.parent_id ? clips0.find((c) => c.id === candidate.parent_id) : undefined
    const origin = candidateOrigin(parent ?? candidate)
    return <>{origin === 'demo' && <Tag color="orange">演示</Tag>}{origin === 'unknown' && <Tag>来源未记录</Tag>}{value}</>
  }
  const cols0: StudioCandidateColumn[] = [
    { title: '评分与重排', width: 170,
      render: (c) => {
        const sc = (c.scores || {}) as Record<string, any>
        const hy = sc.hybrid as Record<string, any> | undefined
        const rrPos = sc.rerank_position as number | undefined
        const mood = (c.hook_plan as Record<string, any> | null)?.mood as string | undefined
        return (
          <Space size={4} wrap>
            <span style={{ color: weak(c) ? '#999' : undefined, fontWeight: 600 }}>{c.rank_score ?? '-'}</span>
            {rrPos && <Tag color="purple" style={{ fontSize: 10 }}>Top {rrPos}</Tag>}
            {weak(c) && <Tag color="orange" style={{ fontSize: 10 }}>不建议</Tag>}
            {hy?.dangling_ref && <Tag color="gold" style={{ fontSize: 10 }}>悬空指代</Tag>}
            {mood && <Tag color="cyan" style={{ fontSize: 10 }}>{mood}</Tag>}
          </Space>
        )
      } },
    { title: '类型', width: 70, render: (c) => c.clip_type },
    { title: '区间', width: 110,
      render: (c) => `${fmtMs(c.start_ms)}-${fmtMs(c.end_ms)}` },
    { title: '标题', ellipsis: true, compact: 'heading', render: (c) => displayTitle(c.title, c) },
    { title: '理由', ellipsis: true, compact: 'wide', render: (c) => c.reason },
    { title: '操作', width: 150, compact: 'wide', render: (c) => (
      <Space>
        <Button size="small" type="primary" onClick={() => {
          adoptForm.setFieldsValue({ start_ms: c.start_ms, end_ms: c.end_ms, title: c.title })
          setAdoptTarget(c)
        }}>采纳</Button>
        <Button size="small" danger onClick={() => {
          rejectForm.resetFields()
          setRejectTarget(c)
        }}>否决</Button>
      </Space>
    ) },
  ]

  const cols1: StudioCandidateColumn[] = [
    { title: '状态', width: 90, render: (c) =>
      c.adopted ? <Tag color="green">已采纳</Tag> : <Tag color="red">已否决</Tag> },
    { title: '区间', width: 110,
      render: (c) => `${fmtMs(c.start_ms)}-${fmtMs(c.end_ms)}` },
    { title: '标题', ellipsis: true, compact: 'heading', render: (c) => displayTitle(c.title, c) },
    { title: '否决理由', ellipsis: true, compact: 'wide', render: (c) => c.rejected_reason },
    { title: '操作者', width: 110, render: (c) => c.created_by },
    { title: '操作', width: 80, compact: 'wide', render: (c) => (
      <Button size="small" onClick={() => {
        const hp = (c.hook_plan || {}) as Record<string, any>
        editForm.setFieldsValue({
          start_ms: c.start_ms, end_ms: c.end_ms, title: c.title,
          caption: c.caption, adopted: c.adopted ?? false,
          teaser_quote: hp.teaser_quote || '',
          mood: hp.mood || 'calm',
        })
        setEditTarget(c)
      }}>精修</Button>
    ) },
  ]

  return (
    <div className="stitch-workbench stitch-workbench--review">
      {fromUpstream && <Alert type="info" showIcon style={{ marginBottom: 12 }}
        message="从 AutoClip 进入独立审核台" description="如原片已导入，请选择已有项目；否则新建项目并确认原片路径。不会自动复制或启动分析。" />}
      <section className="stitch-review-toolbar">
      <Space wrap>
        <Select
          style={{ width: 280 }}
          placeholder="选择项目"
          value={pid || undefined}
          onChange={(v) => setPid(v)}
          options={projects.map((p) => ({ value: p.id, label: `${p.name}（${p.status}）` }))}
        />
        <Button onClick={refreshProjects}>刷新</Button>
        <Button onClick={() => { createForm.resetFields(); setCreateOpen(true) }}>新建项目</Button>
        {pid && (
          <>
            <Button type="primary" disabled={running || !!pendingRun} onClick={doRun}>运行管线</Button>
            <Button danger disabled={!running} onClick={async () => {
              await studioApi.cancel(pid); void refresh()
            }}>取消</Button>
          </>
        )}
      </Space>
      {pid && <StudioStageLinks current="review" pid={pid} />}
      </section>

      {(transcriptEngine.startsWith('mock') || task?.receipt?.mode === 'demo' || task?.receipt?.demo === true || clips0.some((c) => candidateOrigin(c) === 'demo')) && (
        <Alert type="warning" showIcon style={{ marginBottom: 12 }}
          message="演示结果，仅供试用工作流程" description="此项目含模拟分析或转写，不代表原片事实，不应直接发布。" />
      )}

      {pendingRun && <Alert type="info" style={{ marginBottom: 12 }} message="正在启动本轮分析…" />}

      {task && !pendingRun && (
        <Alert
          style={{ marginBottom: 12 }}
          type={task.status === 'failed' ? 'error' : task.status === 'done' ? 'success' : 'info'}
          message={taskMessage}
          description={
            <>
              {task.error && <div>错误: {task.error}</div>}
              {prog?.degraded?.map((d, i) => (
                <div key={i} style={{ color: '#999' }}>降级: {d.engine} — {d.reason}</div>
              ))}
            </>
          }
        />
      )}

      {pid && (
        <StudioTimelinePanel
          materialId={materialId}
          durationMs={durationMs}
          words={words}
          signals={signals}
          waveform={waveform}
          clips0={clips0}
          clips1={clips1}
          onChanged={() => void refresh()}
        />
      )}

      <Card title={`AI 候选 clips0（${clips0.length}）`} size="small" style={{ marginBottom: 12 }}>
        <StudioCandidateTable
          columns={cols0} candidates={clips0}
          rowClassName={(c) => (weak(c) ? 'studio-weak-row' : '')}
        />
      </Card>

      <Card title={`人工决定 clips1（${clips1.length}）`} size="small">
        <StudioCandidateTable columns={cols1} candidates={clips1} />
      </Card>

      <Modal title="新建项目（本地素材入库）" open={createOpen} onOk={doCreate}
        onCancel={() => setCreateOpen(false)} destroyOnClose>
        <Form form={createForm} layout="vertical" initialValues={{ name: suggestedName }}>
          <Form.Item name="file_path" label="视频文件绝对路径" rules={[{ required: true }]}>
            <Input placeholder="D:\videos\live.mp4" />
          </Form.Item>
          <Form.Item name="danmaku_path" label="弹幕文件（可选，录播姬 xml / 抖音 jsonl）">
            <Input />
          </Form.Item>
          <Form.Item name="name" label="项目名" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="live_type" label="直播类型" initialValue="knowledge" rules={[{ required: true }]}>
            <Select options={[
              { value: 'knowledge', label: '知识 / 口播访谈' },
              { value: 'ecommerce', label: '带货' },
              { value: 'entertainment', label: '娱乐' },
              { value: 'game', label: '游戏' },
              { value: 'talent', label: '才艺' },
            ]} />
          </Form.Item>
          <Form.Item name="intent" label="定向（自然语言，可选）"><Input /></Form.Item>
          <Form.Item name="background" label="背景（主播/术语，可选）"><Input /></Form.Item>
        </Form>
      </Modal>

      <Modal title="采纳为 clips1（可微调）" open={!!adoptTarget} onOk={doAdopt}
        onCancel={() => setAdoptTarget(null)} destroyOnClose>
        <Form form={adoptForm} layout="vertical">
          <Form.Item name="start_ms" label="入点 ms" rules={[{ required: true }]}>
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="end_ms" label="出点 ms" rules={[{ required: true }]}>
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="title" label="标题"><Input /></Form.Item>
        </Form>
      </Modal>

      <Modal title="否决（必须给理由，留痕）" open={!!rejectTarget} onOk={doReject}
        onCancel={() => setRejectTarget(null)} destroyOnClose>
        <Form form={rejectForm} layout="vertical">
          <Form.Item name="reason" label="理由" rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea rows={3} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal title="精修 clips1" open={!!editTarget} onOk={doEdit}
        onCancel={() => setEditTarget(null)} destroyOnClose>
        <Form form={editForm} layout="vertical">
          <Form.Item name="start_ms" label="入点 ms" rules={[{ required: true }]}>
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="end_ms" label="出点 ms" rules={[{ required: true }]}>
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="title" label="标题"><Input /></Form.Item>
          <Form.Item name="caption" label="文案"><Input.TextArea rows={2} /></Form.Item>
          <Form.Item name="teaser_quote" label="暴论前置句（甩到开头的原文子串，留空则用核心金句）">
            <Input placeholder="可选：贴入本片段内最抓人的一句原文" />
          </Form.Item>
          <Form.Item name="mood" label="情绪标签（用于情绪 BGM 自动配乐）">
            <Select options={[
              { value: 'calm', label: 'calm（理性/知识）' },
              { value: 'serious', label: 'serious（严肃/警示）' },
              { value: 'bold', label: 'bold（暴论/强观点）' },
              { value: 'warm', label: 'warm（真诚/故事）' },
              { value: 'playful', label: 'playful（轻松/幽默）' },
            ]} />
          </Form.Item>
          <Form.Item name="adopted" label="采纳状态">
            <Select options={[{ value: true, label: '已采纳' }, { value: false, label: '未采纳' }]} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}