import { Component, HostListener, OnInit, computed, inject, signal } from '@angular/core';
import { Router, RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import {
  LucideActivity,
  LucideChevronDown,
  LucideLogOut,
  LucideMessageSquare,
  LucideSlidersHorizontal,
} from '@lucide/angular';

import { WorkspaceService } from '../api/workspace.service';
import { SessionService } from '../auth/session.service';
import { NotificationService } from '../shared/notification.service';

@Component({
  selector: 'app-shell',
  imports: [
    RouterOutlet,
    RouterLink,
    RouterLinkActive,
    LucideSlidersHorizontal,
    LucideActivity,
    LucideMessageSquare,
    LucideChevronDown,
    LucideLogOut,
  ],
  styleUrl: './shell.component.css',
  templateUrl: './shell.component.html',
})
export class ShellComponent implements OnInit {
  private readonly session = inject(SessionService);
  private readonly workspace = inject(WorkspaceService);
  private readonly router = inject(Router);
  readonly notification = inject(NotificationService);

  readonly menuOpen = signal(false);
  readonly user = this.session.user;
  readonly canAdmin = this.session.hasAdminRole;

  readonly health = computed<{ tone: 'ok' | 'warn' | 'bad' | ''; label: string }>(() => {
    if (this.workspace.error()) {
      return { tone: 'bad', label: 'Unreachable' };
    }
    const status = this.workspace.status();
    if (!status) {
      return { tone: '', label: 'Checking' };
    }
    if (status.status === 'ok') {
      return { tone: 'ok', label: 'Operational' };
    }
    return { tone: 'warn', label: 'Degraded' };
  });

  readonly roleLabel = computed(() => {
    const role = this.user()?.role ?? '';
    return role ? role.charAt(0).toUpperCase() + role.slice(1) : '';
  });

  ngOnInit(): void {
    void this.workspace.ensureLoaded();
  }

  @HostListener('document:click')
  closeMenu(): void {
    if (this.menuOpen()) {
      this.menuOpen.set(false);
    }
  }

  toggleMenu(event: Event): void {
    event.stopPropagation();
    this.menuOpen.update((open) => !open);
  }

  async logout(): Promise<void> {
    this.menuOpen.set(false);
    try {
      await this.session.logout();
    } finally {
      this.workspace.reset();
      await this.router.navigateByUrl('/login');
    }
  }
}
