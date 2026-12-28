import type {
  JsonObject,
  PayloadErrorDetail,
  TaskFilters,
  TaskInfo,
  TaskStatus,
  TaskSummary,
} from '../api/types';

const REVISION_PATTERN = /^(0|[1-9][0-9]*)$/;

export interface TaskRecord {
  summary: TaskSummary;
  params: JsonObject | null;
  paramsError: PayloadErrorDetail | null;
  result: JsonObject | null;
  resultError: PayloadErrorDetail | null;
  detailRevision: string | null;
  detailStale: boolean;
}

export interface TaskCache {
  generation: number;
  version: number;
  records: Record<string, TaskRecord>;
  lastMutationVersion: Record<string, number>;
}

export interface CacheRequestToken {
  generation: number;
  version: number;
}

function hasOwn(record: Readonly<Record<string, unknown>>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(record, key);
}

export function parseRevision(value: string): bigint {
  if (!REVISION_PATTERN.test(value)) {
    throw new Error(`invalid revision: ${value}`);
  }
  return BigInt(value);
}

export function compareRevisions(left: string, right: string): -1 | 0 | 1 {
  const leftValue = parseRevision(left);
  const rightValue = parseRevision(right);
  if (leftValue < rightValue) {
    return -1;
  }
  if (leftValue > rightValue) {
    return 1;
  }
  return 0;
}

export function isTerminalTaskStatus(status: TaskStatus): boolean {
  return (
    status === 'SUCCEEDED' || status === 'FAILED' || status === 'CANCELED' || status === 'UNKNOWN'
  );
}

export function isActiveTaskStatus(status: TaskStatus): boolean {
  return status === 'PENDING' || status === 'RUNNING' || status === 'CANCELING';
}

export function createTaskCache(generation = 0): TaskCache {
  return {
    generation,
    version: 0,
    records: {},
    lastMutationVersion: {},
  };
}

export function beginTaskGeneration(cache: TaskCache, generation: number): TaskCache {
  if (cache.generation === generation) {
    return cache;
  }
  return {
    ...cache,
    generation,
    version: cache.version + 1,
    lastMutationVersion: {},
  };
}

export function taskRequestToken(cache: TaskCache): CacheRequestToken {
  return { generation: cache.generation, version: cache.version };
}

function createRecord(info: TaskInfo): TaskRecord {
  return {
    summary: info.summary,
    params: info.params ?? null,
    paramsError: info.params_error ?? null,
    result: info.result ?? null,
    resultError: info.result_error ?? null,
    detailRevision: info.summary.revision,
    detailStale: false,
  };
}

export function mergeTaskSummary(current: TaskSummary, incoming: TaskSummary): TaskSummary {
  if (current.task_id !== incoming.task_id) {
    throw new Error('cannot merge summaries for different task_id values');
  }
  const comparison = compareRevisions(incoming.revision, current.revision);
  if (comparison > 0) {
    return { ...incoming };
  }
  if (comparison < 0) {
    return current;
  }
  return {
    ...current,
    reason: current.reason ?? incoming.reason,
    feedback: current.feedback ?? incoming.feedback,
    feedback_error: current.feedback_error ?? incoming.feedback_error,
    created_at: current.created_at ?? incoming.created_at,
    started_at: current.started_at ?? incoming.started_at,
    finished_at: current.finished_at ?? incoming.finished_at,
  };
}

export function applyTaskStateEvent(cache: TaskCache, summary: TaskSummary): TaskCache {
  if (!hasOwn(cache.records, summary.task_id)) {
    const version = cache.version + 1;
    return {
      ...cache,
      version,
      records: {
        ...cache.records,
        [summary.task_id]: {
          summary,
          params: null,
          paramsError: null,
          result: null,
          resultError: null,
          detailRevision: null,
          detailStale: false,
        },
      },
      lastMutationVersion: {
        ...cache.lastMutationVersion,
        [summary.task_id]: version,
      },
    };
  }

  const existing = cache.records[summary.task_id];
  if (existing === undefined) {
    throw new Error('task record disappeared during merge');
  }
  if (compareRevisions(summary.revision, existing.summary.revision) <= 0) {
    return cache;
  }

  const version = cache.version + 1;
  const detailStale =
    existing.detailRevision !== null &&
    compareRevisions(existing.detailRevision, summary.revision) < 0
      ? true
      : existing.detailStale;
  return {
    ...cache,
    version,
    records: {
      ...cache.records,
      [summary.task_id]: {
        ...existing,
        summary: mergeTaskSummary(existing.summary, summary),
        detailStale,
      },
    },
    lastMutationVersion: {
      ...cache.lastMutationVersion,
      [summary.task_id]: version,
    },
  };
}

export function applyTaskDetail(
  cache: TaskCache,
  info: TaskInfo,
  token: CacheRequestToken,
): TaskCache {
  if (token.generation !== cache.generation) {
    return cache;
  }

  const taskId = info.summary.task_id;
  if (!hasOwn(cache.records, taskId)) {
    const version = cache.version + 1;
    return {
      ...cache,
      version,
      records: {
        ...cache.records,
        [taskId]: createRecord(info),
      },
    };
  }

  const existing = cache.records[taskId];
  if (existing === undefined) {
    throw new Error('task record disappeared during detail merge');
  }
  const comparison = compareRevisions(info.summary.revision, existing.summary.revision);
  if (comparison < 0) {
    return {
      ...cache,
      records: {
        ...cache.records,
        [taskId]: {
          ...existing,
          detailStale: true,
        },
      },
    };
  }

  const version = cache.version + 1;
  if (comparison === 0) {
    return {
      ...cache,
      version,
      records: {
        ...cache.records,
        [taskId]: {
          summary: mergeTaskSummary(existing.summary, info.summary),
          params: existing.params ?? info.params ?? null,
          paramsError:
            existing.params !== null || info.params !== undefined
              ? null
              : (existing.paramsError ?? info.params_error ?? null),
          result: existing.result ?? info.result ?? null,
          resultError:
            existing.result !== null || info.result !== undefined
              ? null
              : (existing.resultError ?? info.result_error ?? null),
          detailRevision: existing.detailRevision ?? info.summary.revision,
          detailStale: false,
        },
      },
    };
  }

  return {
    ...cache,
    version,
    records: {
      ...cache.records,
      [taskId]: {
        summary: info.summary,
        params: existing.params ?? info.params ?? null,
        paramsError:
          existing.params !== null || info.params !== undefined
            ? null
            : (info.params_error ?? existing.paramsError),
        result: info.result ?? existing.result,
        resultError:
          info.result !== undefined || existing.result !== null
            ? null
            : (info.result_error ?? existing.resultError),
        detailRevision: info.summary.revision,
        detailStale: false,
      },
    },
  };
}

export function applyTaskList(
  cache: TaskCache,
  summaries: readonly TaskSummary[],
  token: CacheRequestToken,
  options: { complete: boolean },
): TaskCache {
  if (token.generation !== cache.generation) {
    return cache;
  }

  const concurrentIds = Object.entries(cache.lastMutationVersion)
    .filter(([, version]) => version > token.version)
    .map(([taskId]) => taskId);
  const records: Record<string, TaskRecord> = { ...cache.records };
  const incomingIds = new Set<string>();

  for (const summary of summaries) {
    incomingIds.add(summary.task_id);
    const existing = hasOwn(records, summary.task_id) ? records[summary.task_id] : undefined;
    if (existing === undefined) {
      records[summary.task_id] = {
        summary,
        params: null,
        paramsError: null,
        result: null,
        resultError: null,
        detailRevision: null,
        detailStale: false,
      };
      continue;
    }

    const comparison = compareRevisions(summary.revision, existing.summary.revision);
    if (comparison < 0) {
      continue;
    }
    const detailStale =
      existing.detailRevision !== null &&
      compareRevisions(existing.detailRevision, summary.revision) < 0
        ? true
        : existing.detailStale;
    records[summary.task_id] = {
      ...existing,
      summary: mergeTaskSummary(existing.summary, summary),
      detailStale,
    };
  }

  if (options.complete && concurrentIds.length === 0) {
    for (const taskId of Object.keys(records)) {
      if (!incomingIds.has(taskId)) {
        delete records[taskId];
      }
    }
  }

  return {
    ...cache,
    version: cache.version + 1,
    records,
  };
}

export function removeTaskRecord(cache: TaskCache, taskId: string): TaskCache {
  if (!hasOwn(cache.records, taskId)) {
    return cache;
  }
  const records = { ...cache.records };
  delete records[taskId];
  const lastMutationVersion = { ...cache.lastMutationVersion };
  delete lastMutationVersion[taskId];
  return {
    ...cache,
    version: cache.version + 1,
    records,
    lastMutationVersion,
  };
}

export function selectTaskRecords(cache: TaskCache, filters: TaskFilters = {}): TaskRecord[] {
  const records = Object.values(cache.records)
    .filter((record) => {
      if (filters.status !== undefined && record.summary.status !== filters.status) {
        return false;
      }
      if (filters.task_type !== undefined && record.summary.task_type !== filters.task_type) {
        return false;
      }
      return true;
    })
    .sort((left, right) => {
      const leftTime =
        left.summary.created_at === undefined ? 0 : Date.parse(left.summary.created_at);
      const rightTime =
        right.summary.created_at === undefined ? 0 : Date.parse(right.summary.created_at);
      if (leftTime !== rightTime) {
        return rightTime - leftTime;
      }
      return left.summary.task_id.localeCompare(right.summary.task_id);
    });

  if (filters.limit !== undefined && filters.limit > 0) {
    return records.slice(0, filters.limit);
  }
  return records;
}

export function hasActiveTask(cache: TaskCache): boolean {
  return Object.values(cache.records).some((record) => isActiveTaskStatus(record.summary.status));
}
