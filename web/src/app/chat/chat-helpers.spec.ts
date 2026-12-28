import {
  approvalTone,
  extractApprovalMarkers,
  formatChatPreview,
  isApprovalExpired,
  mergeApprovals,
  newConversationId,
  parseSseBuffer,
} from './chat-helpers';

describe('Chat helpers', () => {
  const pendingPayload = {
    id: 'apr_1',
    status: 'pending',
    server: 'sandbox',
    tool: 'exec',
    preview: { cmd: 'echo hi' },
    expires_at: '2026-12-28T10:00:00Z',
  };

  it('extracts and strips approval markers from assistant content', () => {
    const content = `**Approval required:** sandbox:exec\n\n<!-- brass:approval:${JSON.stringify(pendingPayload)} -->`;
    const result = extractApprovalMarkers(content);
    expect(result.text).toBe('**Approval required:** sandbox:exec');
    expect(result.approvals).toEqual([pendingPayload]);
  });

  it('hides incomplete markers while streaming and ignores malformed JSON', () => {
    expect(extractApprovalMarkers('partial answer <!-- brass:approval:{"id":').text).toBe(
      'partial answer',
    );
    expect(extractApprovalMarkers('text <!-- brass:approval:{bad json} -->').approvals).toEqual([]);
  });

  it('prefers the stored approval field over stale marker status', () => {
    const markers = [{ ...pendingPayload, status: 'pending' }];
    const merged = mergeApprovals({ ...pendingPayload, status: 'approved', decided_by: 'user:alice' }, markers);
    expect(merged).toHaveLength(1);
    expect(merged[0].status).toBe('approved');
    expect(merged[0].decided_by).toBe('user:alice');
  });

  it('drops approval capability fields before rendering or polling', () => {
    const marker = {
      ...pendingPayload,
      token: 'capability-token',
      csrf: 'csrf-token',
      fallback_url: 'https://brass.test/approvals/apr_1#token=capability-token',
      form_action: 'https://brass.test/approvals/apr_1/decision',
      inline: true,
    };
    const merged = mergeApprovals(null, [marker]);
    expect(merged).toHaveLength(1);
    expect(merged[0].id).toBe('apr_1');
    expect(merged[0].preview).toEqual({ cmd: 'echo hi' });
    expect('token' in merged[0]).toBe(false);
    expect('csrf' in merged[0]).toBe(false);
    expect('fallback_url' in merged[0]).toBe(false);
    expect('form_action' in merged[0]).toBe(false);
  });

  it('parses SSE buffers across arbitrary chunk boundaries', () => {
    const first = parseSseBuffer('data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DO');
    expect(first.events).toHaveLength(1);
    expect(first.events[0].data).toContain('"content":"hi"');
    expect(first.rest).toBe('data: [DO');

    const second = parseSseBuffer(`${first.rest}NE]\n\n: error\n\n`);
    expect(second.events).toEqual([
      { data: '[DONE]', comment: null },
      { data: null, comment: 'error' },
    ]);
    expect(second.rest).toBe('');
  });

  it('detects expired pending approvals and tones statuses', () => {
    const approval = { ...pendingPayload, expires_at: '2026-12-27T10:00:00Z' };
    expect(isApprovalExpired(approval, Date.parse('2026-12-27T09:00:00Z'))).toBe(false);
    expect(isApprovalExpired(approval, Date.parse('2026-12-27T11:00:00Z'))).toBe(true);
    expect(isApprovalExpired({ ...approval, status: 'approved' }, Date.parse('2026-12-27T11:00:00Z'))).toBe(false);
    expect(approvalTone({ ...approval, status: 'approved' })).toBe('ok');
    expect(approvalTone({ ...approval, status: 'pending' })).toBe('warn');
    expect(approvalTone({ ...approval, status: 'denied' })).toBe('bad');
    expect(formatChatPreview({ a: 1 })).toBe('{\n  "a": 1\n}');
    expect(formatChatPreview(null)).toBe('');
    expect(newConversationId()).toMatch(/^conv-/);
  });
});
