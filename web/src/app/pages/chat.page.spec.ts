import { TestBed } from '@angular/core/testing';

import { ApiClient } from '../api/api-client';
import { NotificationService } from '../shared/notification.service';
import { ChatPage } from './chat.page';

describe('ChatPage', () => {
  function createPage(apiOverrides: Record<string, unknown> = {}) {
    const apiStub = {
      getChatModels: async () => ({
        default_model: 'brass',
        items: [
          {
            id: 'brass',
            kind: 'gateway',
            name: 'Brass router',
            description: 'Automatic routing.',
          },
          {
            id: 'general_assistant',
            kind: 'agent',
            name: 'General Assistant',
            description: 'General questions.',
          },
        ],
      }),
      listConversations: async () => ({ items: [], total: 0 }),
      getConversation: async () => ({
        conversation: {
          id: 'conv-1',
          title: 'Chat',
          model: 'brass',
          created_at: '2026-12-28T00:00:00Z',
          updated_at: '2026-12-28T00:00:00Z',
        },
        messages: [],
      }),
      listOwnApprovals: async () => ({ approvals: [] }),
      decideOwnApproval: async () => ({}),
      deleteConversation: async () => ({ deleted: true }),
      ...apiOverrides,
    };
    TestBed.configureTestingModule({
      imports: [ChatPage],
      providers: [
        { provide: ApiClient, useValue: apiStub },
        { provide: NotificationService, useValue: { notify: () => undefined } },
      ],
    });
    return TestBed.createComponent(ChatPage);
  }

  it('renders the welcome state and loads picker metadata', async () => {
    const fixture = createPage();
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
    const text = fixture.nativeElement.textContent as string;
    expect(text).toContain('Talk to Brass');
    expect(fixture.componentInstance.models().map((item) => item.id)).toContain(
      'general_assistant',
    );
  });

  it('renders assistant run metadata and activity meta messages', async () => {
    const fixture = createPage();
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.messages.set([
      {
        id: 'msg-meta',
        conversation_id: 'conv-1',
        role: 'assistant',
        content: 'Hello',
        created_at: '2026-12-28T00:00:00Z',
        agent_id: 'general_assistant',
        workflow_id: 'agent:general_assistant',
        route: { agent_id: 'general_assistant', reason: 'priority_fallback', confidence: 0.1 },
        activity: [
          { kind: 'status', text: 'Agent General Assistant is working…', done: true },
          { kind: 'status', text: 'Agent General Assistant finished', done: true },
        ],
      },
    ]);
    fixture.detectChanges();
    const element = fixture.nativeElement as HTMLElement;
    const text = element.textContent ?? '';
    expect(text).toContain('Agent · General Assistant');
    expect(text).toContain('priority fallback · 10%');
    expect(text).toContain('Agent General Assistant is working…');
    expect(text).toContain('Agent General Assistant finished');
  });

  it('keeps a failed request visible as a failed assistant message', async () => {
    const fixture = createPage();
    fixture.detectChanges();
    await fixture.whenStable();
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        status: 502,
        json: async () => ({ error: 'upstream failure' }),
      })),
    );
    try {
      const component = fixture.componentInstance;
      component.draft.set('fix the bug');
      await component.send();

      const failed = component
        .messages()
        .find((message) => message.role === 'assistant' && message.status === 'failed');
      expect(failed).toBeTruthy();
      expect(failed?.content).toBe('Run failed.');
      expect(failed?.streaming).toBe(false);
      expect(failed?.activity?.every((event) => event.done)).toBe(true);
      expect(failed?.activity?.at(-1)?.text).toBe('upstream failure');
      expect(component.sendError()).toBe('upstream failure');

      fixture.detectChanges();
      const text = fixture.nativeElement.textContent as string;
      expect(text).toContain('Run failed.');
      expect(text).toContain('failed');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('deletes a conversation only after confirmation', async () => {
    const deleted: string[] = [];
    const fixture = createPage({
      deleteConversation: async (id: string) => {
        deleted.push(id);
        return { deleted: true };
      },
    });
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const conversation = {
      id: 'conv-old',
      title: 'Old chat',
      model: 'brass',
      created_at: '2026-12-28T00:00:00Z',
      updated_at: '2026-12-28T00:00:00Z',
    };
    component.conversations.set([conversation]);
    component.activeConversationId.set('conv-old');
    component.messages.set([
      {
        id: 'msg-1',
        conversation_id: 'conv-old',
        role: 'user',
        content: 'old message',
        created_at: '2026-12-28T00:00:00Z',
      },
    ]);
    fixture.detectChanges();

    const deleteButton = fixture.nativeElement.querySelector(
      '.conversation-delete',
    ) as HTMLButtonElement;
    deleteButton.click();
    fixture.detectChanges();

    expect(component.deleteTarget()?.id).toBe('conv-old');
    expect(fixture.nativeElement.textContent).toContain('Delete conversation');
    expect(fixture.nativeElement.textContent).toContain('Old chat');
    expect(deleted).toEqual([]);

    await component.confirmDeleteConversation();
    fixture.detectChanges();

    expect(deleted).toEqual(['conv-old']);
    expect(component.deleteTarget()).toBeNull();
    expect(component.conversations()?.some((item) => item.id === 'conv-old')).toBe(false);
    expect(component.activeConversationId()).toBeNull();
    expect(component.messages()).toEqual([]);
  });

  it('keeps the active conversation when deletion fails', async () => {
    const fixture = createPage({
      deleteConversation: async () => {
        throw new Error('Delete failed');
      },
    });
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const conversation = {
      id: 'conv-active',
      title: 'Active chat',
      model: 'brass',
      created_at: '2026-12-28T00:00:00Z',
      updated_at: '2026-12-28T00:00:00Z',
    };
    component.conversations.set([conversation]);
    component.activeConversationId.set('conv-active');
    component.messages.set([
      {
        id: 'msg-1',
        conversation_id: 'conv-active',
        role: 'user',
        content: 'keep me',
        created_at: '2026-12-28T00:00:00Z',
      },
    ]);
    fixture.detectChanges();
    component.deleteTarget.set(conversation);
    fixture.detectChanges();

    await component.confirmDeleteConversation();
    fixture.detectChanges();

    expect(component.deleteTarget()).toBeNull();
    expect(component.conversationsError()).toBe('Delete failed');
    expect(component.activeConversationId()).toBe('conv-active');
    expect(component.messages()).toHaveLength(1);
    expect(component.conversations()?.map((item) => item.id)).toEqual(['conv-active']);
    expect(fixture.nativeElement.textContent).toContain('Delete failed');
  });

  it('deletes a non-active conversation without disturbing the open chat', async () => {
    const deleted: string[] = [];
    const active = {
      id: 'conv-active',
      title: 'Active chat',
      model: 'brass',
      created_at: '2026-12-28T00:00:00Z',
      updated_at: '2026-12-28T00:00:00Z',
    };
    const old = {
      id: 'conv-old',
      title: 'Old chat',
      model: 'brass',
      created_at: '2026-12-27T00:00:00Z',
      updated_at: '2026-12-27T00:00:00Z',
    };
    const fixture = createPage({
      deleteConversation: async (id: string) => {
        deleted.push(id);
        return { deleted: true };
      },
      listConversations: async () => ({ items: [active], total: 1 }),
    });
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.conversations.set([active, old]);
    component.activeConversationId.set('conv-active');
    component.messages.set([
      {
        id: 'msg-active',
        conversation_id: 'conv-active',
        role: 'user',
        content: 'still here',
        created_at: '2026-12-28T00:00:00Z',
      },
    ]);
    fixture.detectChanges();

    component.requestDeleteConversation(old, new MouseEvent('click'));
    fixture.detectChanges();
    expect(component.deleteTarget()?.id).toBe('conv-old');

    await component.confirmDeleteConversation();
    fixture.detectChanges();

    expect(deleted).toEqual(['conv-old']);
    expect(component.deleteTarget()).toBeNull();
    expect(component.activeConversationId()).toBe('conv-active');
    expect(component.messages()).toHaveLength(1);
    expect(component.conversations()?.map((item) => item.id)).toEqual(['conv-active']);
  });

  it('renders approval markers as inline cards with role-safe actions', async () => {
    const fixture = createPage();
    fixture.detectChanges();
    await fixture.whenStable();
    const approval = {
      id: 'apr_1',
      status: 'pending',
      server: 'sandbox',
      tool: 'exec',
      preview: { cmd: 'echo hi' },
      expires_at: '2099-01-01T00:00:00Z',
      fallback_url: 'http://localhost:8000/approvals/apr_1#token=x',
    };
    fixture.componentInstance.messages.set([
      {
        id: 'msg-1',
        conversation_id: 'conv-1',
        role: 'assistant',
        content: `Approval needed.\n\n<!-- brass:approval:${JSON.stringify(approval)} -->`,
        created_at: '2026-12-28T00:00:00Z',
        approval,
      },
    ]);
    fixture.detectChanges();
    const element = fixture.nativeElement as HTMLElement;
    const text = element.textContent ?? '';
    expect(text).toContain('Approval needed.');
    expect(text).toContain('sandbox:exec');
    expect(text).toContain('echo hi');
    expect(text).not.toContain('brass:approval');
    const buttons = [...element.querySelectorAll('button')].map((button) =>
      button.textContent?.trim(),
    );
    expect(buttons).toContain('Approve');
    expect(buttons).toContain('Deny');
  });
});
