export interface ChatApprovalPayload {
  id: string;
  status: string;
  server?: string;
  tool?: string;
  preview?: unknown;
  expires_at?: string;
  conversation_id?: string | null;
  workflow_id?: string | null;
  node_id?: string | null;
  fallback_url?: string | null;
  inline?: boolean;
  form_action?: string;
  token?: string;
  csrf?: string;
  decided_by?: string | null;
  reason?: string | null;
}

export interface ChatRouteMetadata {
  agent_id?: string | null;
  workflow_id?: string | null;
  reason?: string | null;
  confidence?: number | null;
  tier?: number | null;
  switched?: boolean | null;
}

export interface ChatActivityEvent {
  kind?: string;
  text: string;
  done?: boolean;
  created_at?: string | null;
}

export interface ChatBrassMetadata {
  conversation_id?: string;
  workflow_id?: string | null;
  agent_id?: string | null;
  route?: ChatRouteMetadata | null;
  citations?: unknown[];
  status?: string | null;
  approval?: ChatApprovalPayload | null;
  activity?: ChatActivityEvent[];
  trace_id?: string | null;
  trace_url?: string | null;
}

export interface ChatStreamFrame {
  id?: string;
  object?: string;
  choices?: Array<{
    index?: number;
    delta?: { content?: string | null; role?: string };
    finish_reason?: string | null;
  }>;
  usage?: Record<string, number>;
  brass_status?: {
    action?: string;
    description?: string;
    done?: boolean;
  };
  brass?: ChatBrassMetadata;
}

export interface SseEvent {
  data: string | null;
  comment: string | null;
}

const APPROVAL_MARKER_RE = /<!--\s*brass:approval:([\s\S]*?)\s*-->/g;
const APPROVAL_PARTIAL_RE = /<!--\s*brass:approval:/;

export function extractApprovalMarkers(content: string): {
  text: string;
  approvals: ChatApprovalPayload[];
} {
  const approvals: ChatApprovalPayload[] = [];
  let text = content.replace(APPROVAL_MARKER_RE, (_match, raw: string) => {
    try {
      const parsed = JSON.parse(raw) as unknown;
      if (
        parsed &&
        typeof parsed === 'object' &&
        typeof (parsed as { id?: unknown }).id === 'string'
      ) {
        approvals.push(parsed as ChatApprovalPayload);
      }
    } catch {
      // Ignore malformed markers; never leak raw protocol comments into the chat.
    }
    return '';
  });
  const partial = text.search(APPROVAL_PARTIAL_RE);
  if (partial >= 0) {
    text = text.slice(0, partial);
  }
  return { text: text.replace(/\n{3,}/g, '\n\n').trim(), approvals };
}

function stripApprovalCapabilities(approval: ChatApprovalPayload): ChatApprovalPayload {
  const {
    token: _token,
    csrf: _csrf,
    fallback_url: _fallback,
    form_action: _formAction,
    inline: _inline,
    ...display
  } = approval;
  return display;
}

export function mergeApprovals(
  field: ChatApprovalPayload | null | undefined,
  markers: ChatApprovalPayload[],
): ChatApprovalPayload[] {
  const byId = new Map<string, ChatApprovalPayload>();
  for (const marker of markers) {
    byId.set(marker.id, stripApprovalCapabilities(marker));
  }
  if (field && typeof field.id === 'string') {
    byId.set(field.id, {
      ...(byId.get(field.id) ?? {}),
      ...stripApprovalCapabilities(field),
    });
  }
  return [...byId.values()];
}

export function formatChatPreview(preview: unknown): string {
  if (preview === null || preview === undefined) return '';
  if (typeof preview === 'string') return preview;
  try {
    return JSON.stringify(preview, null, 2);
  } catch {
    return String(preview);
  }
}

export function isApprovalExpired(
  approval: ChatApprovalPayload,
  now: number = Date.now(),
): boolean {
  if (approval.status !== 'pending') return false;
  if (!approval.expires_at) return false;
  const expiry = Date.parse(approval.expires_at);
  return Number.isFinite(expiry) && expiry <= now;
}

export function approvalTone(
  approval: ChatApprovalPayload,
): 'ok' | 'warn' | 'bad' | 'neutral' {
  if (approval.status === 'approved') return 'ok';
  if (approval.status === 'pending') return 'warn';
  if (approval.status === 'denied' || approval.status === 'cancelled') {
    return 'bad';
  }
  return 'neutral';
}

export function parseSseBlock(block: string): SseEvent | null {
  if (!block.trim()) return null;
  const dataLines: string[] = [];
  const commentLines: string[] = [];
  for (const rawLine of block.split(/\r?\n/)) {
    if (rawLine.startsWith('data:')) {
      dataLines.push(rawLine.slice(5).replace(/^ /, ''));
    } else if (rawLine.startsWith(':')) {
      commentLines.push(rawLine.slice(1).trim());
    }
  }
  if (dataLines.length > 0) {
    return { data: dataLines.join('\n'), comment: null };
  }
  if (commentLines.length > 0) {
    return { data: null, comment: commentLines.join(' ') };
  }
  return null;
}

export function parseSseBuffer(buffer: string): { events: SseEvent[]; rest: string } {
  const separator = /\r?\n\r?\n/g;
  const events: SseEvent[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = separator.exec(buffer)) !== null) {
    const block = buffer.slice(lastIndex, match.index);
    lastIndex = separator.lastIndex;
    const event = parseSseBlock(block);
    if (event) events.push(event);
  }
  return { events, rest: buffer.slice(lastIndex) };
}

export function newConversationId(): string {
  const cryptoApi = globalThis.crypto as Crypto | undefined;
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') {
    return `conv-${cryptoApi.randomUUID()}`;
  }
  const random = Math.random().toString(16).slice(2) + Date.now().toString(16);
  return `conv-${random}`;
}

export function newLocalMessageId(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`;
}
