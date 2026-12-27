import { Component, OnInit, computed, inject } from '@angular/core';
import { LucideRefreshCw } from '@lucide/angular';

import { WorkspaceService } from '../api/workspace.service';

@Component({
  selector: 'app-config-overview-page',
  standalone: true,
  imports: [LucideRefreshCw],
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
}
