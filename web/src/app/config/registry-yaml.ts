import { parse, stringify } from 'yaml';

import type { RegistryRecord } from '../api/api-client';
import type { RegistryCatalogueItem } from './registry-catalogue';
import { getEmptyRecordPayload } from './registry-forms';

export const ENABLED_KINDS = new Set([
  'agent',
  'workflow',
  'mcp',
  'skill',
  'script',
  'prompt',
  'model_alias',
]);

export function emptyPayloadForKind(kind: RegistryCatalogueItem['kind']): Record<string, unknown> {
  const payload = getEmptyRecordPayload(kind);
  if (ENABLED_KINDS.has(kind)) {
    payload['id'] = '';
    payload['enabled'] = true;
  } else if (kind === 'sandbox_profile') {
    payload['id'] = '';
  }
  return payload;
}

export function recordToPayload(
  item: RegistryCatalogueItem,
  record: RegistryRecord,
): Record<string, unknown> {
  const payload = structuredClone(record.spec) as Record<string, unknown>;
  if (item.kind === 'workflow' && Array.isArray(payload['edges'])) {
    payload['edges'] = (payload['edges'] as unknown[]).map((edge) => {
      if (!edge || typeof edge !== 'object') return edge;
      const copy = { ...(edge as Record<string, unknown>) };
      if ('from_' in copy && !('from' in copy)) {
        copy['from'] = copy['from_'];
        delete copy['from_'];
      }
      return copy;
    });
  }
  if (item.fixed) {
    delete payload['id'];
    if (item.kind !== 'routing_settings') {
      delete payload['enabled'];
    }
    delete payload['labels'];
    return payload;
  }
  payload['id'] = record.id;
  if (ENABLED_KINDS.has(item.kind)) {
    payload['enabled'] = record.enabled;
  } else {
    delete payload['enabled'];
  }
  if (record.labels && Object.keys(record.labels).length > 0) {
    payload['labels'] = { ...record.labels };
  } else {
    delete payload['labels'];
  }
  return payload;
}

export function payloadToYaml(payload: Record<string, unknown>): string {
  return stringify(payload, { lineWidth: 0 });
}

export function parseYamlPayload(text: string): Record<string, unknown> {
  let parsed: unknown;
  try {
    parsed = parse(text);
  } catch (error) {
    throw new Error(error instanceof Error ? error.message : 'Invalid YAML');
  }
  if (parsed === null || parsed === undefined) {
    throw new Error('YAML document is empty');
  }
  if (typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('YAML document must be a mapping');
  }
  return parsed as Record<string, unknown>;
}
