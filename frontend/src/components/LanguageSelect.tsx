import { Select } from 'antd'
import { GlobalOutlined } from '@ant-design/icons'
import { useSyncExternalStore } from 'react'
import { useTranslation } from 'react-i18next'
import { getLanguagePreference, languages, setLanguage, subscribeLanguagePreference, t } from '../i18n'
import type { LanguagePreference } from '../i18n/language'

export default function LanguageSelect() {
  useTranslation()
  const preference = useSyncExternalStore(subscribeLanguagePreference, getLanguagePreference)
  return (
    <Select
      aria-label={t('界面语言')}
      title={t('界面语言')}
      value={preference}
      onChange={(value: LanguagePreference) => {
        void setLanguage(value)
      }}
      suffixIcon={<GlobalOutlined />}
      style={{ width: 150, maxWidth: '38vw' }}
      options={[{ value: 'system', label: t('跟随系统') }, ...languages]}
      popupMatchSelectWidth={200}
    />
  )
}
