import { Injectable, inject, signal } from '@angular/core';

import { DependenciesService } from '../config/dependencies.service';
import { SessionService } from '../auth/session.service';
import { AdminMe, AdminStatus, ApiClient, ApiError, RegistrySummary } from './api-client';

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
  private readonly dependencies = inject(DependenciesService);
  private readonly session = inject(SessionService);

  readonly me = signal<AdminMe | null>(null);
  readonly status = signal<AdminStatus | null>(null);
  readonly registries = signal<RegistrySummary | null>(null);
  readonly loading = signal(false);
  readonly error = signal<string | null>(null);

  private loaded = false;
  private loadToken = 0;

  reset(): void {
    this.loadToken += 1;
    this.loaded = false;
    this.loading.set(false);
    this.error.set(null);
    this.me.set(null);
    this.status.set(null);
    this.registries.set(null);
    this.dependencies.invalidate();
  }

  async ensureLoaded(): Promise<void> {
    if (this.loaded || this.loading()) {
      return;
    }
    if (!this.session.hasAdminRole()) {
      this.loaded = true;
      this.loading.set(false);
      this.error.set(null);
      return;
    }
    await this.refresh();
  }

  async refresh(): Promise<void> {
    if (!this.session.hasAdminRole()) {
      this.loaded = true;
      this.loading.set(false);
      this.error.set(null);
      return;
    }
    const token = ++this.loadToken;
    this.loading.set(true);
    this.error.set(null);
    try {
      const mePromise = this.api.getMe().catch((error): Promise<AdminMe> => {
        // Older Brass instances predate GET /api/me; fall back to the BFF session.
        if (error instanceof ApiError && error.status === 404) {
          const user = this.session.user();
          if (user) {
            return Promise.resolve({
              id: user.username,
              role: user.role as AdminMe['role'],
              actor: user.actor,
            });
          }
        }
        return Promise.reject(error);
      });
      const [me, status, registries] = await Promise.all([
        mePromise,
        this.api.getStatus(),
        this.api.getRegistries(),
      ]);
      if (token !== this.loadToken) return;
      this.me.set(me);
      this.status.set(status);
      this.registries.set(registries);
      this.loaded = true;
    } catch (error) {
      if (token !== this.loadToken) return;
      this.error.set(error instanceof Error ? error.message : 'Could not reach Brass');
    } finally {
      if (token === this.loadToken) {
        this.loading.set(false);
      }
    }
  }
}
