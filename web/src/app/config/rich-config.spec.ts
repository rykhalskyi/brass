import { buildAgentOverview } from './agent-overview.component';
import { renderMarkdown } from './markdown';
import { layoutWorkflowGraph } from './workflow-dag.component';
import type { RegistryKind, RegistryRecord } from '../api/api-client';

function record(
  kind: RegistryKind,
  id: string,
  spec: Record<string, unknown>,
  enabled = true,
): RegistryRecord {
  return {
    kind,
    id,
    spec,
    enabled,
    labels: {},
    version: 1,
    source: 'api',
    updated_by: 'admin:admin',
    created_at: '2026-12-27T00:00:00Z',
    updated_at: '2026-12-27T00:00:00Z',
  };
}

describe('Markdown preview', () => {
  it('renders headings, lists, inline styles and fenced code', () => {
    const html = renderMarkdown(
      '# Title\n\nSome **bold** and `code`.\n\n- one\n- two\n\n> note\n\n```ts\nconst x = 1;\n```',
    );
    expect(html).toContain('<h1>Title</h1>');
    expect(html).toContain('<strong>bold</strong>');
    expect(html).toContain('<code>code</code>');
    expect(html).toContain('<ul><li>one</li><li>two</li></ul>');
    expect(html).toContain('<blockquote>note</blockquote>');
    expect(html).toContain('<pre><code class="language-ts">const x = 1;</code></pre>');
  });

  it('escapes raw HTML', () => {
    const html = renderMarkdown('<script>alert(1)</script>');
    expect(html).not.toContain('<script>');
    expect(html).toContain('&lt;script&gt;');
  });

  it('flushes list items when switching between unordered and ordered lists', () => {
    expect(renderMarkdown('- one\n1. two')).toBe('<ul><li>one</li></ul>\n<ol><li>two</li></ol>');
    expect(renderMarkdown('1. one\n- two')).toBe('<ol><li>one</li></ol>\n<ul><li>two</li></ul>');
  });

  it('does not apply emphasis inside code spans or link URLs', () => {
    expect(renderMarkdown('`a_b_c`')).toBe('<p><code>a_b_c</code></p>');
    const html = renderMarkdown('[docs](https://example.com/a_b_c?x=1)');
    expect(html).toContain('href="https://example.com/a_b_c?x=1"');
    expect(html).not.toContain('<em>');
  });
});

describe('Workflow DAG layout', () => {
  it('lays out nodes into levels and keeps edge conditions', () => {
    const layout = layoutWorkflowGraph({
      nodes: [
        { id: 'analyze', kind: 'agent', ref: 'infrastructure_expert' },
        { id: 'approve', kind: 'approval', reason: 'confirm publish' },
        { id: 'summarize', kind: 'agent', ref: 'general_assistant' },
      ],
      edges: [
        { from: 'analyze', to: 'approve', when: '$state.needs_review' },
        { from: 'approve', to: 'summarize' },
        { from: 'summarize', to: 'END' },
      ],
    });
    expect(layout.nodes.map((node) => node.id)).toEqual(['analyze', 'approve', 'summarize', 'END']);
    expect(layout.nodes.find((node) => node.id === 'analyze')?.level).toBe(0);
    expect(layout.nodes.find((node) => node.id === 'approve')?.level).toBe(1);
    expect(layout.nodes.find((node) => node.id === 'summarize')?.level).toBe(2);
    expect(layout.nodes.find((node) => node.id === 'END')?.virtual).toBe(true);
    expect(layout.edges).toHaveLength(3);
    expect(layout.edges[0].when).toBe('$state.needs_review');
  });

  it('renders a graph for default new-workflow payload', () => {
    const layout = layoutWorkflowGraph({
      nodes: [{ id: 'step', kind: 'agent', ref: '' }],
      edges: [{ from: 'step', to: 'END' }],
    });
    expect(layout.nodes).toHaveLength(2);
    expect(layout.edges).toHaveLength(1);
  });

  it('keeps cyclic workflows within a bounded layout', () => {
    const layout = layoutWorkflowGraph({
      nodes: [
        { id: 'a', kind: 'agent', ref: 'a' },
        { id: 'b', kind: 'agent', ref: 'b' },
        { id: 'c', kind: 'agent', ref: 'c' },
      ],
      edges: [
        { from: 'a', to: 'b' },
        { from: 'b', to: 'a' },
        { from: 'c', to: 'a' },
      ],
    });
    const maxLevel = Math.max(...layout.nodes.map((node) => node.level));
    expect(maxLevel).toBeLessThanOrEqual(2);
    expect(layout.width).toBeLessThan(900);
  });
});

describe('Agent overview', () => {
  it('resolves referenced resources into linked status chips', () => {
    const records = new Map<RegistryKind, RegistryRecord[]>([
      ['prompt', [record('prompt', 'infra', { id: 'infra', name: 'infra-prompt', body: 'x' })]],
      ['model_alias', [record('model_alias', 'local-model', { id: 'local-model' }, false)]],
      ['mcp', [record('mcp', 'ragatool', { id: 'ragatool', name: 'RAG' })]],
      ['skill', [record('skill', 'k8s-triage', { id: 'k8s-triage', name: 'K8s', body: 'x' })]],
      [
        'sandbox_profile',
        [record('sandbox_profile', 'default', { id: 'default', image: 'alpine' })],
      ],
    ]);
    const view = buildAgentOverview(
      {
        id: 'infra_agent',
        enabled: true,
        routable: true,
        activation: {
          description: 'Infra questions',
          keywords: ['kubernetes', 'talos'],
          intent_categories: ['infrastructure'],
          priority: 5,
        },
        prompt: { provider: 'langfuse', name: 'infra-prompt' },
        model: { provider: 'litellm', name: 'local-model' },
        resources: {
          mcp: ['ragatool', 'missing-mcp'],
          skills: ['k8s-triage'],
          sandbox: 'default',
          tools: ['sandbox:run'],
        },
      },
      records,
    );
    expect(view.routable).toBe(true);
    expect(view.priority).toBe(5);
    expect(view.keywords).toEqual(['kubernetes', 'talos']);
    expect(view.chips.map((chip) => chip.state)).toEqual(['ok', 'ok', 'missing', 'ok', 'ok']);
    expect(view.chips.find((chip) => chip.state === 'missing')?.link).toEqual(['/config', 'mcp']);
    expect(view.modelChips[0].state).toBe('disabled');
    expect(view.toolPatterns).toEqual(['sandbox:run']);
  });

  it('keeps resource chips unknown until the registry snapshot is loaded', () => {
    const view = buildAgentOverview(
      {
        id: 'infra_agent',
        prompt: { provider: 'local', name: 'infra-prompt' },
        resources: {
          mcp: ['ragatool'],
          skills: ['k8s-triage'],
          sandbox: 'default',
        },
      },
      null,
    );
    expect(view.chips.map((chip) => chip.state)).toEqual([
      'unknown',
      'unknown',
      'unknown',
      'unknown',
    ]);
    expect(view.modelChips[0].state).toBe('plain');
  });
});
