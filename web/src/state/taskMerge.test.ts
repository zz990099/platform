import { describe, expect, it } from 'vitest';

import type { TaskInfo, TaskSummary } from '../api/types';
import { makeTaskSummary } from '../test/fixtures';
import {
  applyTaskDetail,
  applyTaskList,
  applyTaskStateEvent,
  beginTaskGeneration,
  compareRevisions,
  createTaskCache,
  hasActiveTask,
  isActiveTaskStatus,
  isTerminalTaskStatus,
  mergeTaskSummary,
  parseRevision,
  removeTaskRecord,
  selectTaskRecords,
  taskRequestToken,
} from './taskMerge';

function summary(overrides: Partial<TaskSummary> = {}): TaskSummary {
  return makeTaskSummary(overrides);
}

function info(taskSummary: TaskSummary, overrides: Partial<TaskInfo> = {}): TaskInfo {
  return { summary: taskSummary, ...overrides };
}

describe('task revision and summary merge', () => {
  it('compares decimal revisions with BigInt semantics', () => {
    expect(parseRevision('9007199254740993')).toBe(9007199254740993n);
    expect(compareRevisions('9007199254740993', '9007199254740992')).toBe(1);
    expect(compareRevisions('9', '10')).toBe(-1);
    expect(compareRevisions('10', '10')).toBe(0);
    expect(() => parseRevision('01')).toThrow('invalid revision');
  });

  it('fills missing fields only at equal revision and never crosses task ids', () => {
    const current = summary({ status: 'SUCCEEDED', reason: 'DONE', feedback: { value: 1 } });
    const equal = summary({
      status: 'RUNNING',
      reason: 'OTHER',
      feedback: { value: 2 },
      finished_at: '2026-12-26T10:00:05Z',
    });
    expect(mergeTaskSummary(current, equal)).toEqual({
      ...current,
      finished_at: '2026-12-26T10:00:05Z',
    });
    expect(() =>
      mergeTaskSummary(current, summary({ task_id: 'different-task', revision: '10' })),
    ).toThrow('different task_id');
    expect(() => mergeTaskSummary(current, summary({ task_id: 'other', revision: '11' }))).toThrow(
      'different task_id',
    );
  });

  it('replaces summaries only for higher revisions and preserves detail snapshots', () => {
    let cache = createTaskCache(1);
    const first = summary({ revision: '10', feedback: { remaining: 20 } });
    cache = applyTaskStateEvent(cache, first);
    expect(cache.records[first.task_id]?.summary.feedback).toEqual({ remaining: 20 });

    const unchanged = applyTaskStateEvent(cache, summary({ revision: '9' }));
    expect(unchanged).toBe(cache);
    expect(applyTaskStateEvent(cache, summary({ revision: '10' }))).toBe(cache);

    cache = applyTaskDetail(
      cache,
      info(first, { params: { device_id: 'UAV-001' }, result: { final: true } }),
      taskRequestToken(cache),
    );
    const higher = summary({
      revision: '9007199254740993',
      status: 'SUCCEEDED',
      feedback: { remaining: 0 },
    });
    cache = applyTaskStateEvent(cache, higher);
    expect(cache.records[first.task_id]?.summary.status).toBe('SUCCEEDED');
    expect(cache.records[first.task_id]?.summary.revision).toBe('9007199254740993');
    expect(cache.records[first.task_id]?.params).toEqual({ device_id: 'UAV-001' });
    expect(cache.records[first.task_id]?.result).toEqual({ final: true });
    expect(cache.records[first.task_id]?.detailStale).toBe(true);
  });
});

describe('task detail merge', () => {
  it('ignores responses from an old connection generation', () => {
    const cache = createTaskCache(2);
    expect(applyTaskDetail(cache, info(summary()), { generation: 1, version: 0 })).toBe(cache);
  });

  it('creates records, fills same-revision gaps, and marks lagging details stale', () => {
    let cache = createTaskCache(1);
    const terminal = summary({
      revision: '10',
      status: 'SUCCEEDED',
      feedback: { remaining: 0 },
    });
    cache = applyTaskDetail(cache, info(terminal), taskRequestToken(cache));
    expect(cache.records[terminal.task_id]?.detailRevision).toBe('10');

    cache = applyTaskDetail(
      cache,
      info(
        summary({
          revision: '10',
          status: 'RUNNING',
          finished_at: '2026-12-26T10:00:05Z',
        }),
        {
          params: { device_id: 'UAV-001' },
          result: { final: true },
        },
      ),
      taskRequestToken(cache),
    );
    expect(cache.records[terminal.task_id]?.summary.status).toBe('SUCCEEDED');
    expect(cache.records[terminal.task_id]?.summary.finished_at).toBe('2026-12-26T10:00:05Z');
    expect(cache.records[terminal.task_id]?.params).toEqual({ device_id: 'UAV-001' });
    expect(cache.records[terminal.task_id]?.result).toEqual({ final: true });

    cache = applyTaskDetail(
      cache,
      info(terminal, {
        params: { device_id: 'changed' },
        result: { final: true },
      }),
      taskRequestToken(cache),
    );
    expect(cache.records[terminal.task_id]?.params).toEqual({ device_id: 'UAV-001' });
    expect(cache.records[terminal.task_id]?.result).toEqual({ final: true });
    expect(cache.records[terminal.task_id]?.detailStale).toBe(false);

    const stale = applyTaskDetail(
      cache,
      info(summary({ revision: '9', status: 'RUNNING' }), {
        result: { stale: true },
      }),
      taskRequestToken(cache),
    );
    expect(stale.records[terminal.task_id]?.summary.status).toBe('SUCCEEDED');
    expect(stale.records[terminal.task_id]?.result).toEqual({ final: true });
    expect(stale.records[terminal.task_id]?.detailStale).toBe(true);
  });

  it('accepts higher-revision details and preserves immutable params', () => {
    let cache = createTaskCache(1);
    const first = summary({ revision: '10' });
    cache = applyTaskDetail(
      cache,
      info(first, {
        params: { device_id: 'UAV-001' },
        params_error: { code: 'BAD', message: 'old' },
      }),
      taskRequestToken(cache),
    );
    const newer = summary({ revision: '11', status: 'SUCCEEDED' });
    cache = applyTaskDetail(
      cache,
      info(newer, {
        params: { device_id: 'replacement' },
        result: { final: 20 },
        result_error: { code: 'RESULT_ERROR', message: 'bad result' },
      }),
      taskRequestToken(cache),
    );
    expect(cache.records[first.task_id]?.summary.revision).toBe('11');
    expect(cache.records[first.task_id]?.params).toEqual({ device_id: 'UAV-001' });
    expect(cache.records[first.task_id]?.paramsError).toBeNull();
    expect(cache.records[first.task_id]?.result).toEqual({ final: 20 });
    expect(cache.records[first.task_id]?.resultError).toBeNull();

    const errorOnly = applyTaskDetail(
      createTaskCache(1),
      info(summary({ task_id: 'task-error', revision: '1' }), {
        params_error: { code: 'NO_PARAMS', message: 'unavailable' },
        result_error: { code: 'NO_RESULT', message: 'unavailable' },
      }),
      { generation: 1, version: 0 },
    );
    expect(errorOnly.records['task-error']?.paramsError?.code).toBe('NO_PARAMS');
    expect(errorOnly.records['task-error']?.resultError?.code).toBe('NO_RESULT');
  });
});

describe('task list merge', () => {
  it('merges revisions and prunes only complete lists without concurrent events', () => {
    let cache = createTaskCache(1);
    const taskA = summary({ task_id: 'task-a', revision: '10', status: 'RUNNING' });
    cache = applyTaskList(cache, [taskA], taskRequestToken(cache), { complete: true });
    expect(cache.records['task-a']?.summary.revision).toBe('10');

    cache = applyTaskList(
      cache,
      [summary({ task_id: 'task-a', revision: '9', status: 'FAILED' })],
      taskRequestToken(cache),
      { complete: true },
    );
    expect(cache.records['task-a']?.summary.status).toBe('RUNNING');

    const requestToken = taskRequestToken(cache);
    cache = applyTaskStateEvent(
      cache,
      summary({ task_id: 'task-b', revision: '1', status: 'PENDING' }),
    );
    cache = applyTaskList(cache, [taskA], requestToken, { complete: true });
    expect(cache.records['task-b']).toBeDefined();

    cache = applyTaskList(cache, [taskA], taskRequestToken(cache), { complete: true });
    expect(cache.records['task-b']).toBeUndefined();
  });

  it('does not prune filtered/limited results, ignores old generations, and selects views', () => {
    let cache = createTaskCache(2);
    const running = summary({
      task_id: 'task-running',
      revision: '2',
      status: 'RUNNING',
      created_at: '2026-12-26T10:00:10Z',
    });
    const finished = summary({
      task_id: 'task-finished',
      revision: '3',
      status: 'SUCCEEDED',
      created_at: '2026-12-26T10:00:20Z',
    });
    cache = applyTaskList(cache, [running, finished], taskRequestToken(cache), {
      complete: false,
    });
    cache = applyTaskList(
      cache,
      [summary({ task_id: 'task-running', revision: '4', status: 'RUNNING' })],
      taskRequestToken(cache),
      { complete: false },
    );
    expect(cache.records['task-finished']).toBeDefined();
    expect(cache.records['task-running']?.summary.revision).toBe('4');

    const before = cache;
    cache = applyTaskList(cache, [], { generation: 1, version: 0 }, { complete: true });
    expect(cache).toBe(before);

    expect(selectTaskRecords(cache)).toHaveLength(2);
    expect(selectTaskRecords(cache, { status: 'SUCCEEDED' }).map((r) => r.summary.task_id)).toEqual(
      ['task-finished'],
    );
    expect(selectTaskRecords(cache, { limit: 1 })[0]?.summary.task_id).toBe('task-finished');
    expect(
      selectTaskRecords(cache, { task_type: 'move_to' }).every(
        (record) => record.summary.task_type === 'move_to',
      ),
    ).toBe(true);
  });

  it('removes records and detects active tasks', () => {
    let cache = applyTaskStateEvent(
      createTaskCache(1),
      summary({ task_id: 'task-1', status: 'RUNNING' }),
    );
    expect(hasActiveTask(cache)).toBe(true);
    expect(removeTaskRecord(cache, 'missing')).toBe(cache);
    cache = removeTaskRecord(cache, 'task-1');
    expect(cache.records['task-1']).toBeUndefined();
    expect(hasActiveTask(cache)).toBe(false);
  });

  it('begins new generations, classifies statuses, and exposes request tokens', () => {
    const cache = createTaskCache(1);
    expect(beginTaskGeneration(cache, 1)).toBe(cache);
    const next = beginTaskGeneration(cache, 2);
    expect(next.generation).toBe(2);
    expect(next.lastMutationVersion).toEqual({});
    expect(taskRequestToken(next)).toEqual({ generation: 2, version: 1 });

    expect(isTerminalTaskStatus('SUCCEEDED')).toBe(true);
    expect(isTerminalTaskStatus('FAILED')).toBe(true);
    expect(isTerminalTaskStatus('CANCELED')).toBe(true);
    expect(isTerminalTaskStatus('UNKNOWN')).toBe(true);
    expect(isTerminalTaskStatus('RUNNING')).toBe(false);
    expect(isActiveTaskStatus('PENDING')).toBe(true);
    expect(isActiveTaskStatus('CANCELING')).toBe(true);
    expect(isActiveTaskStatus('UNKNOWN')).toBe(false);
  });
});
