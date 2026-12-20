import { useState } from 'react'
import { Button, Modal, Pagination, Progress, message } from 'antd'
import { ExclamationCircleOutlined, ReloadOutlined } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'
import { getLocale, t } from '../i18n'
import { useTaskStatus, type TaskStatus } from '../hooks/useTaskStatus'

interface ProjectTaskManagerProps {
  projectId: string
  projectName?: string
}

function statusLabel(status: TaskStatus['status']) {
  switch (status) {
    case 'completed': return t('已完成')
    case 'running': return t('执行中')
    case 'failed': return t('失败')
    case 'pending': return t('等待中')
    case 'cancelled': return t('已取消')
    default: return status
  }
}

export const ProjectTaskManager: React.FC<ProjectTaskManagerProps> = ({ projectId }) => {
  useTranslation()
  const { tasks, loading, loadProjectTasks } = useTaskStatus()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [page, setPage] = useState(1)
  const projectTasks = tasks.filter(task => task.project_id === projectId)
  const activeTasks = projectTasks.filter(task => task.status === 'running' || task.status === 'pending')
  const completedTasks = projectTasks.filter(task => task.status === 'completed')
  const failedTasks = projectTasks.filter(task => task.status === 'failed')
  const currentPage = Math.min(page, Math.max(1, Math.ceil(projectTasks.length / 5)))
  const visibleTasks = projectTasks.slice((currentPage - 1) * 5, currentPage * 5)
  const selectedTask = projectTasks.find(task => task.id === selectedId) || visibleTasks[0]

  const handleRefresh = () => {
    loadProjectTasks(projectId)
    message.success(t('任务列表已刷新'))
  }

  const handleDeleteTask = (taskId: string) => {
    Modal.confirm({
      title: t('确认删除'),
      icon: <ExclamationCircleOutlined />,
      content: t('确定要删除这个任务吗？删除后无法恢复。'),
      okText: t('删除'),
      okType: 'danger',
      cancelText: t('取消'),
      onOk() { message.success(t('任务已删除: {{value1}}', { value1: taskId })) },
    })
  }

  return (
    <section className="stitch-task-manager">
      <div className="stitch-task-heading">
        <h2>{t('任务管理')}</h2>
        <Button type="primary" icon={<ReloadOutlined />} onClick={handleRefresh} loading={loading}>{t('刷新')}</Button>
      </div>
      {projectTasks.length === 0 ? (
        <div className="stitch-task-empty">{t('该项目暂无任务记录')}</div>
      ) : (
        <>
          <div className="stitch-task-metrics">
            {[
              [t('总任务数'), projectTasks.length, 'total'],
              [t('活跃任务'), activeTasks.length, 'active'],
              [t('已完成'), completedTasks.length, 'completed'],
              [t('失败任务'), failedTasks.length, 'failed'],
            ].map(([label, value, tone]) => (
              <div className={`stitch-task-metric is-${tone}`} key={label}>
                <span>{label}</span><strong>{value}</strong>
              </div>
            ))}
          </div>
          <div className="stitch-task-layout">
            <section className="stitch-task-panel">
              <header><h3>{t('任务管理')}</h3><span>{t('第 {{value1}}-{{value2}} 条，共 {{value3}} 条', { value1: (currentPage - 1) * 5 + 1, value2: Math.min(currentPage * 5, projectTasks.length), value3: projectTasks.length })}</span></header>
              <div className="stitch-task-list">
                {visibleTasks.map(task => (
                  <button type="button" key={task.id} className={`stitch-task-item${selectedTask?.id === task.id ? ' is-selected' : ''}`} onClick={() => setSelectedId(task.id)} aria-pressed={selectedTask?.id === task.id}>
                    <span className="stitch-task-item-head"><strong>{task.message || task.id}</strong><span className={`stitch-task-status is-${task.status}`}>{statusLabel(task.status)} · {Math.round(task.progress)}%</span></span>
                    <Progress percent={Math.round(task.progress)} showInfo={false} size="small" status={task.status === 'failed' ? 'exception' : 'normal'} />
                    <span className="stitch-task-item-meta"><span>{task.id}</span><time>{task.updatedAt ? new Date(task.updatedAt).toLocaleString(getLocale()) : ''}</time></span>
                  </button>
                ))}
              </div>
              {projectTasks.length > 5 && <Pagination size="small" current={currentPage} pageSize={5} total={projectTasks.length} showSizeChanger={false} onChange={next => { setPage(next); setSelectedId(null) }} />}
            </section>
            {selectedTask && (
              <section className="stitch-task-panel stitch-task-detail">
                <header><h3>{t('任务详情')}</h3><span>{selectedTask.id}</span></header>
                <div className="stitch-task-detail-stats">
                  <div><span>{t('状态')}</span><strong>{statusLabel(selectedTask.status)}</strong></div>
                  <div><span>{t('进度')}</span><strong>{Math.round(selectedTask.progress)}%</strong></div>
                </div>
                {selectedTask.message && <div className="stitch-task-message"><strong>{t('消息:')}</strong><p>{selectedTask.message}</p></div>}
                {selectedTask.error && <div className="stitch-task-message is-error" role="alert">{selectedTask.error}</div>}
                <div className="stitch-task-actions"><Button danger onClick={() => handleDeleteTask(selectedTask.id)}>{t('删除任务')}</Button></div>
              </section>
            )}
          </div>
        </>
      )}
    </section>
  )
}
