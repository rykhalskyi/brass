import { Injectable, inject } from '@angular/core';

import { ApiClient, RegistryKind, RegistryRecord } from '../api/api-client';
import { REGISTRY_CATALOGUE } from './registry-catalogue';

export interface Referrer {
  kind: RegistryKind;
  id: string;
  enabled: boolean;
}

interface AgentSpec {
  resources?: {
    mcp?: string[];
    skills?: string[];
    sandbox?: string | null;
    tools?: string[] | null;
  };
  prompt?: { name?: string | null; provider?: string | null };
  model?: { name?: string | null };
}

interface WorkflowNodeSpec {
  kind?: string;
  ref?: string | null;
  refs?: string[];
}

interface WorkflowSpec {
  nodes?: WorkflowNodeSpec[];
  sandbox?: string | null;
  model?: { name?: string | null };
}

@Injectable({ providedIn: 'root' })
export class DependenciesService {
  private readonly api = inject(ApiClient);
  private cache: Promise<Map<RegistryKind, RegistryRecord[]>> | null = null;

  invalidate(): void {
    this.cache = null;
  }

  async allRecords(): Promise<Map<RegistryKind, RegistryRecord[]>> {
    return this.loadAll();
  }

  async referrersFor(kind: RegistryKind, recordId: string): Promise<Referrer[]> {
    const recordsByKind = await this.loadAll();
    const referrers: Referrer[] = [];
    const targetPromptNames = new Set<string>([recordId]);
    if (kind === 'prompt') {
      const targetPrompt = (recordsByKind.get('prompt') ?? []).find(
        (candidate) => candidate.id === recordId,
      );
      const targetName = targetPrompt?.spec['name'];
      if (typeof targetName === 'string' && targetName.trim()) {
        targetPromptNames.add(targetName);
      }
    }
    const add = (sourceKind: RegistryKind, record: RegistryRecord) => {
      if (kind === sourceKind && record.id === recordId) {
        return;
      }
      if (
        !referrers.some(
          (candidate) => candidate.kind === sourceKind && candidate.id === record.id,
        )
      ) {
        referrers.push({
          kind: sourceKind,
          id: record.id,
          enabled: record.enabled,
        });
      }
    };

    for (const record of recordsByKind.get('agent') ?? []) {
      const spec = record.spec as AgentSpec;
      const resources = spec.resources ?? {};
      if (kind === 'mcp') {
        const ids = new Set<string>(resources.mcp ?? []);
        for (const pattern of resources.tools ?? []) {
          const server = pattern.split(':', 1)[0];
          if (server && !server.includes('*') && server !== 'sandbox' && server !== 'brass') {
            ids.add(server);
          }
        }
        if (ids.has(recordId)) add('agent', record);
      }
      if (kind === 'skill' && (resources.skills ?? []).includes(recordId)) {
        add('agent', record);
      }
      if (kind === 'sandbox_profile' && resources.sandbox === recordId) {
        add('agent', record);
      }
      if (kind === 'prompt') {
        const promptNames = new Set([record.id]);
        if (spec.prompt?.name) promptNames.add(spec.prompt.name);
        if ([...promptNames].some((name) => targetPromptNames.has(name))) {
          add('agent', record);
        }
      }
      if (kind === 'model_alias' && spec.model?.name === recordId) {
        add('agent', record);
      }
    }

    for (const record of recordsByKind.get('workflow') ?? []) {
      const spec = record.spec as WorkflowSpec;
      const nodes = spec.nodes ?? [];
      if (kind === 'agent') {
        const referenced = nodes.some(
          (node) =>
            (node.kind === 'agent' && node.ref === recordId) ||
            (node.kind === 'parallel' && (node.refs ?? []).includes(recordId)),
        );
        if (referenced) add('workflow', record);
      }
      if (kind === 'script') {
        if (nodes.some((node) => node.kind === 'script' && node.ref === recordId)) {
          add('workflow', record);
        }
      }
      if (kind === 'sandbox_profile' && spec.sandbox === recordId) {
        add('workflow', record);
      }
      if (kind === 'model_alias' && spec.model?.name === recordId) {
        add('workflow', record);
      }
    }

    return referrers.sort((left, right) =>
      `${left.kind}:${left.id}`.localeCompare(`${right.kind}:${right.id}`),
    );
  }

  private loadAll(): Promise<Map<RegistryKind, RegistryRecord[]>> {
    if (!this.cache) {
      this.cache = Promise.all(
        REGISTRY_CATALOGUE.map(async (item) => {
          const list = await this.api.getRegistryRecords(item.path);
          return [item.kind, list.items] as const;
        }),
      )
        .then((entries) => new Map(entries))
        .catch((error) => {
          this.cache = null;
          throw error;
        });
    }
    return this.cache;
  }
}
