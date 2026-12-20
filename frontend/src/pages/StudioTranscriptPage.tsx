// SliceStudio 逐字稿页（P1-6c）：句级时间码 + 词级时间戳 + 热词 + 引擎信息。
// P1 为只读审阅；即点改错/热词管理在 P2 与转写纠错页合并实现。
import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { StudioStageLinks, type StudioPageProps } from '../components/StudioProjectRoute'
import { Alert, Button, Card, Empty, Space, Spin, Tag } from 'antd'
import { StudioTranscript, fmtMs, studioApi } from '../services/studioApi'

export default function StudioTranscriptPage({ pid: id }: StudioPageProps) {
  const { t } = useTranslation()
  const [tr, setTr] = useState<StudioTranscript | null>(null)
  const [phase, setPhase] = useState<'loading' | 'loaded' | 'failed' | 'retrying'>('loading')
  const [reload, setReload] = useState(0)
  const [showWords, setShowWords] = useState(false)

  useEffect(() => {
    if (!id) return
    let active = true
    studioApi.transcript(id).then((next) => {
      if (!active) return
      setTr(next)
      setPhase('loaded')
    }).catch(() => {
      if (active) setPhase('failed')
    })
    return () => { active = false }
  }, [id, reload])

  const hasLoadError = phase === 'failed' || phase === 'retrying'
  const refresh = () => {
    setPhase(hasLoadError ? 'retrying' : 'loading')
    setReload((n) => n + 1)
  }

  return (
    <div className="stitch-workbench stitch-workbench--transcript">
      <Space wrap className="stitch-transcript-nav">
        <StudioStageLinks current="transcript" pid={id} />
        {!hasLoadError && (tr || phase === 'loaded') && (
          <Button loading={phase === 'loading'} onClick={refresh}>{t('刷新逐字稿')}</Button>
        )}
        {tr && (
          <Button onClick={() => setShowWords((v) => !v)}>
            {showWords ? '隐藏词级时间戳' : '显示词级时间戳'}
          </Button>
        )}
      </Space>

      {hasLoadError && (
        <Alert type="error" showIcon
          message={t('无法加载逐字稿')}
          description={tr ? t('已保留上次加载的内容，请稍后重试。') : t('请确认本地服务已启动，然后重试。')}
          action={<Button loading={phase === 'retrying'} onClick={refresh}>{t('重试')}</Button>}
          style={{ marginBottom: 12 }}
        />
      )}
      {phase === 'loading' && !tr && <Spin style={{ margin: 32 }} />}
      {phase === 'loaded' && !tr && <Empty description={t('暂无转写（先在审核台运行管线）')} />}

      {tr && (
        <>
          <div className="stitch-transcript-engine">
            <div className="stitch-transcript-engine-info">
              <span>引擎: {tr.engine} / {tr.model}</span>
              <Tag color={tr.word_level ? 'success' : 'default'}>词级: {tr.word_level ? '是' : '否（句级）'}</Tag>
            </div>
            {!!tr.hotwords?.length && <div className="stitch-transcript-hotwords">
              <span>热词：</span>{tr.hotwords.map((word, index) => <Tag key={`${word}-${index}`}>{word}</Tag>)}
            </div>}
          </div>
          <Card size="small" className="stitch-transcript-sentences">
            {tr.sentences.map((s, i) => (
              <div key={i} className="stitch-transcript-sentence">
                <Tag className="stitch-transcript-time">
                  {fmtMs(s.start_ms)}-{fmtMs(s.end_ms)}
                </Tag>
                <span>{s.text}</span>
              </div>
            ))}
          </Card>
          {showWords && (
            <Card size="small" title={`词级时间戳（${tr.words.length}）`} style={{ marginTop: 12 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                {tr.words.map((w, i) => (
                  <Tag key={i} style={{ fontFamily: 'monospace' }}>
                    {w.text ?? w.w} {w.start_ms}-{w.end_ms}
                  </Tag>
                ))}
              </div>
            </Card>
          )}
        </>
      )}
    </div>
  )
}
