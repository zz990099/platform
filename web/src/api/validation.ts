import type {
  Device,
  DeviceState,
  DevicesResponse,
  ErrorDetail,
  ErrorResponse,
  FramesResponse,
  GatewayEvent,
  GeoPosition,
  JsonObject,
  JsonValue,
  LocalPosition,
  PayloadErrorDetail,
  Pose,
  Quaternion,
  Resource,
  ResourceStatus,
  TaskInfo,
  TaskListResponse,
  TaskStatus,
  TaskSummary,
  TaskTypeInfo,
  TaskTypesResponse,
  Transform,
  Vector3,
} from './types';

type UnknownRecord = Record<string, unknown>;

const REVISION_PATTERN = /^(0|[1-9][0-9]*)$/;
const UINT64_MAX = 0xffffffffffffffffn;
const TASK_STATUSES: readonly TaskStatus[] = [
  'PENDING',
  'RUNNING',
  'CANCELING',
  'SUCCEEDED',
  'FAILED',
  'CANCELED',
  'UNKNOWN',
];
const RESOURCE_STATUSES: readonly ResourceStatus[] = ['FREE', 'OCCUPIED', 'UNKNOWN'];

export class PayloadValidationError extends Error {
  public constructor(
    public readonly path: string,
    message: string,
  ) {
    super(`${path}: ${message}`);
    this.name = 'PayloadValidationError';
  }
}

function fail(path: string, message: string): never {
  throw new PayloadValidationError(path, message);
}

function isRecord(value: unknown): value is UnknownRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseRecord(value: unknown, path: string): UnknownRecord {
  if (!isRecord(value)) {
    fail(path, 'must be an object');
  }
  return value;
}

function parseString(value: unknown, path: string, allowEmpty = false): string {
  if (typeof value !== 'string' || (!allowEmpty && value.trim().length === 0)) {
    fail(path, 'must be a non-empty string');
  }
  return value;
}

function parseOptionalString(value: unknown, path: string, allowEmpty = false): string | undefined {
  return value === undefined ? undefined : parseString(value, path, allowEmpty);
}

function parseFiniteNumber(value: unknown, path: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    fail(path, 'must be a finite number');
  }
  return value;
}

function parseBoolean(value: unknown, path: string): boolean {
  if (typeof value !== 'boolean') {
    fail(path, 'must be a boolean');
  }
  return value;
}

function parseArray<T>(
  value: unknown,
  path: string,
  item: (value: unknown, path: string) => T,
): T[] {
  if (!Array.isArray(value)) {
    fail(path, 'must be an array');
  }
  return value.map((entry, index) => item(entry, `${path}[${index}]`));
}

function parseStringArray(value: unknown, path: string): string[] {
  return parseArray(value, path, (entry, entryPath) => parseString(entry, entryPath));
}

function parseTimestamp(value: unknown, path: string): string {
  const text = parseString(value, path);
  if (Number.isNaN(Date.parse(text))) {
    fail(path, 'must be an RFC 3339 timestamp');
  }
  return text;
}

function parseOptionalTimestamp(value: unknown, path: string): string | undefined {
  return value === undefined ? undefined : parseTimestamp(value, path);
}

function parseRevisionString(value: unknown, path: string): string {
  const text = parseString(value, path);
  if (!REVISION_PATTERN.test(text) || BigInt(text) > UINT64_MAX) {
    fail(path, 'must be a canonical uint64 decimal string');
  }
  return text;
}

function parseVector3(value: unknown, path: string): Vector3 {
  const record = parseRecord(value, path);
  return {
    x: parseFiniteNumber(record['x'], `${path}.x`),
    y: parseFiniteNumber(record['y'], `${path}.y`),
    z: parseFiniteNumber(record['z'], `${path}.z`),
  };
}

function parseQuaternion(value: unknown, path: string): Quaternion {
  const record = parseRecord(value, path);
  return {
    x: parseFiniteNumber(record['x'], `${path}.x`),
    y: parseFiniteNumber(record['y'], `${path}.y`),
    z: parseFiniteNumber(record['z'], `${path}.z`),
    w: parseFiniteNumber(record['w'], `${path}.w`),
  };
}

function parseLocalPosition(value: unknown, path: string): LocalPosition {
  const record = parseRecord(value, path);
  return {
    frame_id: parseString(record['frame_id'], `${path}.frame_id`),
    x: parseFiniteNumber(record['x'], `${path}.x`),
    y: parseFiniteNumber(record['y'], `${path}.y`),
    z: parseFiniteNumber(record['z'], `${path}.z`),
  };
}

function parseGeoPosition(value: unknown, path: string): GeoPosition {
  const record = parseRecord(value, path);
  return {
    latitude: parseFiniteNumber(record['latitude'], `${path}.latitude`),
    longitude: parseFiniteNumber(record['longitude'], `${path}.longitude`),
    altitude: parseFiniteNumber(record['altitude'], `${path}.altitude`),
  };
}

function parseErrorDetail(value: unknown, path: string): ErrorDetail {
  const record = parseRecord(value, path);
  const field = parseOptionalString(record['field'], `${path}.field`);
  return {
    code: parseString(record['code'], `${path}.code`),
    message: parseString(record['message'], `${path}.message`),
    ...(field === undefined ? {} : { field }),
  };
}

function parseOptionalErrorDetail(value: unknown, path: string): ErrorDetail | undefined {
  return value === undefined ? undefined : parseErrorDetail(value, path);
}

function parsePayloadErrorDetail(value: unknown, path: string): PayloadErrorDetail {
  const record = parseRecord(value, path);
  const typeName = parseOptionalString(record['type_name'], `${path}.type_name`);
  return {
    code: parseString(record['code'], `${path}.code`),
    message: parseString(record['message'], `${path}.message`),
    ...(typeName === undefined ? {} : { type_name: typeName }),
  };
}

function parseOptionalPayloadError(value: unknown, path: string): PayloadErrorDetail | undefined {
  return value === undefined ? undefined : parsePayloadErrorDetail(value, path);
}

function parseJsonValue(value: unknown, path: string): JsonValue {
  if (
    value === null ||
    typeof value === 'boolean' ||
    typeof value === 'string' ||
    (typeof value === 'number' && Number.isFinite(value))
  ) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((entry, index) => parseJsonValue(entry, `${path}[${index}]`));
  }
  if (isRecord(value)) {
    const result: JsonObject = {};
    for (const [key, entry] of Object.entries(value)) {
      result[key] = parseJsonValue(entry, `${path}.${key}`);
    }
    return result;
  }
  fail(path, 'must contain only finite JSON values');
}

export function parseJsonObject(value: unknown, path = '$'): JsonObject {
  const record = parseRecord(value, path);
  const result: JsonObject = {};
  for (const [key, entry] of Object.entries(record)) {
    result[key] = parseJsonValue(entry, `${path}.${key}`);
  }
  return result;
}

function parsePosition(value: unknown, path: string): Pose['position'] {
  const record = parseRecord(value, path);
  const hasLocal = record['local'] !== undefined;
  const hasGeo = record['geo'] !== undefined;
  if (hasLocal === hasGeo) {
    fail(path, 'must contain exactly one of local or geo');
  }
  if (hasLocal) {
    return { local: parseLocalPosition(record['local'], `${path}.local`) };
  }
  return { geo: parseGeoPosition(record['geo'], `${path}.geo`) };
}

function parsePose(value: unknown, path: string): Pose {
  const record = parseRecord(value, path);
  const orientation =
    record['orientation'] === undefined
      ? undefined
      : parseQuaternion(record['orientation'], `${path}.orientation`);
  const orientationError = parseOptionalErrorDetail(
    record['orientation_error'],
    `${path}.orientation_error`,
  );
  if (orientation !== undefined && orientationError !== undefined) {
    fail(path, 'orientation and orientation_error cannot both be present');
  }
  return {
    position: parsePosition(record['position'], `${path}.position`),
    ...(orientation === undefined ? {} : { orientation }),
    ...(orientationError === undefined ? {} : { orientation_error: orientationError }),
  };
}

export function parseDeviceState(value: unknown, path = '$'): DeviceState {
  const record = parseRecord(value, path);
  const observedAt = parseOptionalTimestamp(record['observed_at'], `${path}.observed_at`);
  const battery =
    record['battery_percent'] === undefined
      ? undefined
      : parseFiniteNumber(record['battery_percent'], `${path}.battery_percent`);
  return {
    device_id: parseString(record['device_id'], `${path}.device_id`),
    connected: parseBoolean(record['connected'], `${path}.connected`),
    ...(observedAt === undefined ? {} : { observed_at: observedAt }),
    ...(record['pose'] === undefined ? {} : { pose: parsePose(record['pose'], `${path}.pose`) }),
    ...(battery === undefined ? {} : { battery_percent: battery }),
  };
}

function parseResource(value: unknown, path: string): Resource {
  const record = parseRecord(value, path);
  const status = parseString(record['status'], `${path}.status`) as ResourceStatus;
  if (!RESOURCE_STATUSES.includes(status)) {
    fail(`${path}.status`, 'must be FREE, OCCUPIED, or UNKNOWN');
  }
  const owner = parseOptionalString(record['owner_task_id'], `${path}.owner_task_id`);
  const refCount =
    record['ref_count'] === undefined
      ? undefined
      : parseFiniteNumber(record['ref_count'], `${path}.ref_count`);
  if (status === 'OCCUPIED') {
    if (owner === undefined || refCount === undefined) {
      fail(path, 'OCCUPIED resource requires owner_task_id and ref_count');
    }
    if (!Number.isInteger(refCount) || refCount <= 0) {
      fail(`${path}.ref_count`, 'must be a positive integer');
    }
    return { status, owner_task_id: owner, ref_count: refCount };
  }
  if (owner !== undefined || refCount !== undefined) {
    fail(path, `${status} resource cannot include occupancy details`);
  }
  return { status };
}

export function parseDevice(value: unknown, path = '$'): Device {
  const record = parseRecord(value, path);
  const stateError = parseOptionalErrorDetail(record['state_error'], `${path}.state_error`);
  const resourceError = parseOptionalErrorDetail(
    record['resource_error'],
    `${path}.resource_error`,
  );
  return {
    device_id: parseString(record['device_id'], `${path}.device_id`),
    name: parseString(record['name'], `${path}.name`, true),
    device_type: parseString(record['device_type'], `${path}.device_type`),
    adapter_name: parseString(record['adapter_name'], `${path}.adapter_name`),
    supported_actions: parseStringArray(record['supported_actions'], `${path}.supported_actions`),
    supported_services: parseStringArray(
      record['supported_services'],
      `${path}.supported_services`,
    ),
    supported_events: parseStringArray(record['supported_events'], `${path}.supported_events`),
    ...(record['state'] === undefined
      ? {}
      : { state: parseDeviceState(record['state'], `${path}.state`) }),
    ...(stateError === undefined ? {} : { state_error: stateError }),
    resource: parseResource(record['resource'], `${path}.resource`),
    ...(resourceError === undefined ? {} : { resource_error: resourceError }),
  };
}

export function parseDevicesResponse(value: unknown, path = '$'): DevicesResponse {
  const record = parseRecord(value, path);
  return {
    devices: parseArray(record['devices'], `${path}.devices`, parseDevice),
  };
}

function parseTransform(value: unknown, path: string): Transform {
  const record = parseRecord(value, path);
  return {
    parent: parseString(record['parent'], `${path}.parent`),
    child: parseString(record['child'], `${path}.child`),
    translation: parseVector3(record['translation'], `${path}.translation`),
    rotation: parseQuaternion(record['rotation'], `${path}.rotation`),
  };
}

export function parseFramesResponse(value: unknown, path = '$'): FramesResponse {
  const record = parseRecord(value, path);
  return {
    default_frame: parseString(record['default_frame'], `${path}.default_frame`),
    transforms: parseArray(record['transforms'], `${path}.transforms`, parseTransform),
  };
}

function parseTaskStatus(value: unknown, path: string): TaskStatus {
  const status = parseString(value, path) as TaskStatus;
  if (!TASK_STATUSES.includes(status)) {
    fail(path, 'must be a known TaskStatus');
  }
  return status;
}

export function parseTaskSummary(value: unknown, path = '$'): TaskSummary {
  const record = parseRecord(value, path);
  const reason = parseOptionalString(record['reason'], `${path}.reason`);
  const feedback =
    record['feedback'] === undefined
      ? undefined
      : parseJsonObject(record['feedback'], `${path}.feedback`);
  const feedbackError = parseOptionalPayloadError(
    record['feedback_error'],
    `${path}.feedback_error`,
  );
  if (feedback !== undefined && feedbackError !== undefined) {
    fail(path, 'feedback and feedback_error cannot both be present');
  }
  const createdAt = parseOptionalTimestamp(record['created_at'], `${path}.created_at`);
  const startedAt = parseOptionalTimestamp(record['started_at'], `${path}.started_at`);
  const finishedAt = parseOptionalTimestamp(record['finished_at'], `${path}.finished_at`);
  return {
    task_id: parseString(record['task_id'], `${path}.task_id`),
    task_type: parseString(record['task_type'], `${path}.task_type`),
    status: parseTaskStatus(record['status'], `${path}.status`),
    revision: parseRevisionString(record['revision'], `${path}.revision`),
    ...(reason === undefined ? {} : { reason }),
    ...(feedback === undefined ? {} : { feedback }),
    ...(feedbackError === undefined ? {} : { feedback_error: feedbackError }),
    ...(createdAt === undefined ? {} : { created_at: createdAt }),
    ...(startedAt === undefined ? {} : { started_at: startedAt }),
    ...(finishedAt === undefined ? {} : { finished_at: finishedAt }),
  };
}

export function parseTaskInfo(value: unknown, path = '$'): TaskInfo {
  const record = parseRecord(value, path);
  const params =
    record['params'] === undefined
      ? undefined
      : parseJsonObject(record['params'], `${path}.params`);
  const paramsError = parseOptionalPayloadError(record['params_error'], `${path}.params_error`);
  const result =
    record['result'] === undefined
      ? undefined
      : parseJsonObject(record['result'], `${path}.result`);
  const resultError = parseOptionalPayloadError(record['result_error'], `${path}.result_error`);
  if (params !== undefined && paramsError !== undefined) {
    fail(path, 'params and params_error cannot both be present');
  }
  if (result !== undefined && resultError !== undefined) {
    fail(path, 'result and result_error cannot both be present');
  }
  return {
    summary: parseTaskSummary(record['summary'], `${path}.summary`),
    ...(params === undefined ? {} : { params }),
    ...(paramsError === undefined ? {} : { params_error: paramsError }),
    ...(result === undefined ? {} : { result }),
    ...(resultError === undefined ? {} : { result_error: resultError }),
  };
}

export function parseTaskListResponse(value: unknown, path = '$'): TaskListResponse {
  const record = parseRecord(value, path);
  return {
    tasks: parseArray(record['tasks'], `${path}.tasks`, parseTaskSummary),
  };
}

function parseTaskTypeInfo(value: unknown, path: string): TaskTypeInfo {
  const record = parseRecord(value, path);
  return {
    task_type: parseString(record['task_type'], `${path}.task_type`),
    display_name: parseString(record['display_name'], `${path}.display_name`),
    description: parseString(record['description'], `${path}.description`, true),
    params_type: parseString(record['params_type'], `${path}.params_type`, true),
    feedback_type: parseString(record['feedback_type'], `${path}.feedback_type`, true),
    result_type: parseString(record['result_type'], `${path}.result_type`, true),
  };
}

export function parseTaskTypesResponse(value: unknown, path = '$'): TaskTypesResponse {
  const record = parseRecord(value, path);
  return {
    types: parseArray(record['types'], `${path}.types`, parseTaskTypeInfo),
  };
}

export function parseErrorResponse(value: unknown, path = '$'): ErrorResponse {
  const record = parseRecord(value, path);
  const field = parseOptionalString(record['field'], `${path}.field`);
  return {
    code: parseString(record['code'], `${path}.code`),
    message: parseString(record['message'], `${path}.message`),
    ...(field === undefined ? {} : { field }),
  };
}

export function parseGatewayEvent(value: unknown, path = '$'): GatewayEvent {
  const record = parseRecord(value, path);
  const type = parseString(record['type'], `${path}.type`);
  if (type === 'ready') {
    parseRecord(record['data'], `${path}.data`);
    return { type: 'ready', data: {} };
  }
  if (type === 'device.state') {
    return {
      type: 'device.state',
      data: parseDeviceState(record['data'], `${path}.data`),
    };
  }
  if (type === 'task.state') {
    return {
      type: 'task.state',
      data: parseTaskSummary(record['data'], `${path}.data`),
    };
  }
  fail(`${path}.type`, 'must be ready, device.state, or task.state');
}
