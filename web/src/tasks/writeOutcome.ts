import { ApiError } from '../api/client';

export interface TaskWriteFailure {
  code: string;
  message: string;
  status: number;
  unknown: boolean;
}

export function classifyTaskWriteFailure(
  error: unknown,
  operation: 'submit' | 'cancel' | 'refresh',
): TaskWriteFailure {
  if (error instanceof ApiError) {
    const unknown =
      error.status === 0 || error.status === 500 || error.status === 502 || error.status === 504;
    return {
      code: error.code,
      message: error.message,
      status: error.status,
      unknown,
    };
  }

  return {
    code: 'UNKNOWN_ERROR',
    message:
      operation === 'submit'
        ? '任务提交结果未知，请人工核实'
        : operation === 'cancel'
          ? '取消请求结果未知，请刷新任务核实'
          : '结果恢复请求状态未知，请刷新任务核实',
    status: 0,
    unknown: true,
  };
}
