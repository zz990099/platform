import { create, fromBinary, toBinary } from '@bufbuild/protobuf';
import type { GenMessage } from '@bufbuild/protobuf/codegenv2';
import { AnySchema, EmptySchema, type Any } from '@bufbuild/protobuf/wkt';
import { describe, expect, it } from 'vitest';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

import { MoveToParamsSchema } from '../generated/command_platform/builtin_tasks/v1/move_to_pb';
import {
  GatewayErrorSchema,
  GatewayEventSchema,
} from '../generated/command_platform/web/v1/gateway_pb';
import { SubmitTaskRequestSchema } from '../generated/command_platform/tasks/v1/task_control_pb';
import { TaskStatus, TaskSummarySchema } from '../generated/command_platform/tasks/v1/task_pb';

type SampleMessage<T extends string> = {
  $typeName: T;
};

type BoundarySamples = SampleMessage<'command_platform.web.samples.v1.BoundarySamples'> & {
  revision: bigint;
  accepted?: boolean;
  label?: string;
  selection:
    | { case: 'localId'; value: string }
    | { case: 'geoId'; value: string }
    | { case: undefined; value?: undefined };
  text: string;
  items: string[];
  payload?: Any;
};

type EmptySample = SampleMessage<'command_platform.web.samples.v1.Empty'>;

interface SampleModule {
  BoundarySamplesSchema: GenMessage<BoundarySamples>;
  EmptySchema: GenMessage<EmptySample>;
}

const sampleRoot = process.env.WEB_PROTOCOL_SAMPLES_ROOT;
const sampleTypesRoot = process.env.WEB_PROTOCOL_SAMPLE_TYPES_ROOT;
const aboveSafeInteger = 9007199254740993n;
const maxUint64 = 18446744073709551615n;

function readUint8(path: string): Uint8Array {
  const bytes = readFileSync(path);
  const copied = new Uint8Array(bytes.byteLength);
  copied.set(bytes);
  return copied;
}

describe.skipIf(sampleRoot === undefined || sampleTypesRoot === undefined)(
  'Web Protocol cross-language samples',
  () => {
    it('reads Python samples and writes TypeScript samples with exact values and presence', async () => {
      if (sampleRoot === undefined || sampleTypesRoot === undefined) {
        throw new Error('sample roots are required');
      }
      const modulePath = join(
        sampleTypesRoot,
        'ts',
        'command_platform',
        'web',
        'samples',
        'v1',
        'samples_pb.ts',
      );
      const imported: unknown = await import(/* @vite-ignore */ pathToFileURL(modulePath).href);
      const samples = imported as SampleModule;
      const pythonDir = join(sampleRoot, 'python-samples');
      const typescriptDir = join(sampleRoot, 'typescript-samples');
      mkdirSync(typescriptDir, { recursive: true });

      const boundaryFalse = fromBinary(
        samples.BoundarySamplesSchema,
        readUint8(join(pythonDir, 'boundary_false.bin')),
      );
      expect(boundaryFalse.revision).toBe(aboveSafeInteger);
      expect(boundaryFalse.accepted).toBe(false);
      expect(boundaryFalse.label).toBeUndefined();
      expect(boundaryFalse.selection).toEqual({ case: 'localId', value: 'map2' });
      expect(boundaryFalse.text).toBe('你好平台🌐');
      expect(boundaryFalse.items).toEqual([]);
      expect(boundaryFalse.payload?.typeUrl).toBe(
        'type.googleapis.com/command_platform.web.samples.v1.Empty',
      );
      expect(boundaryFalse.payload?.value.byteLength).toBe(0);

      const boundaryUnset = fromBinary(
        samples.BoundarySamplesSchema,
        readUint8(join(pythonDir, 'boundary_unset.bin')),
      );
      expect(boundaryUnset.accepted).toBeUndefined();
      expect(boundaryUnset.label).toBeUndefined();
      expect(boundaryUnset.selection).toEqual({ case: undefined, value: undefined });
      expect(boundaryUnset.text).toBe('unset');
      expect(boundaryUnset.payload).toBeUndefined();

      const summary = fromBinary(TaskSummarySchema, readUint8(join(pythonDir, 'task_summary.bin')));
      expect(summary.revision).toBe(maxUint64);
      expect(summary.taskId).toBe('task-large');
      expect(summary.taskType).toBe('move_to');
      expect(summary.status).toBe(TaskStatus.RUNNING);
      expect(summary.feedback?.typeUrl).toBe('type.googleapis.com/google.protobuf.Empty');
      expect(summary.feedback?.value.byteLength).toBe(0);

      const ready = fromBinary(
        GatewayEventSchema,
        readUint8(join(pythonDir, 'gateway_event_empty.bin')),
      );
      expect(ready.eventType).toBe('ready');
      expect(ready.payload?.typeUrl).toBe('type.googleapis.com/google.protobuf.Empty');
      expect(ready.payload?.value.byteLength).toBe(0);

      const absent = fromBinary(
        GatewayEventSchema,
        readUint8(join(pythonDir, 'gateway_event_absent.bin')),
      );
      expect(absent.eventType).toBe('interaction.changed');
      expect(absent.payload).toBeUndefined();

      const gatewayError = fromBinary(
        GatewayErrorSchema,
        readUint8(join(pythonDir, 'gateway_error.bin')),
      );
      expect(gatewayError.code).toBe('INVALID_REQUEST');
      expect(gatewayError.message).toBe('请求无效');
      expect(gatewayError.field).toBe('task_type');
      expect(gatewayError.requestId).toBeUndefined();

      const submit = fromBinary(
        SubmitTaskRequestSchema,
        readUint8(join(pythonDir, 'submit_request.bin')),
      );
      expect(submit.requestId).toBe('request-sample');
      expect(submit.taskType).toBe('move_to');
      expect(submit.params?.typeUrl).toBe(
        'type.googleapis.com/command_platform.builtin_tasks.v1.MoveToParams',
      );
      const params = fromBinary(MoveToParamsSchema, submit.params?.value ?? new Uint8Array());
      expect(params.deviceId).toBe('UAV-001');
      expect(params.target?.value.case).toBe('local');
      expect(params.speedMps).toBe(1.5);

      const emptySample = create(samples.EmptySchema);
      const payloadFalse = create(AnySchema, {
        typeUrl: 'type.googleapis.com/command_platform.web.samples.v1.Empty',
        value: toBinary(samples.EmptySchema, emptySample),
      });
      const outputFalse = create(samples.BoundarySamplesSchema, {
        revision: aboveSafeInteger,
        accepted: false,
        selection: { case: 'localId', value: 'map2' },
        text: '你好平台🌐',
        items: [],
        payload: payloadFalse,
      });
      writeFileSync(
        join(typescriptDir, 'boundary_false.bin'),
        Buffer.from(toBinary(samples.BoundarySamplesSchema, outputFalse)),
      );

      const outputUnset = create(samples.BoundarySamplesSchema, {
        text: 'unset',
      });
      writeFileSync(
        join(typescriptDir, 'boundary_unset.bin'),
        Buffer.from(toBinary(samples.BoundarySamplesSchema, outputUnset)),
      );

      const summaryFeedback = create(AnySchema, {
        typeUrl: 'type.googleapis.com/google.protobuf.Empty',
        value: toBinary(EmptySchema, create(EmptySchema)),
      });
      const outputSummary = create(TaskSummarySchema, {
        taskId: 'task-大整数',
        taskType: 'move_to',
        status: TaskStatus.RUNNING,
        revision: maxUint64,
        feedback: summaryFeedback,
      });
      writeFileSync(
        join(typescriptDir, 'task_summary.bin'),
        Buffer.from(toBinary(TaskSummarySchema, outputSummary)),
      );

      const outputError = create(GatewayErrorSchema, {
        code: 'INVALID_REQUEST',
        message: '请求无效',
        field: 'task_type',
      });
      const outputEvent = create(GatewayEventSchema, {
        eventType: 'interaction.changed',
        payload: create(AnySchema, {
          typeUrl: 'type.googleapis.com/command_platform.web.v1.GatewayError',
          value: toBinary(GatewayErrorSchema, outputError),
        }),
      });
      writeFileSync(
        join(typescriptDir, 'gateway_event.bin'),
        Buffer.from(toBinary(GatewayEventSchema, outputEvent)),
      );
    });
  },
);
