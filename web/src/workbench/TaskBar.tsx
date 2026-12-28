import { Alert, Empty, Segmented, Tag, Typography } from 'antd';
import { useState } from 'react';

import type { TaskRecord } from '../state/taskMerge';
import { taskMatchesFilter, taskStatusColor, type TaskFilter } from './labels';

export interface TaskBarProps {
  tasks: TaskRecord[];
  error: boolean;
  selectedTaskId: string | null;
  onSelect: (taskId: string) => void;
}

const FILTER_OPTIONS: { label: string; value: TaskFilter }[] = [
  { label: '全部', value: 'all' },
  { label: '活动', value: 'active' },
  { label: '终态', value: 'terminal' },
  { label: '未知', value: 'unknown' },
];

export function TaskBar({ tasks, error, selectedTaskId, onSelect }: TaskBarProps) {
  const [filter, setFilter] = useState<TaskFilter>('all');
  const visibleTasks = tasks.filter((task) => taskMatchesFilter(task.summary.status, filter));

  return (
    <section className="task-bar" aria-label="最近任务">
      <div className="task-bar-header">
        <Typography.Title level={5}>最近任务</Typography.Title>
        <Segmented
          aria-label="任务筛选"
          options={FILTER_OPTIONS}
          value={filter}
          onChange={(value) => setFilter(value)}
        />
      </div>
      {error ? <Alert type="warning" showIcon message="任务列表更新失败" /> : null}
      {tasks.length === 0 && error ? (
        <Alert type="error" showIcon message="任务列表不可用" />
      ) : tasks.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无任务" />
      ) : visibleTasks.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的任务" />
      ) : (
        <div className="task-items">
          {visibleTasks.map((task) => (
            <button
              key={task.summary.task_id}
              type="button"
              className={`task-card${
                task.summary.task_id === selectedTaskId ? ' task-card-selected' : ''
              }`}
              aria-pressed={task.summary.task_id === selectedTaskId}
              onClick={() => onSelect(task.summary.task_id)}
            >
              <Tag color={taskStatusColor(task.summary.status)}>{task.summary.status}</Tag>
              <span className="task-id">{task.summary.task_id}</span>
              <span>{task.summary.task_type}</span>
              <span>rev {task.summary.revision}</span>
              {task.summary.reason === undefined ? null : (
                <span className="task-reason">{task.summary.reason}</span>
              )}
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
