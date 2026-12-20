import { useSyncExternalStore, type ReactNode } from 'react'
import { Empty, Table } from 'antd'
import type { StudioCandidate } from '../../services/studioApi'
import './studio-candidate-table.css'

export interface StudioCandidateColumn {
  title: string
  width?: number
  ellipsis?: boolean
  compact?: 'heading' | 'wide'
  render: (candidate: StudioCandidate) => ReactNode
}

const COMPACT_QUERY = '(max-width: 799px)'
function subscribeToCompact(onChange: () => void) {
  const media = window.matchMedia(COMPACT_QUERY)
  media.addEventListener('change', onChange)
  return () => media.removeEventListener('change', onChange)
}
const readCompact = () => window.matchMedia(COMPACT_QUERY).matches
const readCompactOnServer = () => false

export default function StudioCandidateTable({ columns, candidates, rowClassName }: {
  columns: StudioCandidateColumn[]
  candidates: StudioCandidate[]
  rowClassName?: (candidate: StudioCandidate) => string
}) {
  const compact = useSyncExternalStore(subscribeToCompact, readCompact, readCompactOnServer)

  if (!compact) {
    return <Table<StudioCandidate>
      rowKey="id"
      size="small"
      columns={columns.map(({ title, width, ellipsis, render }) => ({
        key: title, title, width, ellipsis, render: (_, candidate) => render(candidate),
      }))}
      dataSource={candidates}
      pagination={false}
      rowClassName={rowClassName}
    />
  }

  if (!candidates.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} />

  // The same fields and action renderers drive the desktop cells and the compact
  // list. Only the title moves to the first row in the compact reading order.
  const compactColumns = [
    ...columns.filter((column) => column.compact === 'heading'),
    ...columns.filter((column) => column.compact !== 'heading'),
  ]

  return <ul className="studio-review-candidate-list" role="list">
    {candidates.map((candidate) => <li key={candidate.id}>
      <dl className="studio-review-candidate-fields">
        {compactColumns.map(({ title, render, compact: span }) => {
          const content = render(candidate)
          return <div key={title} className={span ? `studio-review-candidate-field is-${span}` : 'studio-review-candidate-field'}>
            <dt>{title}</dt>
            <dd>{content == null || content === '' ? '—' : content}</dd>
          </div>
        })}
      </dl>
    </li>)}
  </ul>
}
