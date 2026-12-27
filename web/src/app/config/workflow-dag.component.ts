import { Component, Input, computed, signal } from '@angular/core';

export interface DagNode {
  id: string;
  kind: string;
  detail: string;
  level: number;
  x: number;
  y: number;
  width: number;
  height: number;
  virtual?: boolean;
}

export interface DagEdge {
  from: string;
  to: string;
  when: string | null;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  path: string;
  labelX: number;
  labelY: number;
}

export interface DagLayout {
  nodes: DagNode[];
  edges: DagEdge[];
  width: number;
  height: number;
}

const NODE_WIDTH = 184;
const NODE_HEIGHT = 68;
const H_GAP = 76;
const V_GAP = 28;
const PAD = 28;
const END_WIDTH = 76;

export interface DagNodePosition {
  x: number;
  y: number;
  width: number;
  height: number;
  level: number;
}

/**
 * Layered left-to-right layout for a workflow payload. Unknown node kinds and
 * edge-case graphs (cycles, dangling refs) still render deterministically.
 */
export function layoutWorkflowGraph(payload: Record<string, unknown>): DagLayout {
  const rawNodes = Array.isArray(payload['nodes']) ? payload['nodes'] : [];
  const rawEdges = Array.isArray(payload['edges']) ? payload['edges'] : [];

  const parsedNodes = rawNodes
    .filter((entry): entry is Record<string, unknown> => !!entry && typeof entry === 'object')
    .map((entry, index) => {
      const id =
        typeof entry['id'] === 'string' && entry['id'].trim() ? entry['id'] : `node_${index + 1}`;
      const kind = typeof entry['kind'] === 'string' && entry['kind'] ? entry['kind'] : 'agent';
      const detail = describeNode(entry, kind);
      return { id, kind, detail };
    });

  const edges = rawEdges
    .filter((entry): entry is Record<string, unknown> => !!entry && typeof entry === 'object')
    .map((entry) => ({
      from: String(entry['from'] ?? entry['from_'] ?? '').trim(),
      to: String(entry['to'] ?? '').trim(),
      when: typeof entry['when'] === 'string' && entry['when'].trim() ? entry['when'].trim() : null,
    }))
    .filter((edge) => edge.from && edge.to);

  const endIds = new Set<string>();
  const declaredIds = new Set(parsedNodes.map((node) => node.id));
  for (const edge of edges) {
    if (!declaredIds.has(edge.from)) endIds.add(edge.from);
    if (!declaredIds.has(edge.to)) endIds.add(edge.to);
  }

  const allNodes: Array<{ id: string; kind: string; detail: string; virtual: boolean }> = [
    ...parsedNodes.map((node) => ({ ...node, virtual: false })),
    ...[...endIds].map((id) => ({
      id,
      kind: 'end',
      detail: 'terminal',
      virtual: true,
    })),
  ];

  const outgoing = new Map<string, string[]>();
  const indegree = new Map<string, number>();
  for (const node of allNodes) {
    outgoing.set(node.id, []);
    indegree.set(node.id, 0);
  }
  for (const edge of edges) {
    if (!outgoing.has(edge.from) || !outgoing.has(edge.to)) continue;
    outgoing.get(edge.from)!.push(edge.to);
    indegree.set(edge.to, (indegree.get(edge.to) ?? 0) + 1);
  }

  const levels = new Map<string, number>();
  const queue: string[] = [];
  for (const node of allNodes) {
    if ((indegree.get(node.id) ?? 0) === 0) {
      levels.set(node.id, 0);
      queue.push(node.id);
    }
  }
  for (let index = 0; index < queue.length; index += 1) {
    const current = queue[index];
    const nextLevel = (levels.get(current) ?? 0) + 1;
    for (const target of outgoing.get(current) ?? []) {
      if (!levels.has(target) || (levels.get(target) ?? 0) < nextLevel) {
        levels.set(target, nextLevel);
      }
      const remaining = (indegree.get(target) ?? 1) - 1;
      indegree.set(target, remaining);
      if (remaining === 0) {
        queue.push(target);
      }
    }
  }
  const processedMaxLevel = Math.max(0, ...levels.values());
  // Cyclic or unreachable nodes collapse into one trailing column so layout width stays bounded.
  for (const node of allNodes) {
    if (!levels.has(node.id)) {
      levels.set(node.id, processedMaxLevel + 1);
    }
  }

  const byLevel = new Map<number, typeof allNodes>();
  for (const node of allNodes) {
    const level = levels.get(node.id) ?? 0;
    const bucket = byLevel.get(level) ?? [];
    bucket.push(node);
    byLevel.set(level, bucket);
  }
  const sortedLevels = [...byLevel.keys()].sort((left, right) => left - right);
  const maxLevel = sortedLevels.length > 0 ? sortedLevels[sortedLevels.length - 1] : 0;

  const positions = new Map<string, DagNodePosition>();
  const nodes: DagNode[] = [];
  const maxRows = Math.max(1, ...sortedLevels.map((level) => byLevel.get(level)?.length ?? 1));
  const contentHeight = maxRows * NODE_HEIGHT + Math.max(0, maxRows - 1) * V_GAP;

  for (const level of sortedLevels) {
    const bucket = byLevel.get(level) ?? [];
    const levelWidth = bucket.some((node) => node.virtual)
      ? Math.max(NODE_WIDTH, END_WIDTH)
      : NODE_WIDTH;
    const x = PAD + level * (NODE_WIDTH + H_GAP);
    const bucketHeight = bucket.length * NODE_HEIGHT + Math.max(0, bucket.length - 1) * V_GAP;
    const startY = PAD + Math.max(0, (contentHeight - bucketHeight) / 2);
    bucket.forEach((node, index) => {
      const width = node.virtual ? END_WIDTH : levelWidth;
      const y = startY + index * (NODE_HEIGHT + V_GAP);
      const position = { x, y, width, height: NODE_HEIGHT, level };
      positions.set(node.id, position);
      nodes.push({
        id: node.id,
        kind: node.kind,
        detail: node.detail,
        x,
        y,
        width,
        height: NODE_HEIGHT,
        level,
        virtual: node.virtual,
      });
    });
  }

  const dagEdges: DagEdge[] = [];
  for (const edge of edges) {
    const from = positions.get(edge.from);
    const to = positions.get(edge.to);
    if (!from || !to) continue;
    const x1 = from.x + from.width;
    const y1 = from.y + from.height / 2;
    const x2 = to.x;
    const y2 = to.y + to.height / 2;
    const bend = Math.max(24, Math.abs(x2 - x1) * 0.45);
    const path = `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
    dagEdges.push({
      from: edge.from,
      to: edge.to,
      when: edge.when,
      x1,
      y1,
      x2,
      y2,
      path,
      labelX: (x1 + x2) / 2,
      labelY: (y1 + y2) / 2 - 7,
    });
  }

  const width = PAD * 2 + (maxLevel + 1) * NODE_WIDTH + maxLevel * H_GAP;
  const height = PAD * 2 + contentHeight;
  return { nodes, edges: dagEdges, width: Math.max(width, 360), height: Math.max(height, 160) };
}

function describeNode(entry: Record<string, unknown>, kind: string): string {
  if (kind === 'script' && typeof entry['ref'] === 'string') return entry['ref'];
  if (kind === 'parallel' && Array.isArray(entry['refs'])) {
    return (entry['refs'] as unknown[]).map(String).join(', ') || 'parallel group';
  }
  if (typeof entry['ref'] === 'string' && entry['ref'].trim()) return entry['ref'].trim();
  if (typeof entry['reason'] === 'string' && entry['reason'].trim()) return entry['reason'].trim();
  if (typeof entry['command'] === 'string' && entry['command'].trim())
    return entry['command'].trim();
  if (typeof entry['default'] === 'string' && entry['default'].trim()) {
    return `default: ${entry['default'].trim()}`;
  }
  return kind;
}

@Component({
  selector: 'app-workflow-dag',
  standalone: true,
  styles: [
    `
      :host {
        display: block;
      }

      .dag-panel {
        padding: 18px 20px 20px;
        border: 1px solid var(--line);
        border-radius: var(--radius-panel);
        background: var(--surface-1);
      }

      .dag-head {
        display: flex;
        flex-wrap: wrap;
        align-items: baseline;
        justify-content: space-between;
        gap: 10px;
        margin-bottom: 12px;
      }

      .dag-title {
        margin: 0;
        font-size: 14px;
        font-weight: 500;
      }

      .dag-meta {
        color: var(--text-muted);
        font-family: var(--font-mono);
        font-size: 11px;
      }

      .dag-scroll {
        overflow: auto;
        border: 1px solid var(--line);
        border-radius: var(--radius-card);
        background:
          radial-gradient(circle, rgba(238, 232, 216, 0.06) 1px, transparent 1px) 0 0 / 18px 18px,
          var(--surface-2);
      }

      svg {
        display: block;
      }

      .edge {
        fill: none;
        stroke: var(--line-strong);
        stroke-width: 1.5;
      }

      .edge-label {
        fill: var(--text-muted);
        font-family: var(--font-mono);
        font-size: 10px;
      }

      .node-box {
        fill: var(--surface-3);
        stroke: var(--line-strong);
        stroke-width: 1;
      }

      .node-box.kind-approval {
        stroke: rgba(215, 162, 75, 0.6);
      }

      .node-box.kind-branch {
        stroke: rgba(127, 168, 107, 0.55);
      }

      .node-box.kind-parallel {
        stroke: rgba(140, 170, 210, 0.55);
      }

      .node-box.kind-end {
        fill: transparent;
        stroke-dasharray: 4 3;
      }

      .node-id {
        fill: var(--text-primary);
        font-family: var(--font-mono);
        font-size: 11.5px;
        font-weight: 500;
      }

      .node-detail {
        fill: var(--text-muted);
        font-family: var(--font-mono);
        font-size: 10px;
      }

      .node-kind {
        fill: var(--text-secondary);
        font-family: var(--font-mono);
        font-size: 9px;
        letter-spacing: 0.04em;
        text-transform: uppercase;
      }

      .empty {
        padding: 20px;
        color: var(--text-muted);
        font-size: 12.5px;
      }
    `,
  ],
  template: `
    <section class="dag-panel">
      <header class="dag-head">
        <h2 class="dag-title">Workflow graph</h2>
        <span class="dag-meta"
          >{{ layout().nodes.length }} node(s) · {{ layout().edges.length }} edge(s)</span
        >
      </header>
      @if (layout().nodes.length === 0) {
        <p class="empty">Add nodes and edges to preview the workflow graph.</p>
      } @else {
        <div class="dag-scroll">
          <svg
            [attr.width]="layout().width"
            [attr.height]="layout().height"
            [attr.viewBox]="'0 0 ' + layout().width + ' ' + layout().height"
            role="img"
            aria-label="Workflow graph"
          >
            <defs>
              <marker
                id="workflow-dag-arrow"
                viewBox="0 0 10 10"
                refX="8"
                refY="5"
                markerWidth="6"
                markerHeight="6"
                orient="auto-start-reverse"
              >
                <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--line-strong)"></path>
              </marker>
            </defs>

            @for (edge of layout().edges; track $index) {
              <path class="edge" [attr.d]="edge.path" marker-end="url(#workflow-dag-arrow)"></path>
              @if (edge.when) {
                <text
                  class="edge-label"
                  [attr.x]="edge.labelX"
                  [attr.y]="edge.labelY"
                  text-anchor="middle"
                >
                  {{ truncate(edge.when, 28) }}
                </text>
              }
            }

            @for (node of layout().nodes; track node.id) {
              <g>
                <rect
                  class="node-box"
                  [class.kind-approval]="node.kind === 'approval'"
                  [class.kind-branch]="node.kind === 'branch'"
                  [class.kind-parallel]="node.kind === 'parallel'"
                  [class.kind-end]="node.virtual"
                  [attr.x]="node.x"
                  [attr.y]="node.y"
                  [attr.width]="node.width"
                  [attr.height]="node.height"
                  rx="9"
                ></rect>
                <text class="node-kind" [attr.x]="node.x + 12" [attr.y]="node.y + 19">
                  {{ node.kind }}
                </text>
                <text class="node-id" [attr.x]="node.x + 12" [attr.y]="node.y + 39">
                  {{ truncate(node.id, 20) }}
                </text>
                <text class="node-detail" [attr.x]="node.x + 12" [attr.y]="node.y + 56">
                  {{ truncate(node.detail, 24) }}
                </text>
              </g>
            }
          </svg>
        </div>
      }
    </section>
  `,
})
export class WorkflowDagComponent {
  private readonly payloadState = signal<Record<string, unknown>>({});

  @Input()
  set payload(value: Record<string, unknown>) {
    this.payloadState.set(value ?? {});
  }

  readonly layout = computed<DagLayout>(() => layoutWorkflowGraph(this.payloadState()));

  truncate(value: string, limit: number): string {
    return value.length > limit ? `${value.slice(0, limit - 1)}…` : value;
  }
}
