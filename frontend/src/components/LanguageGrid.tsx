import { useSyncExternalStore } from 'react'
import { useTranslation } from 'react-i18next'
import { getLanguagePreference, languages, setLanguage, subscribeLanguagePreference, t } from '../i18n'
import { Section } from '../ui'

export default function LanguageGrid() {
  useTranslation()
  const preference = useSyncExternalStore(subscribeLanguagePreference, getLanguagePreference)
  const options = [{ value: 'system' as const, label: t('跟随系统') }, ...languages]
  return (
    <Section title={t('界面语言')}>
      <div className="stitch-language-grid" role="group" aria-label={t('界面语言')}>
        {options.map(option => (
          <button key={option.value} type="button" aria-pressed={preference === option.value}
            onClick={() => void setLanguage(option.value)}>
            <span>{option.label}</span>{preference === option.value && <span aria-hidden="true">✓</span>}
          </button>
        ))}
      </div>
    </Section>
  )
}
