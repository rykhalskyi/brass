import {
  emptyPayloadForKind,
  parseYamlPayload,
  payloadToYaml,
  recordToPayload,
} from './registry-yaml';
import { findCatalogueItem } from './registry-catalogue';
import { getKindFormSchema } from './registry-forms';
import type { RegistryRecord } from '../api/api-client';

function record(overrides: Partial<RegistryRecord>): RegistryRecord {
  return {
    kind: 'skill',
    id: 'probe',
    spec: { id: 'probe', name: 'Probe', body: 'Body', enabled: true },
    enabled: true,
    labels: {},
    version: 1,
    source: 'api',
    updated_by: 'admin:admin',
    created_at: '2026-12-26T00:00:00Z',
    updated_at: '2026-12-26T00:00:00Z',
    ...overrides,
  };
}

describe('registry YAML helpers', () => {
  it('round-trips a payload through YAML', () => {
    const payload = { id: 'probe', name: 'Probe', enabled: true, tags: ['a', 'b'] };
    expect(parseYamlPayload(payloadToYaml(payload))).toEqual(payload);
  });

  it('rejects non-mapping YAML', () => {
    expect(() => parseYamlPayload('- a\n- b\n')).toThrow('YAML document must be a mapping');
    expect(() => parseYamlPayload('')).toThrow('YAML document is empty');
  });

  it('builds an editable payload with id and enabled from a record', () => {
    const item = findCatalogueItem('skills')!;
    const payload = recordToPayload(
      item,
      record({ labels: { team: 'platform' }, enabled: false }),
    );
    expect(payload['id']).toBe('probe');
    expect(payload['enabled']).toBe(false);
    expect(payload['labels']).toEqual({ team: 'platform' });
  });

  it('preserves routing settings spec.enabled for fixed configs', () => {
    const item = findCatalogueItem('routing-settings')!;
    const payload = recordToPayload(
      item,
      record({
        kind: 'routing_settings',
        id: 'default',
        spec: { enabled: true, k: 3, sim_threshold: 0.35 },
      }),
    );
    expect(payload['enabled']).toBe(true);
    expect(payload['id']).toBeUndefined();
  });

  it('normalizes workflow edge from_ aliases to from', () => {
    const item = findCatalogueItem('workflows')!;
    const payload = recordToPayload(
      item,
      record({
        kind: 'workflow',
        id: 'wf',
        spec: {
          id: 'wf',
          kind: 'workflow',
          nodes: [{ id: 'a', kind: 'agent', ref: 'agent-a' }],
          edges: [{ from_: 'a', to: 'END', when: null }],
          enabled: true,
        },
      }),
    );
    expect(payload['edges']).toEqual([{ from: 'a', to: 'END', when: null }]);
  });

  it('provides defaults for every registry kind', () => {
    for (const key of [
      'agents',
      'workflows',
      'mcp',
      'skills',
      'scripts',
      'sandbox-profiles',
      'prompts',
      'model-aliases',
      'routing-settings',
      'sandbox-settings',
      'security-policy',
    ]) {
      const item = findCatalogueItem(key)!;
      const defaults = emptyPayloadForKind(item.kind);
      expect(getKindFormSchema(item.kind).sections.length).toBeGreaterThan(0);
      expect(defaults).toBeTruthy();
    }
  });
});
