import { Injectable, computed, signal } from '@angular/core';

export interface SessionUser {
  username: string;
  display_name: string;
  role: string;
  actor: string;
}

interface SessionPayload {
  authenticated: boolean;
  user?: SessionUser;
  csrf_token?: string;
  expires_at?: number;
}

const EMPTY_SESSION: SessionPayload = { authenticated: false };

@Injectable({ providedIn: 'root' })
export class SessionService {
  private readonly state = signal<SessionPayload>(EMPTY_SESSION);
  private readonly loaded = signal(false);
  private loading: Promise<void> | null = null;

  readonly authenticated = computed(() => this.state().authenticated);
  readonly user = computed(() => this.state().user ?? null);
  readonly csrfToken = computed(() => this.state().csrf_token ?? '');
  readonly isLoaded = this.loaded.asReadonly();
  readonly hasAdminRole = computed(() => {
    const role = this.state().user?.role ?? '';
    return role === 'viewer' || role === 'operator' || role === 'admin';
  });

  ensureLoaded(): Promise<void> {
    if (this.loaded()) {
      return Promise.resolve();
    }
    if (!this.loading) {
      this.loading = this.refresh();
    }
    return this.loading;
  }

  async refresh(): Promise<void> {
    try {
      const response = await fetch('/bff/session', {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (response.ok) {
        const payload = (await response.json()) as SessionPayload;
        this.state.set(payload.authenticated ? payload : EMPTY_SESSION);
      } else {
        this.state.set(EMPTY_SESSION);
      }
    } catch {
      this.state.set(EMPTY_SESSION);
    } finally {
      this.loaded.set(true);
      this.loading = null;
    }
  }

  async login(username: string, password: string): Promise<void> {
    const response = await fetch('/bff/login', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    const payload = (await response.json().catch(() => ({}))) as SessionPayload & {
      detail?: string;
      error?: string;
    };
    if (!response.ok) {
      throw new Error(payload.detail ?? payload.error ?? 'Sign in failed');
    }
    this.state.set(payload);
    this.loaded.set(true);
  }

  async logout(): Promise<void> {
    const csrf = this.csrfToken();
    try {
      await fetch('/bff/logout', {
        method: 'POST',
        credentials: 'same-origin',
        headers: csrf ? { 'X-Brass-CSRF': csrf } : undefined,
      });
    } finally {
      this.state.set(EMPTY_SESSION);
    }
  }
}
