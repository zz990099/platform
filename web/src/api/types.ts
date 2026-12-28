export type JsonPrimitive = boolean | number | string | null;
export type JsonValue = JsonPrimitive | JsonValue[] | { [key: string]: JsonValue };
export type JsonObject = { [key: string]: JsonValue };

export interface ErrorDetail {
  code: string;
  message: string;
  field?: string;
}

export interface ErrorResponse {
  code: string;
  message: string;
  field?: string;
}

export interface PayloadErrorDetail {
  code: string;
  message: string;
  type_name?: string;
}

export interface Vector3 {
  x: number;
  y: number;
  z: number;
}

export interface Quaternion {
  x: number;
  y: number;
  z: number;
  w: number;
}

export interface LocalPosition {
  frame_id: string;
  x: number;
  y: number;
  z: number;
}

export interface GeoPosition {
  latitude: number;
  longitude: number;
  altitude: number;
}

export type Position = { local: LocalPosition; geo?: never } | { geo: GeoPosition; local?: never };

export interface Pose {
  position: Position;
  orientation?: Quaternion;
  orientation_error?: ErrorDetail;
}

export interface DeviceState {
  device_id: string;
  connected: boolean;
  observed_at?: string;
  pose?: Pose;
  battery_percent?: number;
}

export type ResourceStatus = 'FREE' | 'OCCUPIED' | 'UNKNOWN';

export interface Resource {
  status: ResourceStatus;
  owner_task_id?: string;
  ref_count?: number;
}

export interface DeviceBase {
  device_id: string;
  name: string;
  device_type: string;
  adapter_name: string;
  supported_actions: string[];
  supported_services: string[];
  supported_events: string[];
}

export interface Device extends DeviceBase {
  state?: DeviceState;
  state_error?: ErrorDetail;
  resource: Resource;
  resource_error?: ErrorDetail;
}

export interface DevicesResponse {
  devices: Device[];
}

export interface Transform {
  parent: string;
  child: string;
  translation: Vector3;
  rotation: Quaternion;
}

export interface FramesResponse {
  default_frame: string;
  transforms: Transform[];
}

export type TaskStatus =
  'PENDING' | 'RUNNING' | 'CANCELING' | 'SUCCEEDED' | 'FAILED' | 'CANCELED' | 'UNKNOWN';

export interface TaskSummary {
  task_id: string;
  task_type: string;
  status: TaskStatus;
  revision: string;
  reason?: string;
  feedback?: JsonObject;
  feedback_error?: PayloadErrorDetail;
  created_at?: string;
  started_at?: string;
  finished_at?: string;
}

export interface TaskInfo {
  summary: TaskSummary;
  params?: JsonObject;
  params_error?: PayloadErrorDetail;
  result?: JsonObject;
  result_error?: PayloadErrorDetail;
}

export interface TaskListResponse {
  tasks: TaskSummary[];
}

export interface TaskTypeInfo {
  task_type: string;
  display_name: string;
  description: string;
  params_type: string;
  feedback_type: string;
  result_type: string;
}

export interface TaskTypesResponse {
  types: TaskTypeInfo[];
}

export interface TaskFilters {
  status?: TaskStatus;
  task_type?: string;
  limit?: number;
}

export interface SubmitTaskRequest {
  request_id: string;
  task_type: string;
  params: JsonObject;
}

export interface ReadyEvent {
  type: 'ready';
  data: Record<string, never>;
}

export interface DeviceStateEvent {
  type: 'device.state';
  data: DeviceState;
}

export interface TaskStateEvent {
  type: 'task.state';
  data: TaskSummary;
}

export type GatewayEvent = ReadyEvent | DeviceStateEvent | TaskStateEvent;
