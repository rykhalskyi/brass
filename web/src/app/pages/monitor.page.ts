import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { LucideRefreshCw } from '@lucide/angular';

import {
  ApiClient,
  ApiError,
  ApprovalView,
  AuditEvent,
  RunRecordView,
  RunList,
} from '../api/api-client';
import { WorkspaceService } from '../api/workspace.service';
import { NotificationService } from '../shared/notification.service';

export type MonitorTab = 'runs' | 'approvals' | 'health';

export function runStatusTone(status: string): 'ok' | 'warn' | 'bad' | 'neutral' {
  switch (status) {
    case 'running':
    case 'completed':
      return status === 'completed' ? 'ok' : 'neutral';
    case 'waiting_approval':
    case 'cancelling':
      return 'warn';
    case 'failed':
    case 'timeout':
    case 'cancelled':
      return 'bad';
    default:
      return 'neutral';
  }
}

export function activeRunCount(runs: RunList | null): number {
  const active = new Set(['running', 'cancelling', 'waiting_approval']);
  return (runs?.items ?? []).filter((run) => active.has(run.status)).length;
}

export function formatApprovalPreview(preview: Record<string, unknown> | null | undefined): string {
  if (preview === null || preview === undefined) return '';
  if (typeof preview === 'string') return preview;
  return JSON.stringify(preview, null, 2);
}

@Component({
  selector: 'app-monitor-page',
  standalone: true,
  imports: [LucideRefreshCw],
  styleUrl: './monitor.page.css',
  templateUrl: './monitor.page.html',
})
export class MonitorPage implements OnInit {
  private readonly api = inject(ApiClient);
  private readonly workspace = inject(WorkspaceService);
  private readonly notifications = inject(NotificationService);

  readonly activeTab = signal<MonitorTab>('runs');
  readonly role = computed(() => this.workspace.me()?.role ?? '');
  readonly canOperate = computed(() => this.role() === 'admin' || this.role() === 'operator');
  readonly canDecide = computed(() => this.role() === 'admin');

  readonly runs = signal<RunList | null>(null);
  readonly runsLoading = signal(false);
  readonly runsError = signal<string | null>(null);
  readonly runStatusFilter = signal<'active' | 'all'>('active');
  readonly selectedRun = signal<RunRecordView | null>(null);
  readonly runDetailLoading = signal(false);
  readonly runDetailError = signal<string | null>(null);
  readonly cancelBusy = signal<string | null>(null);
  readonly cancelAllBusy = signal(false);

  readonly approvals = signal<ApprovalView[] | null>(null);
  readonly approvalsLoading = signal(false);
  readonly approvalsError = signal<string | null>(null);
  readonly approvalStatusFilter = signal<'pending' | 'all'>('pending');
  readonly decisionBusy = signal<string | null>(null);
  readonly approvalReasons = signal<Record<string, string>>({});

  readonly auditEvents = signal<AuditEvent[] | null>(null);
  readonly auditLoading = signal(false);
  readonly auditError = signal<string | null>(null);
  readonly auditEventFilter = signal('');

  readonly me = this.workspace.me;
  readonly status = this.workspace.status;
  readonly workspaceError = this.workspace.error;
  readonly healthLoading = this.workspace.loading;
  readonly activeRuns = computed(() => activeRunCount(this.runs()));

  readonly statusLabel = computed(() => {
    if (this.workspaceError()) return 'Unreachable';
    const status = this.workspace.status();
    if (!status) return 'Checking';
    return status.status === 'ok' ? 'Operational' : 'Degraded';
  });

  readonly statusTone = computed<'ok' | 'warn' | 'bad' | ''>(() => {
    if (this.workspaceError()) return 'bad';
    const status = this.workspace.status();
    if (!status) return '';
    return status.status === 'ok' ? 'ok' : 'warn';
  });

  readonly version = computed(() => this.workspace.status()?.version ?? '—');
  readonly backend = computed(() => this.workspace.status()?.registry_backend ?? '—');
  readonly registryLoaded = computed(() =>
    this.workspace.status()?.registry_loaded ? 'Yes' : 'No',
  );
  readonly lastReloadError = computed(() => this.workspace.status()?.last_reload_error ?? null);
  readonly signedInRole = computed(() => {
    const role = this.workspace.me()?.role ?? '';
    return role ? role.charAt(0).toUpperCase() + role.slice(1) : '—';
  });

  async ngOnInit(): Promise<void> {
    await this.workspace.ensureLoaded();
    void this.loadRuns();
  }

  selectTab(tab: MonitorTab): void {
    this.activeTab.set(tab);
    if (tab === 'runs' && !this.runs() && !this.runsLoading()) {
      void this.loadRuns();
    } else if (tab === 'approvals' && !this.approvals() && !this.approvalsLoading()) {
      void this.loadApprovals();
    } else if (tab === 'health') {
      void this.workspace.refresh();
      if (!this.auditEvents() && !this.auditLoading()) {
        void this.loadAudit();
      }
    }
  }

  async loadRuns(): Promise<void> {
    if (this.runsLoading()) return;
    this.runsLoading.set(true);
    this.runsError.set(null);
    try {
      const result = await this.api.listRuns(this.runStatusFilter());
      this.runs.set(result);
      const selected = this.selectedRun();
      if (selected) {
        const refreshed = result.items.find((run) => run.request_id === selected.request_id);
        if (refreshed) {
          this.selectedRun.set(refreshed);
        }
      }
    } catch (error) {
      this.runsError.set(this.describeError(error, 'Could not load runs'));
    } finally {
      this.runsLoading.set(false);
    }
  }

  setRunStatusFilter(value: string): void {
    this.runStatusFilter.set(value === 'all' ? 'all' : 'active');
    void this.loadRuns();
  }

  async openRun(run: RunRecordView): Promise<void> {
    this.selectedRun.set(run);
    this.runDetailError.set(null);
    this.runDetailLoading.set(true);
    try {
      const detail = await this.api.getRun(run.request_id);
      if (this.selectedRun()?.request_id === run.request_id) {
        this.selectedRun.set(detail);
      }
    } catch (error) {
      if (this.selectedRun()?.request_id === run.request_id) {
        this.runDetailError.set(this.describeError(error, 'Could not load run detail'));
      }
    } finally {
      this.runDetailLoading.set(false);
    }
  }

  closeRun(): void {
    this.selectedRun.set(null);
    this.runDetailError.set(null);
  }

  async cancelRun(requestId: string): Promise<void> {
    if (!this.canOperate() || this.cancelBusy()) return;
    this.cancelBusy.set(requestId);
    this.runsError.set(null);
    try {
      const result = await this.api.cancelRun(requestId);
      if (result.cancelled > 0) {
        this.notifications.notify(
          `Cancellation requested for ${result.request_ids.length} run(s)`,
          'ok',
        );
      } else {
        const reason = result.skipped[0]?.reason;
        this.notifications.notify(
          reason ? `Cancel skipped: ${reason}` : 'Nothing to cancel',
          'info',
        );
      }
      await this.loadRuns();
      if (this.selectedRun()?.request_id === requestId) {
        await this.openRun(this.selectedRun()!);
      }
    } catch (error) {
      this.runsError.set(this.describeError(error, 'Cancel failed'));
    } finally {
      this.cancelBusy.set(null);
    }
  }

  async cancelAllRuns(): Promise<void> {
    if (!this.canOperate() || this.cancelAllBusy()) return;
    this.cancelAllBusy.set(true);
    this.runsError.set(null);
    try {
      const result = await this.api.cancelAllRuns();
      this.notifications.notify(
        result.cancelled > 0
          ? `Cancellation requested for ${result.cancelled} run(s)`
          : 'No active runs to cancel',
        result.cancelled > 0 ? 'ok' : 'info',
      );
      await this.loadRuns();
    } catch (error) {
      this.runsError.set(this.describeError(error, 'Cancel all failed'));
    } finally {
      this.cancelAllBusy.set(false);
    }
  }

  async loadApprovals(): Promise<void> {
    if (this.approvalsLoading()) return;
    this.approvalsLoading.set(true);
    this.approvalsError.set(null);
    try {
      const result = await this.api.listApprovals(this.approvalStatusFilter());
      this.approvals.set(result.approvals);
    } catch (error) {
      this.approvals.set(null);
      this.approvalsError.set(this.describeError(error, 'Could not load approvals'));
    } finally {
      this.approvalsLoading.set(false);
    }
  }

  setApprovalStatusFilter(value: string): void {
    this.approvalStatusFilter.set(value === 'all' ? 'all' : 'pending');
    void this.loadApprovals();
  }

  async loadAudit(): Promise<void> {
    if (this.auditLoading()) return;
    this.auditLoading.set(true);
    this.auditError.set(null);
    try {
      const result = await this.api.listAudit(100, this.auditEventFilter());
      this.auditEvents.set(result.items);
    } catch (error) {
      this.auditEvents.set(null);
      this.auditError.set(this.describeError(error, 'Could not load audit events'));
    } finally {
      this.auditLoading.set(false);
    }
  }

  setAuditEventFilter(event: Event): void {
    this.auditEventFilter.set((event.target as HTMLInputElement).value);
  }

  clearAuditFilter(): void {
    this.auditEventFilter.set('');
    void this.loadAudit();
  }

  updateApprovalReason(approvalId: string, event: Event): void {
    const value = (event.target as HTMLInputElement).value;
    this.approvalReasons.update((current) => ({
      ...current,
      [approvalId]: value,
    }));
  }

  reasonFor(approvalId: string): string {
    return this.approvalReasons()[approvalId] ?? '';
  }

  async decideApproval(approval: ApprovalView, decision: 'approve' | 'deny'): Promise<void> {
    if (!this.canDecide() || this.decisionBusy()) return;
    this.decisionBusy.set(approval.id);
    this.approvalsError.set(null);
    try {
      await this.api.decideApproval(approval.id, decision, this.reasonFor(approval.id));
      this.approvalReasons.update((current) => {
        const next = { ...current };
        delete next[approval.id];
        return next;
      });
      this.notifications.notify(
        `${decision === 'approve' ? 'Approved' : 'Denied'} ${approval.tool ?? approval.id}`,
        'ok',
      );
      await this.loadApprovals();
      await this.loadRuns();
    } catch (error) {
      this.approvalsError.set(this.describeError(error, 'Decision failed'));
    } finally {
      this.decisionBusy.set(null);
    }
  }

  async refreshHealth(): Promise<void> {
    await this.workspace.refresh();
    await this.loadAudit();
  }

  previewText(approval: ApprovalView): string {
    return formatApprovalPreview(approval.preview);
  }

  auditDetail(event: AuditEvent): string {
    const parts: string[] = [];
    for (const key of [
      'resource',
      'agent_id',
      'workflow_id',
      'request_id',
      'approval_id',
      'path',
    ]) {
      const value = event[key];
      if (typeof value === 'string' && value.trim()) {
        parts.push(`${key.replace('_id', '')}: ${value}`);
      }
    }
    if (typeof event['reason'] === 'string' && event['reason'].trim()) {
      parts.push(`reason: ${event['reason']}`);
    }
    return parts.join(' · ') || '—';
  }

  formatDate(value: string | null | undefined): string {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat(undefined, {
      year: 'numeric',
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    }).format(date);
  }

  runTone(run: RunRecordView): 'ok' | 'warn' | 'bad' | 'neutral' {
    return runStatusTone(run.status);
  }

  approvalTone(approval: ApprovalView): 'ok' | 'warn' | 'bad' | 'neutral' {
    if (approval.status === 'approved') return 'ok';
    if (approval.status === 'denied') return 'bad';
    if (approval.status === 'cancelled' || approval.status === 'expired') return 'bad';
    if (approval.status === 'pending') return 'warn';
    return 'neutral';
  }

  private describeError(error: unknown, fallback: string): string {
    if (error instanceof ApiError) return error.message;
    return error instanceof Error ? error.message : fallback;
  }
}
