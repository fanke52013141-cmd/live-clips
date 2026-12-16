// 合规与发布页（前端批 F-5）：合规报告 / 留证包 / 平台发布包 / 剪映草稿导出。
import { useCallback, useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import {
  Alert, Button, Card, Descriptions, Input, Modal, Select, Space, Switch, Table, Tag, message,
} from 'antd'
import {
  studioApi, fmtMs,
  type ComplianceReport, type PackReceipt, type PlatformPreset, type StudioProject,
} from '../services/studioApi'

const LICENSE_TAG: Record<string, { color: string; text: string }> = {
  ok: { color: 'green', text: '授权有效' },
  self_declared: { color: 'blue', text: '用户自我声明（未核验）' },
  declaration_required: { color: 'orange', text: '需授权声明' },
  expired: { color: 'red', text: '授权过期' },
  scope_mismatch: { color: 'orange', text: '范围不符' },
  broken_reference: { color: 'red', text: '引用缺失' },
}

export default function StudioCompliancePage() {
  const [params, setParams] = useSearchParams()
  const [projects, setProjects] = useState<StudioProject[]>([])
  const [pid, setPid] = useState(params.get('project') || '')
  const [presets, setPresets] = useState<Record<string, PlatformPreset>>({})
  const [platform, setPlatform] = useState('douyin')
  const [report, setReport] = useState<ComplianceReport | null>(null)
  const [packPlatforms, setPackPlatforms] = useState<string[]>(['douyin'])
  const [pack, setPack] = useState<PackReceipt | null>(null)
  const [demoPack, setDemoPack] = useState(false)
  const [packError, setPackError] = useState('')
  const [draftBase, setDraftBase] = useState('http://127.0.0.1:30000')
  const [draftReceipt, setDraftReceipt] = useState<Record<string, any> | null>(null)
  const [busy, setBusy] = useState('')

  useEffect(() => {
    studioApi.projects().then(setProjects).catch((e) => message.error(String(e)))
    studioApi.platforms().then(setPresets).catch(() => undefined)
  }, [])

  const loadReport = useCallback(async (project: string, plat: string) => {
    if (!project) return
    setBusy('report')
    try { setReport(await studioApi.compliance(project, plat)) }
    catch (e) { message.error(String(e)) }
    finally { setBusy('') }
  }, [])

  useEffect(() => {
    void loadReport(pid, platform)
  }, [pid, platform, loadReport])

  const onProject = (v: string) => {
    setPid(v); setParams({ project: v }); setReport(null); setPack(null); setDraftReceipt(null); setPackError('')
  }

  const doEvidence = async () => {
    setBusy('evidence')
    try {
      const r = await studioApi.evidence(pid, platform)
      message.success(`留证包已生成：${r.evidence_path}`)
      setReport(r)
    } catch (e) { message.error(String(e)) }
    finally { setBusy('') }
  }

  const doPack = async () => {
    setBusy('pack')
    setPack(null)
    setPackError('')
    try { setPack(await studioApi.pack(pid, packPlatforms, demoPack)) }
    catch (e) { setPackError((e as Error).message) }
    finally { setBusy('') }
  }

  const doOwnership = () => {
    Modal.confirm({
      title: '确认自有素材声明',
      content: `我确认拥有此素材的剪辑权和在 ${packPlatforms.map((p) => presets[p]?.name || p).join('、')} 的发布权。此声明由我提供，未经过平台或第三方核验。`,
      okText: '确认并保存声明',
      cancelText: '取消',
      onOk: async () => {
        try {
          await studioApi.declareOwnership(pid, packPlatforms)
          setPack(null)
          setPackError('')
          void loadReport(pid, platform)
          message.success('自有素材声明已保存')
        } catch (e) { message.error((e as Error).message) }
      },
    })
  }

  const doDraft = async () => {
    setBusy('draft')
    try { setDraftReceipt(await studioApi.draft(pid, { base_url: draftBase })) }
    catch (e) { message.error(String(e)) }
    finally { setBusy('') }
  }

  const lic = report ? LICENSE_TAG[report.license.status] || { color: 'default', text: report.license.status } : null

  return (
    <div style={{ padding: 16, display: 'grid', gap: 16 }}>
      <Card size="small" title="合规与发布">
        <Space wrap>
          <Select
            style={{ width: 260 }} placeholder="选择项目" value={pid || undefined} onChange={onProject}
            options={projects.map((p) => ({ value: p.id, label: p.name }))}
          />
          <Select
            style={{ width: 120 }} value={platform}
            onChange={(v) => setPlatform(v)}
            options={Object.keys(presets).map((k) => ({ value: k, label: presets[k].name }))}
          />
          <Button disabled={!pid} loading={busy === 'report'} onClick={() => loadReport(pid, platform)}>
            刷新报告
          </Button>
          <Button disabled={!pid} loading={busy === 'evidence'} onClick={doEvidence}>生成留证包</Button>
        </Space>
      </Card>

      {report && (
        <Card size="small" title="合规报告">
          {report.blockers.length > 0 && (
            <Alert type="error" showIcon style={{ marginBottom: 12 }}
              message="阻断项" description={report.blockers.join('；')} />
          )}
          <Descriptions size="small" column={2} style={{ marginBottom: 12 }}>
            <Descriptions.Item label="授权">
              <Tag color={lic!.color}>{lic!.text}</Tag>
              {report.license.note || report.license.licensor || ''}
              {!!report.license.platforms?.length && (
                <div>范围：{report.license.platforms.map((p) => presets[p]?.name || p).join('、')}</div>
              )}
            </Descriptions.Item>
            <Descriptions.Item label="生成时间">{report.generated_at}</Descriptions.Item>
          </Descriptions>
          <Table
            size="small" rowKey={(r) => `${r.field}-${r.word}-${r.pos}-${r.start_ms ?? ''}`}
            dataSource={report.banned_words.hits}
            pagination={{ pageSize: 8 }}
            locale={{ emptyText: '违禁词零命中' }}
            columns={[
              { title: '位置', dataIndex: 'field', width: 90 },
              { title: '命中词', dataIndex: 'word', width: 120, render: (w) => <Tag color="red">{w}</Tag> },
              { title: '上下文', dataIndex: 'context', ellipsis: true },
              {
                title: '时间码', width: 110,
                render: (_, r) => (r.start_ms != null ? `${fmtMs(r.start_ms)}–${fmtMs(r.end_ms)}` : '—'),
              },
            ]}
          />
          <Table
            size="small" rowKey="artifact_id" style={{ marginTop: 12 }}
            dataSource={report.artifacts} pagination={false}
            columns={[
              { title: '产物', dataIndex: 'artifact_id', width: 120, render: (v) => v.slice(0, 8) },
              {
                title: '变形度自评', width: 160,
                render: (_, r) => (
                  <Space>
                    <Tag color={r.transform.score >= 40 ? 'green' : 'orange'}>{r.transform.score}</Tag>
                    <span style={{ fontSize: 12, color: '#999' }}>启发式</span>
                  </Space>
                ),
              },
              {
                title: '加工要素', render: (_, r) => r.transform.factors.map((f) => (
                  <Tag key={f.factor}>{f.factor}+{f.weight}</Tag>
                )),
              },
              {
                title: 'AIGC 标识', width: 220,
                render: (_, r) => r.aigc.required ? (
                  <Space size={4} wrap>
                    <Tag color={r.aigc.labeled ? 'green' : 'red'}>
                      {r.aigc.labeled ? '元数据已标识' : '元数据缺失'}
                    </Tag>
                    <Tag color={r.aigc.badge_burned ? 'green' : 'red'}>
                      {r.aigc.badge_burned ? '角标已烧录' : '角标缺失'}
                    </Tag>
                    {!r.aigc.ok && <Tag color="red">不合规</Tag>}
                  </Space>
                ) : <Tag>无需标识</Tag>,
              },
            ]}
          />
          {report.evidence_path && (
            <Alert type="info" style={{ marginTop: 12 }} message={`留证包：${report.evidence_path}`} />
          )}
        </Card>
      )}

      <Card size="small" title="平台发布包">
        <Space wrap>
          <Select
            mode="multiple" style={{ minWidth: 280 }} value={packPlatforms}
            onChange={(v) => { setPackPlatforms(v); setPack(null); setPackError('') }}
            options={Object.keys(presets).map((k) => ({ value: k, label: presets[k].name }))}
          />
          <Space>
            <Switch size="small" checked={demoPack}
              onChange={(v) => { setDemoPack(v); setPack(null); setPackError('') }} aria-label="仅导出演示包" />
            <span>仅导出演示包</span>
          </Space>
          {!demoPack && (
            <Button disabled={!pid || packPlatforms.length === 0} onClick={doOwnership}>登记自有素材声明</Button>
          )}
          <Button type="primary" disabled={!pid || packPlatforms.length === 0}
            loading={busy === 'pack'} onClick={doPack}>
            {demoPack ? '构建演示包' : '构建正式发布包'}
          </Button>
          {pack && (
            <Button href={studioApi.artifactFileUrl(pack.artifact_id)} target="_blank">
              下载{pack.demo ? '演示' : '正式'} ZIP（{(pack.zip_bytes / 1024 / 1024).toFixed(1)} MB）
            </Button>
          )}
        </Space>
        {demoPack && (
          <Alert style={{ marginTop: 8 }} type="warning" showIcon
            message="演示包仅供内部体验，必须使用含演示角标的可播放视频，不可发布。" />
        )}
        {packError && (
          <Alert style={{ marginTop: 8 }} type="error" showIcon message={packError}
            action={<Link to={`/studio/render?project=${encodeURIComponent(pid)}`}>返回渲染</Link>} />
        )}
        {pack?.warnings.map((w, i) => (
          <Alert key={i} type="warning" showIcon style={{ marginTop: 8 }} message={w} />
        ))}
        {pack && (
          <Alert type={pack.demo ? 'warning' : 'success'} style={{ marginTop: 8 }}
            message={`${pack.demo ? '演示包' : '正式发布包'}：${pack.clips} 条片段，${pack.platform_variants} 份平台成片`}
            description="每次打包独立保存。撤回片段、更改授权或重做成片后，请重新打包。" />
        )}
      </Card>

      <Card size="small" title="剪映草稿导出（capcut-mate，Apache-2.0）">
        <Space wrap>
          <Input
            style={{ width: 280 }} value={draftBase} onChange={(e) => setDraftBase(e.target.value)}
            placeholder="capcut-mate 服务地址"
          />
          <Button disabled={!pid} loading={busy === 'draft'} onClick={doDraft}>导出草稿</Button>
        </Space>
        {draftReceipt && (
          <div style={{ marginTop: 12 }}>
            {(draftReceipt.drafts || []).map((d: any) => (
              <Alert
                key={d.candidate_id} type="info" style={{ marginBottom: 8 }}
                message={`草稿 ${d.draft_id || ''}（字幕 ${d.captions} 条）`}
                description={`${d.draft_url || ''}${d.url_note ? `；${d.url_note}` : ''}；${d.format_version_note}`}
              />
            ))}
          </div>
        )}
      </Card>
    </div>
  )
}
