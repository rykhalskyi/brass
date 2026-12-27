import { signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';

import { ApiClient, ApprovalView, RunList } from '../api/api-client';
import { WorkspaceService } from '../api/workspace.service';
import { NotificationService } from '../shared/notification.service';
import { formatApprovalPreview, activeRunCount, runStatusTone } from './monitor.page';
import { MonitorPage } from './monitor.page';

function approval(overrides: Partial<ApprovalView> = {}): ApprovalView {
  return {
    id: 'apr_1',
    status: 'pending',
    actor: 'user:alice',
    agent_id: 'general_assistant',
    server: 'sandbox',
    tool: 'exec',
    preview: { cmd: 'echo hi', nested: { count: 1 } },
    created_at: '2026-12-27T10:00:00Z',
    expires_at: '2026-12-27T10:10:00Z',
    reason: '',
    resume_status: 'not_started',
    ...overrides,
  };
}

describe('Monitor helpers', () => {
  it('maps run statuses to visual tones', () => {
    expect(runStatusTone('completed')).toBe('ok');
    expect(runStatusTone('running')).toBe('neutral');
    expect(runStatusTone('waiting_approval')).toBe('warn');
    expect(runStatusTone('failed')).toBe('bad');
    expect(runStatusTone('cancelled')).toBe('bad');
    expect(runStatusTone('unknown')).toBe('neutral');
  });

  it('counts active and waiting runs only', () => {
    const runs = {
      total: 4,
      items: [
        { status: 'running' },
        { status: 'waiting_approval' },
        { status: 'cancelling' },
        { status: 'completed' },
      ],
    } as RunList;
    expect(activeRunCount(runs)).toBe(3);
    expect(activeRunCount(null)).toBe(0);
  });

  it('pretty-prints object approval previews', () => {
    expect(formatApprovalPreview({ cmd: 'echo hi' })).toBe('{\n  "cmd": "echo hi"\n}');
    expect(formatApprovalPreview(null)).toBe('');
  });
});

describe('MonitorPage approvals preview', () => {
  it('renders the preview JSON instead of [object Object]', async () => {
    const workspaceStub = {
      me: signal({ id: 'admin', role: 'admin', actor: 'admin:admin' }),
      status: signal(null),
      error: signal(null),
      loading: signal(false),
      ensureLoaded: () => Promise.resolve(),
      refresh: () => Promise.resolve(),
    };
    const apiStub = {
      listRuns: async () => ({ items: [], total: 0 }),
      listApprovals: async () => ({ approvals: [], total: 0 }),
      listAudit: async () => ({ items: [], total: 0 }),
      decideApproval: async () => ({}),
      cancelRun: async () => ({ cancelled: 0, request_ids: [], skipped: [] }),
      cancelAllRuns: async () => ({ cancelled: 0, request_ids: [], skipped: [] }),
    };
    await TestBed.configureTestingModule({
      imports: [MonitorPage],
      providers: [
        { provide: ApiClient, useValue: apiStub },
        { provide: WorkspaceService, useValue: workspaceStub },
        { provide: NotificationService, useValue: { notify: () => undefined } },
      ],
    }).compileComponents();
    const fixture = TestBed.createComponent(MonitorPage);
    fixture.detectChanges();
    await fixture.whenStable();

    fixture.componentInstance.activeTab.set('approvals');
    fixture.componentInstance.approvals.set([approval()]);
    fixture.detectChanges();

    const text = fixture.nativeElement.textContent as string;
    expect(text).toContain('echo hi');
    expect(text).not.toContain('[object Object]');
  });
});
