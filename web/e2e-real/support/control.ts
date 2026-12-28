import { randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

import { expect } from '@playwright/test';

export interface AdvanceCommand {
  op: 'advance';
  seconds: number;
}

export interface WakeCommand {
  op: 'wake';
}

export type ControlCommand = AdvanceCommand | WakeCommand;

export interface ControlAck {
  ok: boolean;
  clock: number;
  waiters: number;
}

export function controlDir(): string {
  const value = process.env.PHASE6_CONTROL_DIR;
  if (value === undefined || value.length === 0) {
    throw new Error('PHASE6_CONTROL_DIR is required');
  }
  return value;
}

export function writeJsonAtomic(path: string, value: unknown): void {
  mkdirSync(dirname(path), { recursive: true });
  const rendered = JSON.stringify(value);
  if (rendered === undefined) {
    throw new Error(`cannot serialize JSON for ${path}`);
  }
  const temporary = `${path}.${process.pid}.${randomUUID()}.tmp`;
  writeFileSync(temporary, rendered, 'utf8');
  renameSync(temporary, path);
}

export function readJsonFile<T>(path: string): T {
  const raw: unknown = JSON.parse(readFileSync(path, 'utf8'));
  return raw as T;
}

export async function waitForFile(path: string, timeout = 15_000): Promise<void> {
  await expect
    .poll(() => existsSync(path), {
      timeout,
      message: `waiting for marker ${path}`,
    })
    .toBe(true);
}

export function signalPath(name: string): string {
  return join(controlDir(), name);
}

export function writeSignal(name: string, payload: unknown = {}): void {
  writeJsonAtomic(signalPath(name), payload);
}

export async function waitForMarker(name: string, timeout = 15_000): Promise<void> {
  await waitForFile(signalPath(name), timeout);
}

export function readMarker<T>(name: string): T {
  return readJsonFile<T>(signalPath(name));
}

export async function sendCommand(command: ControlCommand): Promise<ControlAck> {
  const id = randomUUID();
  const commandPath = join(controlDir(), `cmd-${id}.json`);
  const ackPath = join(controlDir(), `ack-${id}.json`);
  writeJsonAtomic(commandPath, command);
  await waitForFile(ackPath);
  return readJsonFile<ControlAck>(ackPath);
}

export function writeE2eReport(payload: unknown): void {
  const path = process.env.PHASE6_E2E_REPORT;
  if (path === undefined || path.length === 0) {
    throw new Error('PHASE6_E2E_REPORT is required');
  }
  writeJsonAtomic(path, payload);
}
