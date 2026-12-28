import { Injectable, inject } from '@angular/core';

import type { RegistryCatalogueItem } from '../config/registry-catalogue';
import { SessionService } from '../auth/session.service';
import type { components } from './schema';

export type AdminMe = components['schemas']['AdminMeResponse'];
export type AdminRole = components['schemas']['AdminRole'];
export type AdminStatus = components['schemas']['AdminStatusResponse'];
export type RegistryKind = components['schemas']['RegistryKind'];
export type RegistryKindCount = components['schemas']['RegistryKindCount'];
export type RegistryKindSummary = components['schemas']['RegistryKindSummary'];
export type RegistryList = components['schemas']['RegistryListResponse'];
export type RegistryRecord = components['schemas']['RegistryRecordView'];
export type RegistrySummary = components['schemas']['RegistrySummaryResponse'];
export type RegistryHistory = components['schemas']['RegistryHistoryResponse'];
export type RegistryHistoryItem = components['schemas']['RegistryHistoryItemView'];
export type RegistryValidate = components['schemas']['RegistryValidateResponse'];
export type ReloadResponse = components['schemas']['ReloadResponse'];
export type DeletedResponse = components['schemas']['DeletedResponse'];
export type RunRecordView = components['schemas']['RunRecordResponse'];
export type RunList = components['schemas']['RunListResponse'];
export type CancelRunResponse = components['schemas']['CancelResponse'];
export type ApprovalView = components['schemas']['ApprovalView'];
export type ApprovalList = components['schemas']['AdminApprovalListResponse'];
export type ChatModelOption = components['schemas']['ChatModelOption'];
export type ChatModelsResponse = components['schemas']['ChatModelsResponse'];
export type ConversationView = components['schemas']['ConversationView'];
export type ConversationList = components['schemas']['ConversationListResponse'];
export type ConversationDetail = components['schemas']['ConversationDetailResponse'];
export type ConversationMessages = components['schemas']['ConversationMessagesResponse'];
export type ChatMessageView = components['schemas']['ChatMessageView'];

export interface OwnApprovalList {
  approvals: ApprovalView[];
}

export interface OwnApprovalDecisionResponse {
  approval: ApprovalView;
  decision: string;
  status: string | null;
  final: string | null;
  result: Record<string, unknown> | null;
}

export interface AuditEvent {
  event?: string;
  outcome?: string;
  actor?: string;
  role?: string;
  resource?: string | null;
  reason?: string | null;
  request_id?: string | null;
  conversation_id?: string | null;
  agent_id?: string | null;
  workflow_id?: string | null;
  approval_id?: string | null;
  timestamp?: string;
  [key: string]: unknown;
}

export interface AuditEventList {
  items: AuditEvent[];
  total: number;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly persisted?: boolean,
    readonly applied?: boolean,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

@Injectable({ providedIn: 'root' })
export class ApiClient {
  private readonly session = inject(SessionService);

  getMe(): Promise<AdminMe> {
    return this.request<AdminMe>('GET', '/api/me');
  }

  getStatus(): Promise<AdminStatus> {
    return this.request<AdminStatus>('GET', '/api/status');
  }

  getRegistries(): Promise<RegistrySummary> {
    return this.request<RegistrySummary>('GET', '/api/registries');
  }

  getRegistryRecords(path: string): Promise<RegistryList> {
    return this.request<RegistryList>('GET', path);
  }

  getRegistryRecord(item: RegistryCatalogueItem, recordId: string): Promise<RegistryRecord> {
    if (item.fixed) {
      return this.getRegistryRecords(item.path).then((list) => {
        const record = list.items.find((candidate) => candidate.id === recordId);
        if (!record) {
          throw new ApiError(404, 'not_found', `${item.kind} '${recordId}' not found`);
        }
        return record;
      });
    }
    return this.request<RegistryRecord>('GET', `${item.path}/${encodeURIComponent(recordId)}`);
  }

  getRegistryHistory(path: string): Promise<RegistryHistory> {
    return this.request<RegistryHistory>('GET', path);
  }

  getRecordHistory(item: RegistryCatalogueItem, recordId: string): Promise<RegistryHistory> {
    return this.getRegistryHistory(`${item.path}/${encodeURIComponent(recordId)}/history`);
  }

  createRecord(
    item: RegistryCatalogueItem,
    payload: Record<string, unknown>,
  ): Promise<RegistryRecord> {
    return this.request<RegistryRecord>('POST', item.writePath, payload);
  }

  updateRecord(
    item: RegistryCatalogueItem,
    recordId: string,
    payload: Record<string, unknown>,
  ): Promise<RegistryRecord> {
    const path = item.fixed ? item.writePath : `${item.writePath}/${encodeURIComponent(recordId)}`;
    return this.request<RegistryRecord>('PUT', path, payload);
  }

  deleteRecord(item: RegistryCatalogueItem, recordId: string): Promise<DeletedResponse> {
    return this.request<DeletedResponse>(
      'DELETE',
      `${item.writePath}/${encodeURIComponent(recordId)}`,
    );
  }

  setRecordEnabled(
    item: RegistryCatalogueItem,
    recordId: string,
    enabled: boolean,
  ): Promise<RegistryRecord> {
    return this.request<RegistryRecord>(
      'POST',
      `${item.writePath}/${encodeURIComponent(recordId)}/${enabled ? 'enable' : 'disable'}`,
    );
  }

  validateRecord(
    item: RegistryCatalogueItem,
    payload: Record<string, unknown>,
    mode: 'auto' | 'create' | 'update' = 'auto',
  ): Promise<RegistryValidate> {
    return this.request<RegistryValidate>(
      'POST',
      `${item.writePath}/validate?mode=${mode}`,
      payload,
    );
  }

  reloadRegistry(): Promise<ReloadResponse> {
    return this.request<ReloadResponse>('POST', '/api/registry/reload');
  }

  listRuns(status: 'active' | 'all' | string = 'active'): Promise<RunList> {
    const query = new URLSearchParams({ status });
    return this.request<RunList>('GET', `/api/runs?${query.toString()}`);
  }

  getRun(requestId: string): Promise<RunRecordView> {
    return this.request<RunRecordView>('GET', `/api/runs/${encodeURIComponent(requestId)}`);
  }

  cancelRun(requestId: string): Promise<CancelRunResponse> {
    return this.request<CancelRunResponse>(
      'POST',
      `/api/runs/${encodeURIComponent(requestId)}/cancel`,
    );
  }

  cancelAllRuns(): Promise<CancelRunResponse> {
    return this.request<CancelRunResponse>('POST', '/api/runs/cancel-all');
  }

  listApprovals(
    status: 'pending' | 'all' | string = 'pending',
    limit = 100,
  ): Promise<ApprovalList> {
    const query = new URLSearchParams({ status, limit: String(limit) });
    return this.request<ApprovalList>('GET', `/api/admin/approvals?${query.toString()}`);
  }

  getApproval(approvalId: string): Promise<ApprovalView> {
    return this.request<ApprovalView>(
      'GET',
      `/api/admin/approvals/${encodeURIComponent(approvalId)}`,
    );
  }

  decideApproval(
    approvalId: string,
    decision: 'approve' | 'deny',
    reason?: string | null,
  ): Promise<unknown> {
    const body: Record<string, unknown> = { decision };
    if (reason && reason.trim()) {
      body['reason'] = reason.trim();
    }
    return this.request<unknown>(
      'POST',
      `/api/admin/approvals/${encodeURIComponent(approvalId)}/decision`,
      body,
    );
  }

  listAudit(limit = 100, event?: string): Promise<AuditEventList> {
    const query = new URLSearchParams({ limit: String(limit) });
    if (event && event.trim()) {
      query.set('event', event.trim());
    }
    return this.request<AuditEventList>('GET', `/api/audit?${query.toString()}`);
  }

  listConversations(limit = 100): Promise<ConversationList> {
    const query = new URLSearchParams({ limit: String(limit) });
    return this.request<ConversationList>('GET', `/api/conversations?${query.toString()}`);
  }

  createConversation(payload: {
    id?: string;
    title?: string;
    model?: string;
  } = {}): Promise<ConversationView> {
    return this.request<ConversationView>('POST', '/api/conversations', payload);
  }

  getConversation(conversationId: string): Promise<ConversationDetail> {
    return this.request<ConversationDetail>(
      'GET',
      `/api/conversations/${encodeURIComponent(conversationId)}`,
    );
  }

  getConversationMessages(conversationId: string): Promise<ConversationMessages> {
    return this.request<ConversationMessages>(
      'GET',
      `/api/conversations/${encodeURIComponent(conversationId)}/messages`,
    );
  }

  deleteConversation(conversationId: string): Promise<{ deleted: boolean }> {
    return this.request<{ deleted: boolean }>(
      'DELETE',
      `/api/conversations/${encodeURIComponent(conversationId)}`,
    );
  }

  getChatModels(): Promise<ChatModelsResponse> {
    return this.request<ChatModelsResponse>('GET', '/api/chat/models');
  }

  listOwnApprovals(
    status: 'pending' | 'all' = 'pending',
    conversationId?: string,
  ): Promise<OwnApprovalList> {
    const query = new URLSearchParams({ status, scope: 'mine' });
    if (conversationId) {
      query.set('conversation_id', conversationId);
    }
    return this.request<OwnApprovalList>('GET', `/api/approvals?${query.toString()}`);
  }

  decideOwnApproval(
    approvalId: string,
    decision: 'approve' | 'deny',
    reason?: string | null,
  ): Promise<OwnApprovalDecisionResponse> {
    const body: Record<string, unknown> = { decision };
    if (reason && reason.trim()) {
      body['reason'] = reason.trim();
    }
    return this.request<OwnApprovalDecisionResponse>(
      'POST',
      `/api/approvals/${encodeURIComponent(approvalId)}/decision`,
      body,
    );
  }

  async request<T>(
    method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
    path: string,
    body?: unknown,
  ): Promise<T> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
    }
    if (method !== 'GET') {
      const csrf = this.session.csrfToken();
      if (csrf) {
        headers['X-Brass-CSRF'] = csrf;
      }
    }
    let response: Response;
    try {
      response = await fetch(path, {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new ApiError(0, 'network_error', 'Brass backend is not reachable');
    }
    return this.parse<T>(response);
  }

  private async parse<T>(response: Response): Promise<T> {
    let payload: unknown = null;
    const contentType = response.headers.get('content-type') ?? '';
    if (contentType.includes('application/json')) {
      payload = await response.json();
    }
    if (!response.ok) {
      const body = (payload ?? {}) as {
        error?: string;
        detail?: string;
        persisted?: boolean;
        applied?: boolean;
      };
      const code = body.error ?? 'request_failed';
      const message = body.detail ?? body.error ?? `Request failed (${response.status})`;
      throw new ApiError(response.status, code, message, body.persisted, body.applied);
    }
    return payload as T;
  }
}
