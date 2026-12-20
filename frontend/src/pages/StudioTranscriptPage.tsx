// SliceStudio 逐字稿页（P1-6c）：句级时间码 + 词级时间戳 + 热词 + 引擎信息。
// P1 为只读审阅；即点改错/热词管理在 P2 与转写纠错页合并实现。
import { useEffect, useState } from 'react'
import { StudioStageLinks, type StudioPageProps } from '../components/StudioProjectRoute'
import { Button, Card, Empty, Space, Spin, Tag, message } from 'antd'
import { StudioTranscript, fmtMs, studioApi } from '../services/studioApi'

export default function StudioTranscriptPage({ pid: id }: StudioPageProps) {
  const [tr, setTr] = useState<StudioTranscript | null>(null)
  const [loading, setLoading] = useState(true)
  const [showWords, setShowWords] = useState(false)

  useEffect(() => {
    if (!id) return
    setLoading(true)
    studioApi.transcript(id)
      .then(setTr)
      .catch((e) => message.error(`加载失败: ${(e as Error).message}`))
      .finally(() => setLoading(false))
  }, [id])

  if (loading) return <Spin style={{ margin: 48 }} />

  return (
    <div className="stitch-workbench stitch-workbench--transcript">
      <Space wrap className="stitch-transcript-nav">
        <StudioStageLinks current="transcript" pid={id} />
        {tr && (
          <Button onClick={() => setShowWords((v) => !v)}>
            {showWords ? '隐藏词级时间戳' : '显示词级时间戳'}
          </Button>
        )}
      </Space>

      {!tr ? (
        <Empty description="暂无转写（先在审核台运行管线）" />
      ) : (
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
