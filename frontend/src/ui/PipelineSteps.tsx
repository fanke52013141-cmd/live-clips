import type { CSSProperties } from 'react'
import { t } from '../i18n'
import { useTranslation } from 'react-i18next'

export interface PipelineStep {
  label: string
}

/**
 * 制作流程步骤条（frontend/DESIGN.md「流程感」呈现）：
 * 素材导入 → 方案确认 → 下载/转写 → AI 选段 → 候选采纳 → 渲染成片 → 终审发布。
 * 已完成 = 近黑圆点 ✓；当前 = 紫色脉冲点 + 紫字；失败 = 红点；
 * 未开始 = 浅灰。选中态不用左侧色条（负责人硬性约束）。
 */
const STEP_KEYS = ['素材导入', '方案确认', '下载 / 转写', 'AI 选段', '候选采纳', '渲染成片', '终审发布']

export default function PipelineSteps({ currentIndex, failed }: { currentIndex: number; failed?: boolean }) {
  useTranslation()
  const idx = Math.max(0, Math.min(STEP_KEYS.length - 1, currentIndex))
  return (
    <div
      role="list"
      aria-label={t('制作流程')}
      style={{
        display: 'flex',
        alignItems: 'center',
        flexWrap: 'nowrap',
        overflowX: 'auto',
        gap: '6px 0',
        padding: '10px 20px',
        border: '1px solid var(--ac-line)',
        borderRadius: 16,
        background: 'var(--ac-card)',
        boxShadow: 'var(--ac-shadow)',
        marginBottom: 24,
      }}
    >
      {STEP_KEYS.map((key, i) => {
        const done = i < idx && !failed
        const current = i === idx
        const isFailed = current && failed
        const dotStyle: CSSProperties = {
          width: 8,
          height: 8,
          borderRadius: '50%',
          flex: 'none',
          background: isFailed ? 'var(--ac-error)' : done ? 'var(--ac-ink)' : current ? 'var(--ac-accent)' : 'var(--ac-line)',
        }
        const labelStyle: CSSProperties = {
          fontSize: 13,
          fontWeight: current ? 600 : 400,
          color: isFailed ? 'var(--ac-error)' : current ? 'var(--ac-accent)' : done ? 'var(--ac-ink)' : 'var(--ac-muted)',
          whiteSpace: 'nowrap',
        }
        return (
          <div key={key} role="listitem" style={{ display: 'flex', alignItems: 'center' }}>
            {i > 0 && (
              <span
                aria-hidden
                style={{ width: 22, height: 1, background: done ? 'var(--ac-line)' : 'var(--ac-line)', margin: '0 8px', display: 'inline-block' }}
              />
            )}
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '3px 10px', borderRadius: 999, background: isFailed ? 'color-mix(in srgb, var(--ac-error) 12%, var(--ac-card))' : current ? 'var(--ac-sel)' : 'transparent', border: isFailed ? '1px solid color-mix(in srgb, var(--ac-error) 35%, var(--ac-line))' : current ? '1px solid var(--ac-border-purple)' : '1px solid transparent' }}>
              <span style={dotStyle} />
              <span style={labelStyle}>{t(key)}</span>
            </span>
          </div>
        )
      })}
    </div>
  )
}
