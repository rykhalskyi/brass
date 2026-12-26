import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import { LucideRefreshCw } from '@lucide/angular';

import { ApiClient, ApiError, RegistryKind, RegistryKindCount } from '../api/api-client';
import { WorkspaceService } from '../api/workspace.service';
import { DependenciesService } from '../config/dependencies.service';
import { REGISTRY_CATALOGUE } from '../config/registry-catalogue';
import { NotificationService } from '../shared/notification.service';

@Component({
  selector: 'app-config-layout',
  standalone: true,
  imports: [RouterOutlet, RouterLink, RouterLinkActive, LucideRefreshCw],
  styleUrl: './config-layout.component.css',
  templateUrl: './config-layout.component.html',
})
export class ConfigLayoutComponent implements OnInit {
  private readonly workspace = inject(WorkspaceService);
  private readonly api = inject(ApiClient);
  private readonly dependencies = inject(DependenciesService);
  private readonly notifications = inject(NotificationService);

  readonly coreItems = REGISTRY_CATALOGUE.filter((item) => item.group === 'core');
  readonly settingItems = REGISTRY_CATALOGUE.filter((item) => item.group === 'settings');
  readonly reloading = signal(false);
  readonly reloadError = signal<string | null>(null);

  readonly role = computed(() => this.workspace.me()?.role ?? '');
  readonly canReload = computed(() => this.role() === 'admin' || this.role() === 'operator');
  readonly version = computed(() => this.workspace.status()?.version ?? '—');
  readonly backend = computed(() => this.workspace.status()?.registry_backend ?? '—');

  private readonly countsByKind = computed(() => {
    const map = new Map<RegistryKind, RegistryKindCount>();
    for (const item of this.workspace.registries()?.items ?? []) {
      map.set(item.kind, { total: item.total, enabled: item.enabled });
    }
    return map;
  });

  async ngOnInit(): Promise<void> {
    await this.workspace.ensureLoaded();
  }

  countFor(kind: RegistryKind): string {
    const count = this.countsByKind().get(kind);
    return count ? `${count.enabled}/${count.total}` : '0/0';
  }

  async reloadRegistry(): Promise<void> {
    if (this.reloading() || !this.canReload()) {
      return;
    }
    this.reloading.set(true);
    this.reloadError.set(null);
    try {
      await this.api.reloadRegistry();
      this.dependencies.invalidate();
      await this.workspace.refresh();
      this.notifications.notify('Registry reloaded from the store', 'ok');
    } catch (error) {
      const message =
        error instanceof ApiError ? error.message : error instanceof Error ? error.message : 'Reload failed';
      this.reloadError.set(message);
      this.notifications.notify(`Reload failed: ${message}`, 'error');
    } finally {
      this.reloading.set(false);
    }
  }
}
