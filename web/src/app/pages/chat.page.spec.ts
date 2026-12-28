import { TestBed } from '@angular/core/testing';

import { ApiClient } from '../api/api-client';
import { ChatPage } from './chat.page';

describe('ChatPage', () => {
  function createPage() {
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
    };
    TestBed.configureTestingModule({
      imports: [ChatPage],
      providers: [{ provide: ApiClient, useValue: apiStub }],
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
