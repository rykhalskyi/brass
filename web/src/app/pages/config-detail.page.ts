import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import { Subscription } from 'rxjs';
import { LucidePower, LucideSave, LucideTrash2 } from '@lucide/angular';

import {
  ApiClient,
  ApiError,
  RegistryHistoryItem,
  RegistryKind,
  RegistryRecord,
} from '../api/api-client';
import { WorkspaceService } from '../api/workspace.service';
import { AgentOverviewComponent } from '../config/agent-overview.component';
import { CodeEditorComponent } from '../config/code-editor.component';
import { DependenciesService, Referrer } from '../config/dependencies.service';
import { stableStringify } from '../config/form-paths';
import { findCatalogueItem, findCatalogueItemByKind } from '../config/registry-catalogue';
import { RegistryFormComponent } from '../config/registry-form.component';
import { getKindFormSchema } from '../config/registry-forms';
import {
  emptyPayloadForKind,
  parseYamlPayload,
  payloadToYaml,
  recordToPayload,
} from '../config/registry-yaml';
import { WorkflowDagComponent } from '../config/workflow-dag.component';
import {
  ConfirmDeleteDialogComponent,
  ConfirmDisableDialogComponent,
  ConfirmRestoreDialogComponent,
} from '../shared/dialogs';
import { NotificationService } from '../shared/notification.service';

interface InlineBanner {
  tone: 'ok' | 'warn' | 'error' | 'info';
  text: string;
  detail?: string;
  reloadFailed?: boolean;
}

@Component({
  selector: 'app-config-detail-page',
  standalone: true,
  imports: [
    RouterLink,
    LucideSave,
    LucidePower,
    LucideTrash2,
    RegistryFormComponent,
    CodeEditorComponent,
    AgentOverviewComponent,
    WorkflowDagComponent,
    ConfirmDeleteDialogComponent,
    ConfirmDisableDialogComponent,
    ConfirmRestoreDialogComponent,
  ],
  styleUrls: ['../config/config-shared.css', './config-detail.page.css'],
  templateUrl: './config-detail.page.html',
})
export class ConfigDetailPage implements OnInit, OnDestroy {
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly api = inject(ApiClient);
  private readonly workspace = inject(WorkspaceService);
  private readonly dependencies = inject(DependenciesService);
  private readonly notifications = inject(NotificationService);

  readonly kindKey = signal('');
  readonly recordId = signal('');
  readonly item = computed(() => findCatalogueItem(this.kindKey()) ?? null);
  readonly isNew = computed(() => this.recordId() === 'new');
  readonly schema = computed(() => {
    const item = this.item();
    return item ? getKindFormSchema(item.kind) : null;
  });

  readonly record = signal<RegistryRecord | null>(null);
  readonly payload = signal<Record<string, unknown>>({});
  readonly baseline = signal<Record<string, unknown>>({});
  readonly yamlText = signal('');
  readonly yamlError = signal<string | null>(null);
  readonly formInvalid = signal(false);
  readonly activeTab = signal<'form' | 'yaml' | 'versions' | 'used-by'>('form');

  readonly history = signal<RegistryHistoryItem[] | null>(null);
  readonly historyLoading = signal(false);
  readonly historyError = signal<string | null>(null);
  readonly selectedVersion = signal<RegistryHistoryItem | null>(null);
  readonly restoreTarget = signal<RegistryHistoryItem | null>(null);
  readonly restoreBusy = signal(false);

  readonly referrers = signal<Referrer[] | null>(null);
  readonly referrersLoading = signal(false);
  readonly referrersError = signal<string | null>(null);
  readonly agentRecords = signal<Map<RegistryKind, RegistryRecord[]> | null>(null);

  readonly loading = signal(false);
  readonly saving = signal(false);
  readonly validating = signal(false);
  readonly loadError = signal<string | null>(null);
  readonly saveError = signal<string | null>(null);
  readonly banner = signal<InlineBanner | null>(null);
  readonly validationResult = signal<{ valid: boolean; message: string } | null>(null);

  readonly deleteDialogOpen = signal(false);
  readonly deleteReferrers = signal<Referrer[]>([]);
  readonly disableTarget = signal<Referrer[] | null>(null);
  readonly actionBusy = signal(false);

  readonly supportsRelations = computed(() => {
    const item = this.item();
    return !!item && !item.fixed && !this.isNew();
  });

  readonly sortedHistory = computed(() =>
    [...(this.history() ?? [])].sort((left, right) => right.version - left.version),
  );

  readonly role = computed(() => this.workspace.me()?.role ?? '');
  readonly canWrite = computed(() => this.role() === 'admin');
  readonly canToggle = computed(() => this.role() === 'admin' || this.role() === 'operator');

  readonly dirty = computed(
    () => stableStringify(this.payload()) !== stableStringify(this.baseline()),
  );

  readonly heading = computed(() => {
    const item = this.item();
    if (!item) return '';
    if (this.isNew()) return `New ${item.singular}`;
    if (item.fixed) return item.label;
    return this.recordId();
  });

  readonly canSave = computed(
    () =>
      this.canWrite() &&
      this.dirty() &&
      !this.formInvalid() &&
      !this.yamlError() &&
      !this.saving() &&
      !this.loading(),
  );

  private routeSubscription: Subscription | null = null;
  private loadToken = 0;
  private historyToken = 0;
  private referrersToken = 0;

  ngOnInit(): void {
    void this.workspace.ensureLoaded();
    this.routeSubscription = this.route.paramMap.subscribe((params) => {
      const nextKind = params.get('kindKey') ?? '';
      const nextId = params.get('id') ?? '';
      if (nextKind !== this.kindKey() || nextId !== this.recordId()) {
        this.kindKey.set(nextKind);
        this.recordId.set(nextId);
        this.activeTab.set('form');
        this.resetAuxiliaryState();
        void this.load();
      }
    });
  }

  ngOnDestroy(): void {
    this.routeSubscription?.unsubscribe();
  }

  async load(): Promise<void> {
    const item = this.item();
    if (!item) {
      this.loadError.set('Unknown registry kind');
      return;
    }
    const token = ++this.loadToken;
    this.loading.set(true);
    this.loadError.set(null);
    this.saveError.set(null);
    this.banner.set(null);
    this.yamlError.set(null);
    this.formInvalid.set(false);
    this.validationResult.set(null);
    this.record.set(null);
    try {
      if (this.isNew()) {
        if (!item.creatable) {
          await this.router.navigate(['/config', item.key]);
          return;
        }
        this.applyPayloadState(emptyPayloadForKind(item.kind));
      } else {
        const record = await this.api.getRegistryRecord(item, this.recordId());
        if (token !== this.loadToken) return;
        this.record.set(record);
        this.applyPayloadState(recordToPayload(item, record));
      }
      if (token !== this.loadToken) return;
      if (item.kind === 'agent') {
        void this.loadAgentRecords();
      }
    } catch (error) {
      if (token === this.loadToken) {
        this.loadError.set(this.describeError(error, 'Could not load record'));
      }
    } finally {
      if (token === this.loadToken) {
        this.loading.set(false);
      }
    }
  }

  onFormPayload(payload: Record<string, unknown>): void {
    this.payload.set(payload);
    this.yamlText.set(payloadToYaml(payload));
    this.yamlError.set(null);
    this.validationResult.set(null);
  }

  onYamlChange(text: string): void {
    this.yamlText.set(text);
    this.validationResult.set(null);
    try {
      const parsed = parseYamlPayload(text);
      this.yamlError.set(null);
      this.payload.set(parsed);
    } catch (error) {
      this.yamlError.set(error instanceof Error ? error.message : 'Invalid YAML');
    }
  }

  showYaml(): void {
    this.activeTab.set('yaml');
  }

  showVersions(): void {
    this.activeTab.set('versions');
    if (!this.history() && !this.historyLoading()) {
      void this.loadHistory();
    }
  }

  showUsedBy(): void {
    this.activeTab.set('used-by');
    if (!this.referrers() && !this.referrersLoading()) {
      void this.loadReferrers();
    }
  }

  reloadHistory(): void {
    void this.loadHistory();
  }

  reloadReferrers(): void {
    void this.loadReferrers();
  }

  selectVersion(version: RegistryHistoryItem): void {
    this.selectedVersion.set(version);
  }

  versionYaml(version: RegistryHistoryItem): string {
    const item = this.item();
    if (!item) return '';
    return payloadToYaml(recordToPayload(item, version));
  }

  askRestore(version: RegistryHistoryItem): void {
    if (!this.canWrite() || version.deleted) return;
    if (this.dirty()) {
      this.saveError.set('Save or discard your unsaved changes before restoring a version.');
      return;
    }
    this.restoreTarget.set(version);
  }

  cancelRestore(): void {
    if (!this.restoreBusy()) {
      this.restoreTarget.set(null);
    }
  }

  async confirmRestore(): Promise<void> {
    const item = this.item();
    const target = this.restoreTarget();
    if (!item || !target || !this.canWrite() || this.restoreBusy()) return;
    if (this.dirty()) {
      this.restoreTarget.set(null);
      this.saveError.set('Save or discard your unsaved changes before restoring a version.');
      return;
    }
    this.restoreBusy.set(true);
    this.saveError.set(null);
    this.banner.set(null);
    try {
      const payload = recordToPayload(item, target);
      if (item.fixed) {
        delete payload['id'];
      }
      const updated = await this.api.updateRecord(item, this.recordId(), payload);
      this.dependencies.invalidate();
      this.record.set(updated);
      this.applyPayloadState(recordToPayload(item, updated));
      this.restoreTarget.set(null);
      this.banner.set({
        tone: 'ok',
        text: `Restored version ${target.version} as new current version ${updated.version}.`,
      });
      this.notifications.notify(
        `Restored ${item.singular} ${updated.id} from v${target.version}`,
        'ok',
      );
      await this.workspace.refresh();
      this.refreshAuxiliaryForActiveTab();
      if (item.kind === 'agent') {
        void this.loadAgentRecords();
      }
    } catch (error) {
      this.restoreTarget.set(null);
      this.handleWriteError(error, item.singular);
    } finally {
      this.restoreBusy.set(false);
    }
  }

  referrerLink(referrer: Referrer): string[] | null {
    const item = findCatalogueItemByKind(referrer.kind);
    return item ? ['/config', item.key, referrer.id] : null;
  }

  referrerKindLabel(referrer: Referrer): string {
    return findCatalogueItemByKind(referrer.kind)?.label ?? referrer.kind;
  }

  showForm(): void {
    this.activeTab.set('form');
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
    await this.load();
    await this.workspace.refresh();
  }

  async validateCandidate(): Promise<void> {
    const item = this.item();
    if (!item || this.validating()) return;
    if (this.yamlError() || this.formInvalid()) {
      this.validationResult.set({
        valid: false,
        message: 'Fix the candidate errors before validating',
      });
      return;
    }
    this.validating.set(true);
    this.validationResult.set(null);
    try {
      const result = await this.api.validateRecord(
        item,
        this.payload(),
        this.isNew() ? 'create' : 'update',
      );
      this.validationResult.set({
        valid: true,
        message: `Candidate is valid against the current registry snapshot (${result.kind}:${result.id})`,
      });
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        this.validationResult.set({
          valid: false,
          message:
            'This Brass instance does not expose the validate endpoint yet; saving still validates on the server.',
        });
      } else {
        this.validationResult.set({
          valid: false,
          message: this.describeError(error, 'Validation failed'),
        });
      }
    } finally {
      this.validating.set(false);
    }
  }

  async save(): Promise<void> {
    const item = this.item();
    if (!item || !this.canSave()) return;
    this.saving.set(true);
    this.saveError.set(null);
    this.banner.set(null);
    const payload = structuredClone(this.payload());
    if (item.fixed) {
      delete payload['id'];
    }
    try {
      if (this.isNew()) {
        const created = await this.api.createRecord(item, payload);
        this.dependencies.invalidate();
        await this.workspace.refresh();
        this.notifications.notify(`Created ${item.singular} ${created.id}`, 'ok');
        await this.router.navigate(['/config', item.key, created.id], { replaceUrl: true });
      } else {
        const updated = await this.api.updateRecord(item, this.recordId(), payload);
        this.dependencies.invalidate();
        this.record.set(updated);
        this.applyPayloadState(recordToPayload(item, updated));
        this.banner.set({
          tone: 'ok',
          text: `Saved and applied live (version ${updated.version}).`,
        });
        await this.workspace.refresh();
        this.notifications.notify(`Saved ${item.singular} ${updated.id}`, 'ok');
        this.refreshAuxiliaryForActiveTab();
        if (item.kind === 'agent') {
          void this.loadAgentRecords();
        }
      }
    } catch (error) {
      this.handleWriteError(error, item.singular);
    } finally {
      this.saving.set(false);
    }
  }

  async retryReload(): Promise<void> {
    if (this.saving()) return;
    this.saving.set(true);
    try {
      await this.api.reloadRegistry();
      this.dependencies.invalidate();
      await this.workspace.refresh();
      this.banner.set({ tone: 'ok', text: 'Registry reloaded from the store.' });
      await this.load();
    } catch (error) {
      this.banner.set({
        tone: 'warn',
        text: 'Reload still failing. Last-good snapshot remains live.',
        detail: this.describeError(error, 'Reload failed'),
        reloadFailed: true,
      });
    } finally {
      this.saving.set(false);
    }
  }

  async requestEnable(): Promise<void> {
    await this.setEnabled(true);
  }

  async requestDisable(): Promise<void> {
    const item = this.item();
    const record = this.record();
    if (!item || !record) return;
    let referrers: Referrer[] = [];
    try {
      referrers = await this.dependencies.referrersFor(item.kind, record.id);
    } catch {
      referrers = [];
    }
    this.disableTarget.set(referrers);
  }

  async confirmDisable(): Promise<void> {
    this.disableTarget.set(null);
    await this.setEnabled(false);
  }

  async openDelete(): Promise<void> {
    const item = this.item();
    const record = this.record();
    if (!item || !record) return;
    this.deleteDialogOpen.set(true);
    this.deleteReferrers.set([]);
    try {
      const referrers = await this.dependencies.referrersFor(item.kind, record.id);
      this.deleteReferrers.set(referrers);
    } catch {
      this.deleteReferrers.set([]);
    }
  }

  async confirmDelete(): Promise<void> {
    const item = this.item();
    const record = this.record();
    if (!item || !record || this.actionBusy()) return;
    this.actionBusy.set(true);
    this.saveError.set(null);
    try {
      await this.api.deleteRecord(item, record.id);
      this.dependencies.invalidate();
      this.deleteDialogOpen.set(false);
      await this.workspace.refresh();
      this.notifications.notify(`Deleted ${item.singular} ${record.id}`, 'ok');
      await this.router.navigate(['/config', item.key]);
    } catch (error) {
      this.saveError.set(this.describeError(error, 'Delete failed'));
      this.deleteDialogOpen.set(false);
    } finally {
      this.actionBusy.set(false);
    }
  }

  private async setEnabled(enabled: boolean): Promise<void> {
    const item = this.item();
    const record = this.record();
    if (!item || !record || this.actionBusy()) return;
    this.actionBusy.set(true);
    this.saveError.set(null);
    try {
      const updated = await this.api.setRecordEnabled(item, record.id, enabled);
      this.dependencies.invalidate();
      this.record.set(updated);
      const wasDirty = this.dirty();
      if (!wasDirty) {
        this.applyPayloadState(recordToPayload(item, updated));
      } else {
        const currentPayload = structuredClone(this.payload());
        currentPayload['enabled'] = updated.enabled;
        this.payload.set(currentPayload);
        const nextBaseline = structuredClone(this.baseline());
        nextBaseline['enabled'] = updated.enabled;
        this.baseline.set(nextBaseline);
        this.yamlText.set(payloadToYaml(currentPayload));
      }
      await this.workspace.refresh();
      this.notifications.notify(
        `${enabled ? 'Enabled' : 'Disabled'} ${item.singular} ${record.id}`,
        'ok',
      );
      this.refreshAuxiliaryForActiveTab();
      if (item.kind === 'agent') {
        void this.loadAgentRecords();
      }
    } catch (error) {
      this.saveError.set(this.describeError(error, 'Update failed'));
    } finally {
      this.actionBusy.set(false);
    }
  }

  private resetAuxiliaryState(): void {
    this.historyToken += 1;
    this.referrersToken += 1;
    this.history.set(null);
    this.historyLoading.set(false);
    this.historyError.set(null);
    this.selectedVersion.set(null);
    this.restoreTarget.set(null);
    this.referrers.set(null);
    this.referrersLoading.set(false);
    this.referrersError.set(null);
    this.agentRecords.set(null);
    this.deleteReferrers.set([]);
  }

  private refreshAuxiliaryForActiveTab(): void {
    this.historyToken += 1;
    this.referrersToken += 1;
    this.history.set(null);
    this.historyLoading.set(false);
    this.historyError.set(null);
    this.selectedVersion.set(null);
    this.referrers.set(null);
    this.referrersLoading.set(false);
    this.referrersError.set(null);
    if (!this.supportsRelations()) return;
    if (this.activeTab() === 'versions') {
      void this.loadHistory();
    } else if (this.activeTab() === 'used-by') {
      void this.loadReferrers();
    }
  }

  private async loadHistory(): Promise<void> {
    const item = this.item();
    if (!item || item.fixed || this.isNew()) {
      this.history.set(null);
      return;
    }
    const recordId = this.recordId();
    const token = ++this.historyToken;
    this.historyLoading.set(true);
    this.historyError.set(null);
    try {
      const result = await this.api.getRecordHistory(item, recordId);
      if (token !== this.historyToken) return;
      this.history.set(result.items);
      const selected = this.selectedVersion();
      const selectionStillExists =
        selected !== null && result.items.some((version) => version.version === selected.version);
      if (!selectionStillExists) {
        const latest = [...result.items].sort((left, right) => right.version - left.version)[0];
        this.selectedVersion.set(latest ?? null);
      }
    } catch (error) {
      if (token !== this.historyToken) return;
      this.history.set(null);
      this.historyError.set(this.describeError(error, 'Could not load version history'));
    } finally {
      if (token === this.historyToken) {
        this.historyLoading.set(false);
      }
    }
  }

  private async loadReferrers(): Promise<void> {
    const item = this.item();
    if (!item || item.fixed || this.isNew()) {
      this.referrers.set(null);
      return;
    }
    const recordId = this.recordId();
    const token = ++this.referrersToken;
    this.referrersLoading.set(true);
    this.referrersError.set(null);
    try {
      const result = await this.dependencies.referrersFor(item.kind, recordId);
      if (token !== this.referrersToken) return;
      this.referrers.set(result);
    } catch (error) {
      if (token !== this.referrersToken) return;
      this.referrers.set(null);
      this.referrersError.set(this.describeError(error, 'Could not load dependencies'));
    } finally {
      if (token === this.referrersToken) {
        this.referrersLoading.set(false);
      }
    }
  }

  private async loadAgentRecords(): Promise<void> {
    if (this.item()?.kind !== 'agent') return;
    try {
      const records = await this.dependencies.allRecords();
      this.agentRecords.set(records);
    } catch {
      this.agentRecords.set(null);
    }
  }

  private applyPayloadState(payload: Record<string, unknown>): void {
    const clone = structuredClone(payload);
    this.payload.set(clone);
    this.baseline.set(structuredClone(clone));
    this.yamlText.set(payloadToYaml(clone));
    this.yamlError.set(null);
    this.formInvalid.set(false);
    this.validationResult.set(null);
  }

  private handleWriteError(error: unknown, singular: string): void {
    if (error instanceof ApiError && error.code === 'reload_failed') {
      this.banner.set({
        tone: 'warn',
        text: `Persisted=${String(error.persisted ?? true)}, applied=${String(error.applied ?? false)}. The record is saved in the registry store, but the live reload failed; the last-good snapshot is still running.`,
        detail: error.message,
        reloadFailed: true,
      });
      void this.workspace.refresh();
      return;
    }
    this.saveError.set(this.describeError(error, `Could not save ${singular}`));
  }

  private describeError(error: unknown, fallback: string): string {
    if (error instanceof ApiError) {
      return error.message;
    }
    return error instanceof Error ? error.message : fallback;
  }
}
