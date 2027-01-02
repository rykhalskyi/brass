import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import {
  LucideRefreshCw,
  LucideSend,
  LucideSquare,
  LucideTrash2,
} from '@lucide/angular';

import {
  ApiClient,
  ApiError,
  ChatMessageView,
  ChatModelOption,
  ConversationView,
} from '../api/api-client';
import { SessionService } from '../auth/session.service';
import {
  ChatActivityEvent,
  ChatApprovalPayload,
  ChatBrassMetadata,
  ChatRouteMetadata,
  ChatStreamFrame,
  approvalTone,
  extractApprovalMarkers,
  formatChatPreview,
  isApprovalExpired,
  mergeApprovals,
  newConversationId,
  newLocalMessageId,
  parseSseBuffer,
} from '../chat/chat-helpers';
import { renderMarkdown } from '../config/markdown';
import { ConfirmChatDeleteDialogComponent } from '../shared/dialogs';
import { NotificationService } from '../shared/notification.service';

export interface DisplayMessage {
  id: string;
  conversation_id: string;
  role: string;
  content: string;
  created_at: string;
  request_id?: string | null;
  trace_id?: string | null;
  trace_url?: string | null;
  agent_id?: string | null;
  workflow_id?: string | null;
  status?: string | null;
  citations?: Array<Record<string, unknown>>;
  approval?: ChatApprovalPayload | null;
  route?: ChatRouteMetadata | null;
  activity?: ChatActivityEvent[];
  streaming?: boolean;
  error?: string | null;
}

export interface MessageTarget {
  kind: 'agent' | 'workflow' | 'gateway';
  id: string;
  label: string;
  name: string;
}

function fromServerMessage(message: ChatMessageView): DisplayMessage {
  const route = (message.route as ChatRouteMetadata | null | undefined) ?? null;
  const activity = (message.activity as ChatActivityEvent[] | undefined) ?? [];
  return {
    id: message.id,
    conversation_id: message.conversation_id,
    role: message.role,
    content: message.content,
    created_at: message.created_at,
    request_id: message.request_id ?? null,
    trace_id: message.trace_id ?? null,
    trace_url: message.trace_url ?? null,
    agent_id: message.agent_id ?? null,
    workflow_id: message.workflow_id ?? null,
    status: message.status ?? null,
    citations: message.citations ?? [],
    approval: (message.approval as ChatApprovalPayload | null | undefined) ?? null,
    route,
    activity,
  };
}

@Component({
  selector: 'app-chat-page',
  standalone: true,
  imports: [
    LucideRefreshCw,
    LucideSend,
    LucideSquare,
    LucideTrash2,
    ConfirmChatDeleteDialogComponent,
  ],
  styleUrl: './chat.page.css',
  templateUrl: './chat.page.html',
})
export class ChatPage implements OnInit, OnDestroy {
  private readonly api = inject(ApiClient);
  private readonly session = inject(SessionService);
  private readonly notifications = inject(NotificationService);

  readonly conversations = signal<ConversationView[] | null>(null);
  readonly conversationsLoading = signal(false);
  readonly conversationsError = signal<string | null>(null);
  readonly deleteTarget = signal<ConversationView | null>(null);
  readonly deleteBusy = signal(false);
  readonly activeConversationId = signal<string | null>(null);
  readonly activeTitle = computed(() => {
    const id = this.activeConversationId();
    if (!id) return 'New conversation';
    const match = (this.conversations() ?? []).find((item) => item.id === id);
    return match?.title || 'Conversation';
  });

  readonly messages = signal<DisplayMessage[]>([]);
  readonly messagesLoading = signal(false);
  readonly messagesError = signal<string | null>(null);

  readonly models = signal<ChatModelOption[]>([]);
  readonly modelsLoading = signal(false);
  readonly modelsError = signal<string | null>(null);
  readonly selectedModel = signal('brass');
  readonly selectedModelOption = computed(
    () => this.models().find((item) => item.id === this.selectedModel()) ?? null,
  );

  readonly draft = signal('');
  readonly streaming = signal(false);
  readonly sendError = signal<string | null>(null);
  readonly approvalBusy = signal<string | null>(null);
  readonly approvalReasons = signal<Record<string, string>>({});

  readonly hasPendingApprovals = computed(() =>
    this.messages().some((message) =>
      this.approvalsFor(message).some(
        (approval) => approval.status === 'pending' && !isApprovalExpired(approval),
      ),
    ),
  );

  private abortController: AbortController | null = null;
  private pollTimer: ReturnType<typeof setTimeout> | null = null;

  async ngOnInit(): Promise<void> {
    await Promise.all([this.loadModels(), this.loadConversations()]);
  }

  ngOnDestroy(): void {
    this.clearPollTimer();
    this.abortController?.abort();
  }

  async loadModels(): Promise<void> {
    if (this.modelsLoading()) return;
    this.modelsLoading.set(true);
    this.modelsError.set(null);
    try {
      const result = await this.api.getChatModels();
      this.models.set(result.items);
      if (!result.items.some((item) => item.id === this.selectedModel())) {
        this.selectedModel.set(result.default_model || 'brass');
      }
    } catch (error) {
      this.modelsError.set(this.describeError(error, 'Could not load models'));
      if (this.models().length === 0) {
        this.models.set([
          {
            id: 'brass',
            kind: 'gateway',
            name: 'Brass router',
            description: 'Automatic routing across enabled specialists and workflows.',
          },
        ]);
      }
    } finally {
      this.modelsLoading.set(false);
    }
  }

  async loadConversations(): Promise<void> {
    if (this.conversationsLoading()) return;
    this.conversationsLoading.set(true);
    this.conversationsError.set(null);
    try {
      const result = await this.api.listConversations();
      this.conversations.set(result.items);
    } catch (error) {
      this.conversationsError.set(this.describeError(error, 'Could not load conversations'));
      if (this.conversations() === null) {
        this.conversations.set([]);
      }
    } finally {
      this.conversationsLoading.set(false);
    }
  }

  selectModel(event: Event): void {
    this.selectedModel.set((event.target as HTMLSelectElement).value);
  }

  updateDraft(event: Event): void {
    this.draft.set((event.target as HTMLTextAreaElement).value);
  }

  onDraftKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void this.send();
    }
  }

  newConversation(): void {
    if (this.streaming()) return;
    this.clearPollTimer();
    this.activeConversationId.set(null);
    this.messages.set([]);
    this.messagesError.set(null);
    this.sendError.set(null);
    this.approvalReasons.set({});
  }

  requestDeleteConversation(conversation: ConversationView, event: Event): void {
    event.stopPropagation();
    if (this.streaming() || this.deleteBusy()) return;
    this.deleteTarget.set(conversation);
  }

  cancelDeleteConversation(): void {
    if (this.deleteBusy()) return;
    this.deleteTarget.set(null);
  }

  async confirmDeleteConversation(): Promise<void> {
    const target = this.deleteTarget();
    if (!target || this.deleteBusy()) return;
    this.deleteBusy.set(true);
    this.conversationsError.set(null);
    try {
      await this.api.deleteConversation(target.id);
      this.deleteTarget.set(null);
      this.conversations.update((items) =>
        (items ?? []).filter((item) => item.id !== target.id),
      );
      if (this.activeConversationId() === target.id) {
        this.clearPollTimer();
        this.activeConversationId.set(null);
        this.messages.set([]);
        this.messagesError.set(null);
        this.sendError.set(null);
        this.approvalReasons.set({});
      }
      await this.loadConversations();
      this.notifications.notify('Conversation deleted', 'ok');
    } catch (error) {
      this.conversationsError.set(this.describeError(error, 'Could not delete conversation'));
      this.deleteTarget.set(null);
    } finally {
      this.deleteBusy.set(false);
    }
  }

  async openConversation(conversation: ConversationView): Promise<void> {
    if (this.streaming()) return;
    this.activeConversationId.set(conversation.id);
    this.messagesError.set(null);
    this.sendError.set(null);
    this.approvalReasons.set({});
    await this.loadMessages(conversation.id);
  }

  async loadMessages(conversationId: string, silent = false): Promise<boolean> {
    if (!silent) {
      this.messagesLoading.set(true);
      this.messagesError.set(null);
    }
    try {
      const detail = await this.api.getConversation(conversationId);
      if (this.activeConversationId() !== conversationId) return false;
      this.messages.set(detail.messages.map(fromServerMessage));
      if (detail.conversation.model) {
        this.selectedModel.set(detail.conversation.model);
      }
      this.scheduleApprovalPoll();
      return true;
    } catch (error) {
      if (!silent) {
        this.messagesError.set(this.describeError(error, 'Could not load messages'));
      }
      return false;
    } finally {
      if (!silent) {
        this.messagesLoading.set(false);
      }
    }
  }

  async send(): Promise<void> {
    const content = this.draft().trim();
    if (!content || this.streaming()) return;
    this.sendError.set(null);
    let conversationId = this.activeConversationId();
    if (!conversationId) {
      conversationId = newConversationId();
      this.activeConversationId.set(conversationId);
    }
    const previous = this.messages().filter((message) => !message.streaming);
    const outgoing = [
      ...previous
        .filter(
          (message) =>
            (message.role === 'user' || message.role === 'assistant') &&
            message.status !== 'failed',
        )
        .map((message) => ({
          role: message.role,
          content: extractApprovalMarkers(message.content).text,
        }))
        .filter((message) => message.content.trim().length > 0),
      { role: 'user', content },
    ];
    const now = new Date().toISOString();
    const userMessage: DisplayMessage = {
      id: newLocalMessageId('user'),
      conversation_id: conversationId,
      role: 'user',
      content,
      created_at: now,
    };
    const assistantId = newLocalMessageId('assistant');
    const selectedOption = this.selectedModelOption();
    const initialStatus =
      selectedOption && selectedOption.kind !== 'gateway'
        ? `Starting ${selectedOption.kind} ${selectedOption.name}…`
        : 'Routing request through Brass…';
    const assistantMessage: DisplayMessage = {
      id: assistantId,
      conversation_id: conversationId,
      role: 'assistant',
      content: '',
      created_at: now,
      status: 'streaming',
      streaming: true,
      activity: [
        {
          kind: 'status',
          text: initialStatus,
          done: false,
          created_at: now,
        },
      ],
    };
    this.messages.set([...this.messages(), userMessage, assistantMessage]);
    this.draft.set('');
    this.streaming.set(true);

    const controller = new AbortController();
    this.abortController = controller;
    const csrf = this.session.csrfToken();
    try {
      const response = await fetch('/v1/chat/completions', {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          ...(csrf ? { 'X-Brass-CSRF': csrf } : {}),
        },
        body: JSON.stringify({
          model: this.selectedModel(),
          conversation_id: conversationId,
          stream: true,
          messages: outgoing,
        }),
        signal: controller.signal,
      });
      if (!response.ok) {
        const payload = (await response.json().catch(() => ({}))) as {
          error?: string;
          detail?: string;
        };
        throw new Error(payload.detail ?? payload.error ?? `Request failed (${response.status})`);
      }
      if (!response.body) {
        throw new Error('Streaming response is not available');
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let metadata: ChatBrassMetadata | null = null;
      let commentError = false;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parsed = parseSseBuffer(buffer);
        buffer = parsed.rest;
        for (const event of parsed.events) {
          if (event.comment) {
            if (event.comment.toLowerCase().includes('error')) {
              commentError = true;
            }
            continue;
          }
          if (!event.data || event.data === '[DONE]') continue;
          let frame: ChatStreamFrame;
          try {
            frame = JSON.parse(event.data) as ChatStreamFrame;
          } catch {
            continue;
          }
          const frameMetadata = this.applyFrame(frame, assistantId);
          if (frameMetadata) {
            metadata = frameMetadata;
          }
        }
      }
      buffer += decoder.decode();
      if (buffer.trim()) {
        const parsed = parseSseBuffer(`${buffer}\n\n`);
        for (const event of parsed.events) {
          if (!event.data || event.data === '[DONE]') continue;
          try {
            const frame = JSON.parse(event.data) as ChatStreamFrame;
            const frameMetadata = this.applyFrame(frame, assistantId);
            if (frameMetadata) metadata = frameMetadata;
          } catch {
            // Ignore malformed trailing frames.
          }
        }
      }
      this.updateMessage(assistantId, (message) => ({
        ...message,
        streaming: false,
        status: message.status === 'streaming' ? metadata?.status ?? 'ok' : message.status,
        activity: (message.activity ?? []).map((event) => ({ ...event, done: true })),
      }));
      if (commentError) {
        this.appendActivity(assistantId, {
          kind: 'status',
          text: 'The response stream reported an error.',
          done: true,
        });
        this.sendError.set('The response stream reported an error. Partial output is shown.');
      }
      this.scheduleApprovalPoll();
    } catch (error) {
      if (controller.signal.aborted) {
        this.updateMessage(assistantId, (message) => ({
          ...message,
          streaming: false,
          status: 'cancelled',
          content: message.content || 'Run cancelled.',
          activity: [
            ...(message.activity ?? []).map((event) => ({ ...event, done: true })),
            { kind: 'status', text: 'Run stopped.', done: true },
          ],
        }));
      } else {
        const detail = this.describeError(error, 'Chat request failed');
        this.sendError.set(detail);
        this.appendActivity(assistantId, {
          kind: 'status',
          text: detail,
          done: true,
        });
        this.messages.update((list) =>
          list.map((message) =>
            message.id === assistantId
              ? {
                  ...message,
                  streaming: false,
                  status: 'failed',
                  content: message.content || 'Run failed.',
                }
              : message,
          ),
        );
      }
    } finally {
      this.streaming.set(false);
      this.abortController = null;
      await this.loadConversations();
      this.scheduleApprovalPoll();
    }
  }

  stopStreaming(): void {
    if (!this.streaming()) return;
    const assistant = this.messages().find((message) => message.streaming);
    if (assistant) {
      this.appendActivity(assistant.id, {
        kind: 'status',
        text: 'Stopping…',
        done: false,
      });
    }
    this.abortController?.abort();
  }

  dismissError(): void {
    this.sendError.set(null);
  }

  async retryMessages(): Promise<void> {
    const conversationId = this.activeConversationId();
    if (conversationId) {
      await this.loadMessages(conversationId);
    }
  }

  private applyFrame(
    frame: ChatStreamFrame,
    assistantId: string,
  ): ChatBrassMetadata | null {
    if (frame.brass_status?.description) {
      this.addStatusEvent(
        assistantId,
        frame.brass_status.description,
        Boolean(frame.brass_status.done),
      );
    }
    let text = '';
    for (const choice of frame.choices ?? []) {
      const delta = choice.delta;
      if (delta?.content) {
        text += delta.content;
      }
    }
    if (text) {
      this.updateMessage(assistantId, (message) => ({
        ...message,
        content: message.content + text,
      }));
    }
    if (frame.brass) {
      const metadata = frame.brass;
      if (metadata.conversation_id) {
        this.updateMessage(assistantId, (message) => ({
          ...message,
          conversation_id: metadata.conversation_id ?? message.conversation_id,
        }));
      }
      this.updateMessage(assistantId, (message) => ({
        ...message,
        trace_id: metadata.trace_id ?? message.trace_id ?? null,
        trace_url: metadata.trace_url ?? message.trace_url ?? null,
        agent_id: metadata.agent_id ?? message.agent_id ?? null,
        workflow_id: metadata.workflow_id ?? message.workflow_id ?? null,
        route: metadata.route ?? message.route ?? null,
        status: metadata.status ?? message.status,
        citations: (metadata.citations as Array<Record<string, unknown>> | undefined) ?? message.citations ?? [],
        approval: metadata.approval ?? message.approval ?? null,
        activity: metadata.activity?.length ? metadata.activity : message.activity,
      }));
      return metadata;
    }
    return null;
  }

  private addStatusEvent(assistantId: string, text: string, done: boolean): void {
    const description = text.trim();
    if (!description) return;
    this.updateMessage(assistantId, (message) => {
      const activity = [...(message.activity ?? [])];
      const last = activity[activity.length - 1];
      if (last && last.text === description) {
        activity[activity.length - 1] = { ...last, done };
      } else {
        activity.push({
          kind: 'status',
          text: description,
          done,
          created_at: new Date().toISOString(),
        });
      }
      return { ...message, activity };
    });
  }

  private appendActivity(
    assistantId: string,
    event: ChatActivityEvent,
  ): void {
    this.updateMessage(assistantId, (message) => ({
      ...message,
      activity: [
        ...(message.activity ?? []),
        { ...event, created_at: event.created_at ?? new Date().toISOString() },
      ],
    }));
  }

  private updateMessage(
    messageId: string,
    updater: (message: DisplayMessage) => DisplayMessage,
  ): void {
    this.messages.update((list) =>
      list.map((message) => (message.id === messageId ? updater(message) : message)),
    );
  }

  approvalsFor(message: DisplayMessage): ChatApprovalPayload[] {
    const { approvals } = extractApprovalMarkers(message.content);
    return mergeApprovals(message.approval, approvals);
  }

  assistantText(message: DisplayMessage): string {
    return extractApprovalMarkers(message.content).text;
  }

  renderAssistant(message: DisplayMessage): string {
    const text = this.assistantText(message);
    return text ? renderMarkdown(text) : '';
  }

  previewText(approval: ChatApprovalPayload): string {
    return formatChatPreview(approval.preview);
  }

  approvalTone(approval: ChatApprovalPayload): 'ok' | 'warn' | 'bad' | 'neutral' {
    return approvalTone(approval);
  }

  approvalExpired(approval: ChatApprovalPayload): boolean {
    return isApprovalExpired(approval);
  }

  reasonFor(approvalId: string): string {
    return this.approvalReasons()[approvalId] ?? '';
  }

  updateApprovalReason(approvalId: string, event: Event): void {
    const value = (event.target as HTMLInputElement).value;
    this.approvalReasons.update((current) => ({ ...current, [approvalId]: value }));
  }

  async decideApproval(
    approval: ChatApprovalPayload,
    decision: 'approve' | 'deny',
  ): Promise<void> {
    if (this.approvalBusy()) return;
    this.approvalBusy.set(approval.id);
    this.sendError.set(null);
    try {
      const response = await this.api.decideOwnApproval(
        approval.id,
        decision,
        this.reasonFor(approval.id),
      );
      this.approvalReasons.update((current) => {
        const next = { ...current };
        delete next[approval.id];
        return next;
      });
      this.notifications.notify(
        `${decision === 'approve' ? 'Approved' : 'Denied'} ${approval.tool ?? approval.id}`,
        'ok',
      );
      const conversationId = this.activeConversationId();
      if (conversationId) {
        const refreshed = await this.loadMessages(conversationId, true);
        if (!refreshed && response.final) {
          this.messages.update((list) => [
            ...list,
            {
              id: newLocalMessageId('assistant'),
              conversation_id: conversationId,
              role: 'assistant',
              content: response.final ?? '',
              created_at: new Date().toISOString(),
              status: response.status ?? 'ok',
            },
          ]);
        }
        await this.loadConversations();
      }
    } catch (error) {
      this.sendError.set(this.describeError(error, 'Decision failed'));
      if (error instanceof ApiError && (error.status === 409 || error.status === 404)) {
        const conversationId = this.activeConversationId();
        if (conversationId) {
          await this.loadMessages(conversationId, true);
        }
      }
    } finally {
      this.approvalBusy.set(null);
      this.scheduleApprovalPoll();
    }
  }

  private clearPollTimer(): void {
    if (this.pollTimer !== null) {
      clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private scheduleApprovalPoll(): void {
    this.clearPollTimer();
    const conversationId = this.activeConversationId();
    if (!conversationId || this.streaming() || !this.hasPendingApprovals()) {
      return;
    }
    this.pollTimer = setTimeout(() => void this.pollApprovals(), 5000);
  }

  private async pollApprovals(): Promise<void> {
    this.pollTimer = null;
    const conversationId = this.activeConversationId();
    if (!conversationId || this.streaming()) return;
    try {
      const result = await this.api.listOwnApprovals('all', conversationId);
      if (this.activeConversationId() !== conversationId) return;
      const server = new Map(result.approvals.map((item) => [item.id, item]));
      let changed = false;
      for (const message of this.messages()) {
        for (const approval of this.approvalsFor(message)) {
          const remote = server.get(approval.id);
          if (remote && remote.status !== approval.status) {
            changed = true;
          }
        }
      }
      if (changed) {
        await this.loadMessages(conversationId, true);
        await this.loadConversations();
      }
    } catch {
      // Polling is best-effort; the inline approval card still works.
    } finally {
      this.scheduleApprovalPoll();
    }
  }

  messageTarget(message: DisplayMessage): MessageTarget | null {
    if (message.role === 'user') return null;
    const route = message.route;
    const workflowId =
      message.workflow_id && !message.workflow_id.startsWith('agent:')
        ? message.workflow_id
        : route?.workflow_id && !String(route.workflow_id).startsWith('agent:')
          ? String(route.workflow_id)
          : null;
    let agentId = message.agent_id ?? route?.agent_id ?? null;
    if (!agentId && message.workflow_id?.startsWith('agent:')) {
      agentId = message.workflow_id.slice('agent:'.length);
    }
    if (!agentId && typeof route?.workflow_id === 'string' && route.workflow_id.startsWith('agent:')) {
      agentId = route.workflow_id.slice('agent:'.length);
    }
    const models = this.models();
    if (workflowId) {
      const option = models.find((item) => item.id === workflowId);
      return {
        kind: 'workflow',
        id: workflowId,
        label: 'Workflow',
        name: option?.name ?? workflowId,
      };
    }
    if (agentId) {
      const option = models.find((item) => item.id === agentId);
      return {
        kind: 'agent',
        id: agentId,
        label: 'Agent',
        name: option?.name ?? agentId,
      };
    }
    return null;
  }

  routeReason(message: DisplayMessage): string {
    const reason = message.route?.reason;
    if (!reason) return '';
    const text = String(reason).replace(/_/g, ' ');
    const confidence = message.route?.confidence;
    if (typeof confidence === 'number' && reason !== 'explicit') {
      return `${text} · ${Math.round(confidence * 100)}%`;
    }
    return text;
  }

  modelLabel(option: ChatModelOption): string {
    if (option.kind === 'gateway') return option.name;
    return `${option.name} · ${option.kind}`;
  }

  formatTime(value: string | null | undefined): string {
    if (!value) return '';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat(undefined, {
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    }).format(date);
  }

  private describeError(error: unknown, fallback: string): string {
    if (error instanceof ApiError) return error.message;
    return error instanceof Error ? error.message : fallback;
  }
}
