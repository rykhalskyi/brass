import type { RegistryKind } from '../api/api-client';

export interface RegistryCatalogueItem {
  key: string;
  label: string;
  singular: string;
  kind: RegistryKind;
  path: string;
  writePath: string;
  group: 'core' | 'settings';
  description: string;
  fixed: boolean;
  creatable: boolean;
  toggleable: boolean;
  redactedEnv: boolean;
}

export const REGISTRY_CATALOGUE: readonly RegistryCatalogueItem[] = [
  {
    key: 'workflows',
    label: 'Workflows',
    singular: 'workflow',
    kind: 'workflow',
    path: '/api/workflows',
    writePath: '/api/workflows',
    group: 'core',
    description: 'Multi-step orchestration graphs, branch rules and approval nodes.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: false,
  },
  {
    key: 'agents',
    label: 'Agents',
    singular: 'agent',
    kind: 'agent',
    path: '/api/agents',
    writePath: '/api/agents',
    group: 'core',
    description: 'Agent cards, model routing, tools, skills and sandbox bindings.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: false,
  },
  {
    key: 'scripts',
    label: 'Scripts',
    singular: 'script',
    kind: 'script',
    path: '/api/scripts',
    writePath: '/api/scripts',
    group: 'core',
    description: 'Versioned script definitions available to workflow nodes.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: false,
  },
  {
    key: 'skills',
    label: 'Skills',
    singular: 'skill',
    kind: 'skill',
    path: '/api/skills',
    writePath: '/api/skills',
    group: 'core',
    description: 'Reusable instruction bodies attached to agents.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: false,
  },
  {
    key: 'mcp',
    label: 'MCP servers',
    singular: 'MCP server',
    kind: 'mcp',
    path: '/api/mcp',
    writePath: '/api/mcp',
    group: 'core',
    description: 'Tool connectors declared for agents and workflows.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: true,
  },
  {
    key: 'sandbox-profiles',
    label: 'Sandbox profiles',
    singular: 'sandbox profile',
    kind: 'sandbox_profile',
    path: '/api/sandbox-profiles',
    writePath: '/api/sandbox-profiles',
    group: 'core',
    description: 'Execution environments for code tools and workflows.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: true,
  },
  {
    key: 'prompts',
    label: 'Prompts',
    singular: 'prompt',
    kind: 'prompt',
    path: '/api/prompts',
    writePath: '/api/prompts',
    group: 'settings',
    description: 'Local prompt definitions resolved for agents and workflows.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: false,
  },
  {
    key: 'model-aliases',
    label: 'Model aliases',
    singular: 'model alias',
    kind: 'model_alias',
    path: '/api/model-aliases',
    writePath: '/api/model-aliases',
    group: 'settings',
    description: 'Named models exposed through the LiteLLM gateway.',
    fixed: false,
    creatable: true,
    toggleable: true,
    redactedEnv: false,
  },
  {
    key: 'routing-settings',
    label: 'Routing settings',
    singular: 'routing settings',
    kind: 'routing_settings',
    path: '/api/registries/routing_settings',
    writePath: '/api/config/routing-settings',
    group: 'settings',
    description: 'Gateway routing thresholds and embedding configuration.',
    fixed: true,
    creatable: false,
    toggleable: false,
    redactedEnv: false,
  },
  {
    key: 'sandbox-settings',
    label: 'Sandbox settings',
    singular: 'sandbox settings',
    kind: 'sandbox_settings',
    path: '/api/registries/sandbox_settings',
    writePath: '/api/config/sandbox-settings',
    group: 'settings',
    description: 'Global sandbox backend, namespace and secret allowlist.',
    fixed: true,
    creatable: false,
    toggleable: false,
    redactedEnv: false,
  },
  {
    key: 'security-policy',
    label: 'Security policy',
    singular: 'security policy',
    kind: 'security_policy',
    path: '/api/registries/security_policy',
    writePath: '/api/config/security-policy',
    group: 'settings',
    description: 'Request authorization rules and approval-required tools.',
    fixed: true,
    creatable: false,
    toggleable: false,
    redactedEnv: false,
  },
];

export const KIND_LABELS: Record<RegistryKind, string> = {
  workflow: 'Workflows',
  agent: 'Agents',
  script: 'Scripts',
  skill: 'Skills',
  mcp: 'MCP servers',
  sandbox_profile: 'Sandbox profiles',
  prompt: 'Prompts',
  model_alias: 'Model aliases',
  routing_settings: 'Routing settings',
  sandbox_settings: 'Sandbox settings',
  security_policy: 'Security policy',
};

export function findCatalogueItem(key: string): RegistryCatalogueItem | undefined {
  return REGISTRY_CATALOGUE.find((item) => item.key === key);
}

export function findCatalogueItemByKind(kind: RegistryKind): RegistryCatalogueItem | undefined {
  return REGISTRY_CATALOGUE.find((item) => item.kind === kind);
}
