import { Component, OnInit, computed, inject } from '@angular/core';
import { RouterLink } from '@angular/router';
import { LucideRefreshCw } from '@lucide/angular';

import { RegistryKind } from '../api/api-client';
import { WorkspaceService } from '../api/workspace.service';
import { KIND_LABELS } from '../config/registry-catalogue';

@Component({
  selector: 'app-config-overview-page',
  standalone: true,
  imports: [RouterLink, LucideRefreshCw],
  styleUrls: ['../config/config-shared.css', './config-overview.page.css'],
  templateUrl: './config-overview.page.html',
})
export class ConfigOverviewPage implements OnInit {
  private readonly workspace = inject(WorkspaceService);

  readonly me = this.workspace.me;
  readonly status = this.workspace.status;
  readonly registries = this.workspace.registries;
  readonly loading = this.workspace.loading;
  readonly workspaceError = this.workspace.error;

  readonly totalRecords = computed(() =>
    (this.workspace.registries()?.items ?? []).reduce((sum, item) => sum + item.total, 0),
  );

  readonly enabledRecords = computed(() =>
    (this.workspace.registries()?.items ?? []).reduce((sum, item) => sum + item.enabled, 0),
  );

  readonly kindCount = computed(() => this.workspace.registries()?.items.length ?? 0);

  readonly inventory = computed(() =>
    (this.workspace.registries()?.items ?? []).map((item) => ({
      kind: item.kind,
      label: KIND_LABELS[item.kind],
      total: item.total,
      enabled: item.enabled,
      percent: item.total > 0 ? Math.round((item.enabled / item.total) * 100) : 0,
    })),
  );

  readonly statusLabel = computed(() => {
    const status = this.workspace.status();
    if (!status) return 'Checking';
    return status.status === 'ok' ? 'Operational' : 'Degraded';
  });

  readonly statusTone = computed<'ok' | 'warn' | 'bad' | ''>(() => {
    if (this.workspace.error()) return 'bad';
    const status = this.workspace.status();
    if (!status) return '';
    return status.status === 'ok' ? 'ok' : 'warn';
  });

  readonly version = computed(() => this.workspace.status()?.version ?? '—');
  readonly backend = computed(() => this.workspace.status()?.registry_backend ?? '—');
  readonly loadedLabel = computed(() =>
    this.workspace.status()?.registry_loaded ? 'Yes' : 'No',
  );
  readonly lastReloadError = computed(() => this.workspace.status()?.last_reload_error ?? null);
  readonly roleLabel = computed(() => {
    const role = this.workspace.me()?.role ?? '';
    return role ? role.charAt(0).toUpperCase() + role.slice(1) : '—';
  });

  async ngOnInit(): Promise<void> {
    await this.workspace.ensureLoaded();
  }

  async refresh(): Promise<void> {
    await this.workspace.refresh();
  }

  routeFor(kind: RegistryKind): string {
    const map: Record<RegistryKind, string> = {
      agent: 'agents',
      workflow: 'workflows',
      mcp: 'mcp',
      skill: 'skills',
      script: 'scripts',
      sandbox_profile: 'sandbox-profiles',
      prompt: 'prompts',
      model_alias: 'model-aliases',
      routing_settings: 'routing-settings',
      sandbox_settings: 'sandbox-settings',
      security_policy: 'security-policy',
    };
    return map[kind];
  }
}
