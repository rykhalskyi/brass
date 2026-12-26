import { Component, HostListener, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import { Subscription } from 'rxjs';
import {
  LucideChevronDown,
  LucidePlus,
  LucideRefreshCw,
  LucideSearch,
} from '@lucide/angular';

import { ApiClient, ApiError, RegistryList, RegistryRecord } from '../api/api-client';
import { WorkspaceService } from '../api/workspace.service';
import { DependenciesService, Referrer } from '../config/dependencies.service';
import { RegistryCatalogueItem, findCatalogueItem } from '../config/registry-catalogue';
import {
  ConfirmDeleteDialogComponent,
  ConfirmDisableDialogComponent,
} from '../shared/dialogs';
import { NotificationService } from '../shared/notification.service';

const PAGE_SIZE = 10;

@Component({
  selector: 'app-config-list-page',
  standalone: true,
  imports: [
    RouterLink,
    LucideSearch,
    LucideRefreshCw,
    LucidePlus,
    LucideChevronDown,
    ConfirmDeleteDialogComponent,
    ConfirmDisableDialogComponent,
  ],
  styleUrls: ['../config/config-shared.css', './config-list.page.css'],
  templateUrl: './config-list.page.html',
})
export class ConfigListPage implements OnInit, OnDestroy {
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly api = inject(ApiClient);
  private readonly workspace = inject(WorkspaceService);
  private readonly dependencies = inject(DependenciesService);
  private readonly notifications = inject(NotificationService);

  readonly kindKey = signal('');
  readonly item = computed<RegistryCatalogueItem | null>(() =>
    findCatalogueItem(this.kindKey()) ?? null,
  );
  readonly list = signal<RegistryList | null>(null);
  readonly loading = signal(false);
  readonly error = signal<string | null>(null);

  readonly search = signal('');
  readonly enabledFilter = signal<'all' | 'enabled' | 'disabled'>('all');
  readonly page = signal(1);
  readonly openMenuId = signal<string | null>(null);
  readonly menuPosition = signal<{ top: number; right: number } | null>(null);

  readonly deleteTarget = signal<RegistryRecord | null>(null);
  readonly disableTarget = signal<{ record: RegistryRecord; referrers: Referrer[] } | null>(null);
  readonly busy = signal(false);

  readonly role = computed(() => this.workspace.me()?.role ?? '');
  readonly canWrite = computed(() => this.role() === 'admin');
  readonly canToggle = computed(
    () => this.role() === 'admin' || this.role() === 'operator',
  );

  readonly filtered = computed(() => {
    const items = this.list()?.items ?? [];
    const query = this.search().trim().toLowerCase();
    const enabled = this.enabledFilter();
    return items.filter((record) => {
      if (enabled === 'enabled' && !record.enabled) return false;
      if (enabled === 'disabled' && record.enabled) return false;
      if (!query) return true;
      return (
        record.id.toLowerCase().includes(query) ||
        this.nameOf(record).toLowerCase().includes(query) ||
        record.updated_by.toLowerCase().includes(query)
      );
    });
  });

  readonly totalPages = computed(() =>
    Math.max(1, Math.ceil(this.filtered().length / PAGE_SIZE)),
  );

  readonly safePage = computed(() => Math.min(this.page(), this.totalPages()));

  readonly paged = computed(() => {
    const start = (this.safePage() - 1) * PAGE_SIZE;
    return this.filtered().slice(start, start + PAGE_SIZE);
  });

  readonly rangeStart = computed(() =>
    this.filtered().length === 0 ? 0 : (this.safePage() - 1) * PAGE_SIZE + 1,
  );

  readonly rangeEnd = computed(() =>
    Math.min(this.safePage() * PAGE_SIZE, this.filtered().length),
  );

  private routeSubscription: Subscription | null = null;
  private listToken = 0;

  ngOnInit(): void {
    void this.workspace.ensureLoaded();
    this.routeSubscription = this.route.paramMap.subscribe((params) => {
      const next = params.get('kindKey') ?? '';
      if (next !== this.kindKey()) {
        this.kindKey.set(next);
        this.search.set('');
        this.enabledFilter.set('all');
        this.page.set(1);
        this.openMenuId.set(null);
        this.error.set(null);
        void this.loadRecords();
        void this.workspace.refresh();
      }
    });
  }

  ngOnDestroy(): void {
    this.routeSubscription?.unsubscribe();
  }

  @HostListener('document:click')
  @HostListener('window:scroll')
  @HostListener('window:resize')
  closeMenu(): void {
    if (this.openMenuId()) {
      this.openMenuId.set(null);
      this.menuPosition.set(null);
    }
  }

  toggleMenu(record: RegistryRecord, event: Event): void {
    event.stopPropagation();
    if (this.openMenuId() === record.id) {
      this.closeMenu();
      return;
    }
    const button = event.currentTarget as HTMLElement;
    const rect = button.getBoundingClientRect();
    const menuHeight = 128;
    const openAbove = rect.bottom + menuHeight > window.innerHeight;
    this.menuPosition.set({
      top: openAbove ? Math.max(8, rect.top - menuHeight - 4) : rect.bottom + 4,
      right: Math.max(8, window.innerWidth - rect.right),
    });
    this.openMenuId.set(record.id);
  }

  setSearch(value: string): void {
    this.search.set(value);
    this.page.set(1);
  }

  setEnabledFilter(value: string): void {
    this.enabledFilter.set(value as 'all' | 'enabled' | 'disabled');
    this.page.set(1);
  }

  previousPage(): void {
    this.page.update((page) => Math.max(1, page - 1));
  }

  nextPage(): void {
    this.page.update((page) => Math.min(this.totalPages(), page + 1));
  }

  nameOf(record: RegistryRecord): string {
    const name = record.spec['name'];
    return typeof name === 'string' && name.trim() ? name : record.id;
  }

  formatDate(value: string): string {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat(undefined, {
      year: 'numeric',
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    }).format(date);
  }

  async refresh(): Promise<void> {
    this.error.set(null);
    await this.loadRecords();
    await this.workspace.refresh();
  }

  async loadRecords(): Promise<void> {
    const token = ++this.listToken;
    const expectedKind = this.kindKey();
    const item = this.item();
    if (!item) {
      this.list.set(null);
      this.loading.set(false);
      return;
    }
    this.loading.set(true);
    this.error.set(null);
    try {
      const result = await this.api.getRegistryRecords(item.path);
      if (token !== this.listToken || this.kindKey() !== expectedKind) return;
      this.list.set(result);
    } catch (error) {
      if (token !== this.listToken || this.kindKey() !== expectedKind) return;
      this.list.set(null);
      this.error.set(this.describeError(error, 'Could not load records'));
    } finally {
      if (token === this.listToken) {
        this.loading.set(false);
      }
    }
  }

  createRecord(): void {
    void this.router.navigate(['/config', this.kindKey(), 'new']);
  }

  openRecord(record: RegistryRecord): void {
    this.closeMenu();
    void this.router.navigate(['/config', this.kindKey(), record.id]);
  }

  async requestEnable(record: RegistryRecord): Promise<void> {
    this.closeMenu();
    await this.setEnabled(record, true);
  }

  async requestDisable(record: RegistryRecord): Promise<void> {
    this.closeMenu();
    const item = this.item();
    if (!item) return;
    let referrers: Referrer[] = [];
    try {
      referrers = await this.dependencies.referrersFor(item.kind, record.id);
    } catch {
      referrers = [];
    }
    this.disableTarget.set({ record, referrers });
  }

  requestDelete(record: RegistryRecord): void {
    this.closeMenu();
    this.deleteTarget.set(record);
  }

  async confirmDelete(): Promise<void> {
    const item = this.item();
    const target = this.deleteTarget();
    if (!item || !target || this.busy()) return;
    this.busy.set(true);
    this.error.set(null);
    try {
      await this.api.deleteRecord(item, target.id);
      this.dependencies.invalidate();
      this.deleteTarget.set(null);
      await this.loadRecords();
      await this.workspace.refresh();
      this.notifications.notify(`Deleted ${item.singular} ${target.id}`, 'ok');
    } catch (error) {
      this.error.set(this.describeError(error, 'Delete failed'));
      this.deleteTarget.set(null);
    } finally {
      this.busy.set(false);
    }
  }

  async confirmDisable(): Promise<void> {
    const target = this.disableTarget();
    if (!target || this.busy()) return;
    await this.setEnabled(target.record, false);
    this.disableTarget.set(null);
  }

  private async setEnabled(record: RegistryRecord, enabled: boolean): Promise<void> {
    const item = this.item();
    if (!item || this.busy()) return;
    this.busy.set(true);
    this.error.set(null);
    try {
      await this.api.setRecordEnabled(item, record.id, enabled);
      this.dependencies.invalidate();
      await this.loadRecords();
      await this.workspace.refresh();
      this.notifications.notify(
        `${enabled ? 'Enabled' : 'Disabled'} ${item.singular} ${record.id}`,
        'ok',
      );
    } catch (error) {
      this.error.set(this.describeError(error, 'Update failed'));
    } finally {
      this.busy.set(false);
    }
  }

  private describeError(error: unknown, fallback: string): string {
    if (error instanceof ApiError) {
      return error.message;
    }
    return error instanceof Error ? error.message : fallback;
  }
}
