import { Component, Input, computed, signal } from '@angular/core';
import { RouterLink } from '@angular/router';

import type { RegistryKind, RegistryRecord } from '../api/api-client';
import { findCatalogueItemByKind } from './registry-catalogue';

export type ChipState = 'ok' | 'disabled' | 'missing' | 'unknown' | 'plain';

export interface ResourceChip {
  label: string;
  kindLabel: string;
  state: ChipState;
  link: string[] | null;
}

export interface AgentOverviewView {
  routable: boolean;
  enabled: boolean;
  priority: number;
  activationDescription: string;
  keywords: string[];
  intents: string[];
  chips: ResourceChip[];
  modelChips: ResourceChip[];
  toolPatterns: string[];
}

export function buildAgentOverview(
  payload: Record<string, unknown>,
  records: Map<RegistryKind, RegistryRecord[]> | null,
): AgentOverviewView {
  const activation = asObject(payload['activation']);
  const prompt = asObject(payload['prompt']);
  const model = asObject(payload['model']);
  const resources = asObject(payload['resources']);
  const agentId = typeof payload['id'] === 'string' ? payload['id'] : '';

  const chips: ResourceChip[] = [];
  const recordsLoaded = records !== null;

  const promptName =
    typeof prompt['name'] === 'string' && prompt['name'].trim() ? prompt['name'].trim() : agentId;
  if (promptName) {
    const provider = typeof prompt['provider'] === 'string' ? prompt['provider'] : 'local';
    const promptRecord = findRecord(records, 'prompt', promptName);
    chips.push({
      label: `prompt: ${promptName}${provider !== 'local' ? ` (${provider})` : ''}`,
      kindLabel: 'Prompt',
      state: resolveState(promptRecord, recordsLoaded),
      link: linkFor('prompt', promptName, promptRecord),
    });
  }

  const modelChips: ResourceChip[] = [];
  const modelName =
    typeof model['name'] === 'string' && model['name'].trim() ? model['name'].trim() : '';
  if (modelName) {
    const modelRecord = findRecord(records, 'model_alias', modelName);
    const provider = typeof model['provider'] === 'string' ? model['provider'] : 'litellm';
    modelChips.push({
      label: `${modelName} (${provider})`,
      kindLabel: 'Model',
      state: resolveState(modelRecord, recordsLoaded),
      link: linkFor('model_alias', modelName, modelRecord),
    });
  } else {
    modelChips.push({
      label: 'default model',
      kindLabel: 'Model',
      state: 'plain',
      link: null,
    });
  }

  for (const id of stringArray(resources['mcp'])) {
    const record = findRecord(records, 'mcp', id);
    chips.push({
      label: id,
      kindLabel: 'MCP',
      state: resolveState(record, recordsLoaded),
      link: linkFor('mcp', id, record),
    });
  }
  for (const id of stringArray(resources['skills'])) {
    const record = findRecord(records, 'skill', id);
    chips.push({
      label: id,
      kindLabel: 'Skill',
      state: resolveState(record, recordsLoaded),
      link: linkFor('skill', id, record),
    });
  }
  if (typeof resources['sandbox'] === 'string' && resources['sandbox'].trim()) {
    const id = resources['sandbox'].trim();
    const record = findRecord(records, 'sandbox_profile', id);
    chips.push({
      label: id,
      kindLabel: 'Sandbox',
      state: resolveState(record, recordsLoaded),
      link: linkFor('sandbox_profile', id, record),
    });
  }

  return {
    routable: Boolean(payload['routable']),
    enabled: payload['enabled'] !== false,
    priority: typeof activation['priority'] === 'number' ? activation['priority'] : 0,
    activationDescription:
      typeof activation['description'] === 'string' ? activation['description'] : '',
    keywords: stringArray(activation['keywords']),
    intents: stringArray(activation['intent_categories']),
    chips,
    modelChips,
    toolPatterns: stringArray(resources['tools']),
  };
}

function asObject(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function stringArray(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.map((entry) => String(entry)).filter((entry) => entry.trim().length > 0);
  }
  if (typeof value === 'string' && value.trim()) {
    return value
      .split(/[,\n]/)
      .map((entry) => entry.trim())
      .filter((entry) => entry.length > 0);
  }
  return [];
}

function findRecord(
  records: Map<RegistryKind, RegistryRecord[]> | null,
  kind: RegistryKind,
  needle: string,
): RegistryRecord | undefined {
  if (!records) return undefined;
  return (records.get(kind) ?? []).find(
    (record) => record.id === needle || record.spec['name'] === needle,
  );
}

function resolveState(record: RegistryRecord | undefined, recordsLoaded: boolean): ChipState {
  if (!recordsLoaded) return 'unknown';
  if (!record) return 'missing';
  return record.enabled ? 'ok' : 'disabled';
}

function linkFor(
  kind: RegistryKind,
  id: string,
  record: RegistryRecord | undefined,
): string[] | null {
  const item = findCatalogueItemByKind(kind);
  if (!item) return null;
  return record ? ['/config', item.key, record.id] : ['/config', item.key];
}

@Component({
  selector: 'app-agent-overview',
  standalone: true,
  imports: [RouterLink],
  styles: [
    `
      :host {
        display: block;
      }

      .agent-panel {
        display: grid;
        gap: 18px;
        padding: 20px;
        border: 1px solid var(--line);
        border-radius: var(--radius-panel);
        background: var(--surface-1);
      }

      .panel-head {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 10px;
        padding-bottom: 12px;
        border-bottom: 1px solid var(--line);
      }

      .panel-title {
        margin: 0;
        font-size: 14px;
        font-weight: 500;
      }

      .badges {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }

      .badge {
        display: inline-flex;
        align-items: center;
        height: 24px;
        padding: 0 8px;
        border: 1px solid var(--line);
        border-radius: 6px;
        background: var(--surface-2);
        color: var(--text-secondary);
        font-family: var(--font-mono);
        font-size: 11px;
      }

      .badge.is-ok {
        border-color: rgba(127, 168, 107, 0.32);
        background: var(--ok-soft);
        color: #c5dcb8;
      }

      .badge.is-muted {
        color: var(--text-muted);
      }

      .grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 16px 20px;
      }

      .block {
        display: grid;
        gap: 6px;
        min-width: 0;
      }

      .block-wide {
        grid-column: 1 / -1;
      }

      .label {
        color: var(--text-muted);
        font-size: 11.5px;
      }

      .value {
        color: var(--text-secondary);
        font-size: 13px;
        line-height: 1.5;
        overflow-wrap: anywhere;
      }

      .chips {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }

      .chip {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        min-height: 26px;
        padding: 2px 9px;
        border: 1px solid var(--line-strong);
        border-radius: 999px;
        background: var(--surface-2);
        color: var(--text-secondary);
        font-size: 12px;
        text-decoration: none;
      }

      a.chip:hover {
        border-color: var(--brass);
        color: var(--text-primary);
      }

      .chip-kind {
        color: var(--text-muted);
        font-family: var(--font-mono);
        font-size: 10px;
        text-transform: uppercase;
        letter-spacing: 0.04em;
      }

      .chip.is-ok {
        border-color: rgba(127, 168, 107, 0.38);
      }

      .chip.is-disabled {
        border-color: rgba(215, 162, 75, 0.4);
        color: #e4c58e;
      }

      .chip.is-missing {
        border-color: rgba(212, 118, 104, 0.4);
        color: #e8a69c;
      }

      .chip.is-unknown {
        border-style: dashed;
        color: var(--text-muted);
      }

      .chip-state {
        font-family: var(--font-mono);
        font-size: 10px;
        color: var(--text-muted);
      }

      .empty {
        color: var(--text-muted);
        font-size: 12px;
      }

      @media (max-width: 760px) {
        .grid {
          grid-template-columns: 1fr;
        }
      }
    `,
  ],
  template: `
    <section class="agent-panel">
      <header class="panel-head">
        <h2 class="panel-title">Agent resources and routing</h2>
        <div class="badges">
          <span class="badge" [class.is-ok]="view().routable" [class.is-muted]="!view().routable">
            {{ view().routable ? 'routable' : 'workflow-only' }}
          </span>
          <span class="badge" [class.is-ok]="view().enabled" [class.is-muted]="!view().enabled">
            {{ view().enabled ? 'enabled' : 'disabled' }}
          </span>
        </div>
      </header>

      <div class="grid">
        <div class="block block-wide">
          <span class="label">Resolved resources</span>
          @if (view().chips.length === 0) {
            <span class="empty">No MCP servers, skills, prompt or sandbox profile referenced.</span>
          } @else {
            <div class="chips">
              @for (chip of view().chips; track chip.kindLabel + ':' + chip.label) {
                @if (chip.link) {
                  <a
                    class="chip"
                    [class.is-ok]="chip.state === 'ok'"
                    [class.is-missing]="chip.state === 'missing'"
                    [class.is-disabled]="chip.state === 'disabled'"
                    [class.is-unknown]="chip.state === 'unknown'"
                    [routerLink]="chip.link"
                  >
                    <span class="chip-kind">{{ chip.kindLabel }}</span>
                    <span>{{ chip.label }}</span>
                    @if (chip.state === 'missing') {
                      <span class="chip-state">missing</span>
                    } @else if (chip.state === 'disabled') {
                      <span class="chip-state">disabled</span>
                    }
                  </a>
                } @else {
                  <span class="chip">
                    <span class="chip-kind">{{ chip.kindLabel }}</span>
                    <span>{{ chip.label }}</span>
                  </span>
                }
              }
            </div>
          }
        </div>

        <div class="block">
          <span class="label">Model</span>
          <div class="chips">
            @for (chip of view().modelChips; track chip.label) {
              @if (chip.link) {
                <a
                  class="chip"
                  [class.is-ok]="chip.state === 'ok'"
                  [class.is-missing]="chip.state === 'missing'"
                  [class.is-disabled]="chip.state === 'disabled'"
                  [class.is-unknown]="chip.state === 'unknown'"
                  [routerLink]="chip.link"
                >
                  <span class="chip-kind">{{ chip.kindLabel }}</span>
                  <span>{{ chip.label }}</span>
                  @if (chip.state === 'missing') {
                    <span class="chip-state">not an alias</span>
                  } @else if (chip.state === 'disabled') {
                    <span class="chip-state">disabled</span>
                  }
                </a>
              } @else {
                <span class="chip">
                  <span class="chip-kind">{{ chip.kindLabel }}</span>
                  <span>{{ chip.label }}</span>
                </span>
              }
            }
          </div>
        </div>

        <div class="block">
          <span class="label">Routing priority</span>
          <span class="value mono">{{ view().priority }}</span>
        </div>

        <div class="block block-wide">
          <span class="label">Activation description</span>
          <span class="value">{{ view().activationDescription || '—' }}</span>
        </div>

        <div class="block">
          <span class="label">Routing keywords</span>
          @if (view().keywords.length === 0) {
            <span class="empty">None</span>
          } @else {
            <div class="chips">
              @for (keyword of view().keywords; track keyword) {
                <span class="chip">{{ keyword }}</span>
              }
            </div>
          }
        </div>

        <div class="block">
          <span class="label">Intent categories</span>
          @if (view().intents.length === 0) {
            <span class="empty">None</span>
          } @else {
            <div class="chips">
              @for (intent of view().intents; track intent) {
                <span class="chip">{{ intent }}</span>
              }
            </div>
          }
        </div>

        @if (view().toolPatterns.length > 0) {
          <div class="block block-wide">
            <span class="label">Tool allowlist</span>
            <div class="chips">
              @for (pattern of view().toolPatterns; track pattern) {
                <span class="chip mono">{{ pattern }}</span>
              }
            </div>
          </div>
        }
      </div>
    </section>
  `,
})
export class AgentOverviewComponent {
  private readonly payloadState = signal<Record<string, unknown>>({});
  private readonly recordsState = signal<Map<RegistryKind, RegistryRecord[]> | null>(null);

  @Input()
  set payload(value: Record<string, unknown>) {
    this.payloadState.set(value ?? {});
  }

  @Input()
  set records(value: Map<RegistryKind, RegistryRecord[]> | null) {
    this.recordsState.set(value);
  }

  readonly view = computed<AgentOverviewView>(() =>
    buildAgentOverview(this.payloadState(), this.recordsState()),
  );
}
