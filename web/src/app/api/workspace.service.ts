import { Injectable, inject, signal } from '@angular/core';

import { AdminMe, AdminStatus, ApiClient, RegistrySummary } from './api-client';

export interface WorkspaceState {
  me: AdminMe | null;
  status: AdminStatus | null;
  registries: RegistrySummary | null;
  loading: boolean;
  error: string | null;
}

@Injectable({ providedIn: 'root' })
export class WorkspaceService {
  private readonly api = inject(ApiClient);

  readonly me = signal<AdminMe | null>(null);
  readonly status = signal<AdminStatus | null>(null);
  readonly registries = signal<RegistrySummary | null>(null);
  readonly loading = signal(false);
  readonly error = signal<string | null>(null);

  private loaded = false;

  async ensureLoaded(): Promise<void> {
    if (this.loaded || this.loading()) {
      return;
    }
    await this.refresh();
  }

  async refresh(): Promise<void> {
    this.loading.set(true);
    this.error.set(null);
    try {
      const [me, status, registries] = await Promise.all([
        this.api.getMe(),
        this.api.getStatus(),
        this.api.getRegistries(),
      ]);
      this.me.set(me);
      this.status.set(status);
      this.registries.set(registries);
      this.loaded = true;
    } catch (error) {
      this.error.set(error instanceof Error ? error.message : 'Could not reach Brass');
    } finally {
      this.loading.set(false);
    }
  }
}
