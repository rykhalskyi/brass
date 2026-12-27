import type { RegistryKind } from '../api/api-client';

export type FieldType =
  | 'text'
  | 'textarea'
  | 'markdown'
  | 'number'
  | 'boolean'
  | 'select'
  | 'list'
  | 'kv'
  | 'json'
  | 'object-list';

export interface SelectOption {
  value: string;
  label: string;
}

export interface FieldDef {
  key: string;
  label: string;
  type: FieldType;
  help?: string;
  placeholder?: string;
  options?: SelectOption[];
  rows?: number;
  wide?: boolean;
  monospace?: boolean;
  emptyAsNull?: boolean;
  defaultValue?: unknown;
  fields?: FieldDef[];
  addLabel?: string;
  itemTitleKey?: string;
  required?: boolean;
  maxChars?: number;
  preview?: 'markdown' | 'code';
}

export interface FormSection {
  title: string;
  description?: string;
  fields: FieldDef[];
}

export interface KindFormSchema {
  sections: FormSection[];
  defaults: Record<string, unknown>;
}

const OPTIONAL_TEXT_HELP = 'Leave empty to omit';

function text(
  key: string,
  label: string,
  options: Partial<FieldDef> = {},
): FieldDef {
  return { key, label, type: 'text', ...options };
}

function textarea(
  key: string,
  label: string,
  options: Partial<FieldDef> = {},
): FieldDef {
  return { key, label, type: 'textarea', rows: 4, wide: true, ...options };
}

function markdown(
  key: string,
  label: string,
  options: Partial<FieldDef> = {},
): FieldDef {
  return {
    key,
    label,
    type: 'markdown',
    rows: 14,
    wide: true,
    monospace: true,
    preview: 'markdown',
    ...options,
  };
}

const SKILL_BODY_MAX_CHARS = 4000;

function numberField(
  key: string,
  label: string,
  options: Partial<FieldDef> = {},
): FieldDef {
  return { key, label, type: 'number', ...options };
}

function booleanField(
  key: string,
  label: string,
  options: Partial<FieldDef> = {},
): FieldDef {
  return { key, label, type: 'boolean', ...options };
}

function selectField(
  key: string,
  label: string,
  options: SelectOption[],
  extra: Partial<FieldDef> = {},
): FieldDef {
  return { key, label, type: 'select', options, ...extra };
}

function listField(key: string, label: string, options: Partial<FieldDef> = {}): FieldDef {
  return {
    key,
    label,
    type: 'list',
    help: 'Separate values with commas or new lines',
    ...options,
  };
}

function jsonField(key: string, label: string, options: Partial<FieldDef> = {}): FieldDef {
  return {
    key,
    label,
    type: 'json',
    rows: 6,
    wide: true,
    monospace: true,
    ...options,
  };
}

function kvField(key: string, label: string, options: Partial<FieldDef> = {}): FieldDef {
  return {
    key,
    label,
    type: 'kv',
    rows: 4,
    wide: true,
    monospace: true,
    help: 'One KEY=value entry per line',
    ...options,
  };
}

function identityFields(): FieldDef[] {
  return [
    text('id', 'ID', {
      required: true,
      help: 'Lowercase slug; immutable after creation',
    }),
    text('name', 'Name', { required: true }),
    textarea('description', 'Description', { rows: 2 }),
  ];
}

const AGENT_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    kind: 'generic',
    name: '',
    description: '',
    enabled: true,
    routable: false,
    activation: { description: '', keywords: [], intent_categories: [], priority: 0 },
    prompt: { provider: 'local', name: null, label: 'production' },
    model: { provider: 'litellm', name: null, context_tokens: null, max_output_tokens: null },
    resources: { mcp: [], skills: [], sandbox: null, tools: null },
    execution: {
      max_iterations: 5,
      timeout_seconds: 120,
      allow_delegation: false,
      citations: 'inline',
      tool_protocol: 'native',
    },
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        ...identityFields(),
        booleanField('enabled', 'Enabled'),
        booleanField('routable', 'Routable', { help: 'Allow direct routing to this agent' }),
      ],
    },
    {
      title: 'Activation',
      fields: [
        textarea('activation.description', 'Description', { rows: 2 }),
        listField('activation.keywords', 'Keywords'),
        listField('activation.intent_categories', 'Intent categories'),
        numberField('activation.priority', 'Priority'),
      ],
    },
    {
      title: 'Prompt and model',
      fields: [
        selectField('prompt.provider', 'Prompt provider', [
          { value: 'local', label: 'Local' },
          { value: 'langfuse', label: 'Langfuse' },
        ]),
        text('prompt.name', 'Prompt name', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        text('prompt.label', 'Prompt label'),
        text('model.provider', 'Model provider'),
        text('model.name', 'Model name', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        numberField('model.context_tokens', 'Context tokens', { emptyAsNull: true }),
        numberField('model.max_output_tokens', 'Max output tokens', { emptyAsNull: true }),
      ],
    },
    {
      title: 'Resources',
      fields: [
        listField('resources.mcp', 'MCP servers'),
        listField('resources.skills', 'Skills'),
        text('resources.sandbox', 'Sandbox profile', {
          emptyAsNull: true,
          help: OPTIONAL_TEXT_HELP,
        }),
        listField('resources.tools', 'Tool allowlist', {
          emptyAsNull: true,
          help: 'Patterns such as server:tool; leave empty to inherit policy',
        }),
      ],
    },
    {
      title: 'Execution',
      fields: [
        numberField('execution.max_iterations', 'Max iterations'),
        numberField('execution.timeout_seconds', 'Timeout seconds'),
        booleanField('execution.allow_delegation', 'Allow delegation'),
        selectField('execution.citations', 'Citations', [
          { value: 'inline', label: 'Inline' },
          { value: 'footer', label: 'Footer' },
          { value: 'off', label: 'Off' },
        ]),
        selectField('execution.tool_protocol', 'Tool protocol', [
          { value: 'native', label: 'Native' },
          { value: 'text_json', label: 'Text JSON' },
        ]),
      ],
    },
  ],
};

const WORKFLOW_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    kind: 'workflow',
    name: '',
    description: '',
    enabled: true,
    activation: { description: '', keywords: [], intent_categories: [], priority: 0 },
    model: { provider: 'litellm', name: null, context_tokens: null, max_output_tokens: null },
    sandbox: null,
    nodes: [{ id: 'step', kind: 'agent', ref: '' }],
    edges: [{ from: 'step', to: 'END' }],
    execution: { max_steps: 8, timeout_seconds: 300 },
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        ...identityFields(),
        booleanField('enabled', 'Enabled'),
      ],
    },
    {
      title: 'Activation and model',
      fields: [
        textarea('activation.description', 'Activation description', { rows: 2 }),
        listField('activation.keywords', 'Keywords'),
        listField('activation.intent_categories', 'Intent categories'),
        numberField('activation.priority', 'Priority'),
        text('model.provider', 'Model provider'),
        text('model.name', 'Model name', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        numberField('model.context_tokens', 'Context tokens', { emptyAsNull: true }),
        numberField('model.max_output_tokens', 'Max output tokens', { emptyAsNull: true }),
        text('sandbox', 'Sandbox profile', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        numberField('execution.max_steps', 'Max steps'),
        numberField('execution.timeout_seconds', 'Timeout seconds'),
      ],
    },
    {
      title: 'Nodes',
      description: 'Each node is one step in the workflow graph.',
      fields: [
        {
          key: 'nodes',
          label: 'Nodes',
          type: 'object-list',
          addLabel: 'Add node',
          itemTitleKey: 'id',
          fields: [
            text('id', 'ID'),
            selectField('kind', 'Kind', [
              { value: 'agent', label: 'Agent' },
              { value: 'branch', label: 'Branch' },
              { value: 'parallel', label: 'Parallel' },
              { value: 'approval', label: 'Approval' },
              { value: 'transform', label: 'Transform' },
              { value: 'script', label: 'Script' },
            ]),
            text('ref', 'Reference', { emptyAsNull: true }),
            listField('refs', 'Parallel references'),
            text('when', 'Condition', { emptyAsNull: true }),
            text('script', 'Script', { emptyAsNull: true }),
            text('command', 'Command', { emptyAsNull: true }),
            listField('args', 'Arguments'),
            text('cwd', 'Working directory', { emptyAsNull: true }),
            numberField('timeout_seconds', 'Timeout seconds', { emptyAsNull: true }),
            text('default', 'Default target', { emptyAsNull: true }),
            booleanField('read_only', 'Read only'),
            text('reason', 'Reason', { emptyAsNull: true }),
            textarea('template', 'Template', { rows: 2 }),
            jsonField('cases', 'Cases', { defaultValue: [] }),
            jsonField('set', 'State updates', { defaultValue: {} }),
            jsonField('context', 'Capsule context', { defaultValue: null }),
          ],
        },
      ],
    },
    {
      title: 'Edges',
      fields: [
        {
          key: 'edges',
          label: 'Edges',
          type: 'object-list',
          addLabel: 'Add edge',
          itemTitleKey: 'from',
          fields: [
            text('from', 'From'),
            text('to', 'To'),
            text('when', 'Condition', { emptyAsNull: true }),
          ],
        },
      ],
    },
  ],
};

const MCP_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    name: '',
    description: '',
    transport: 'streamable-http',
    endpoint: null,
    command: null,
    args: [],
    env: {},
    enabled: true,
    auth: { secret_ref: null, token_env: null, env_name: null },
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        ...identityFields(),
        booleanField('enabled', 'Enabled'),
        selectField('transport', 'Transport', [
          { value: 'streamable-http', label: 'Streamable HTTP' },
          { value: 'sse', label: 'SSE' },
          { value: 'stdio', label: 'Stdio' },
        ]),
        text('endpoint', 'Endpoint', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        text('command', 'Command', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        listField('args', 'Arguments'),
      ],
    },
    {
      title: 'Environment and auth',
      fields: [
        kvField('env', 'Environment', {
          help: 'One KEY=value per line; prefer auth secret references for credentials',
        }),
        text('auth.secret_ref', 'Auth secret reference', {
          emptyAsNull: true,
          help: OPTIONAL_TEXT_HELP,
        }),
        text('auth.token_env', 'Token env var', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
        text('auth.env_name', 'Child env name', { emptyAsNull: true, help: OPTIONAL_TEXT_HELP }),
      ],
    },
  ],
};

const SKILL_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    name: '',
    description: '',
    enabled: true,
    version: 1,
    file: '',
    body: '',
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        ...identityFields(),
        booleanField('enabled', 'Enabled'),
        numberField('version', 'Version'),
        text('file', 'Source file', { help: 'Optional metadata path' }),
      ],
    },
    {
      title: 'Instructions',
      description: `Markdown instructions injected into the agent prompt; runtime truncates bodies over ${SKILL_BODY_MAX_CHARS} characters.`,
      fields: [
        markdown('body', 'Body', {
          maxChars: SKILL_BODY_MAX_CHARS,
          help: `Runtime cap: ${SKILL_BODY_MAX_CHARS} characters`,
        }),
      ],
    },
  ],
};

const SCRIPT_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    name: '',
    description: '',
    enabled: true,
    version: 1,
    shell: '/bin/sh',
    body: '#!/bin/sh\n',
    timeout_seconds: null,
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        ...identityFields(),
        booleanField('enabled', 'Enabled'),
        numberField('version', 'Version'),
        selectField('shell', 'Shell', [
          { value: '/bin/sh', label: '/bin/sh' },
          { value: '/bin/bash', label: '/bin/bash' },
          { value: 'sh', label: 'sh' },
          { value: 'bash', label: 'bash' },
        ]),
        numberField('timeout_seconds', 'Timeout seconds', { emptyAsNull: true }),
      ],
    },
    {
      title: 'Script',
      fields: [
        markdown('body', 'Body', {
          preview: 'code',
          help: 'Shell source executed by the script node',
        }),
      ],
    },
  ],
};

const SANDBOX_PROFILE_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    image: '',
    backend: null,
    workdir: '/workspace',
    timeout_seconds: 30,
    session_timeout_seconds: 900,
    max_output_chars: 8000,
    max_file_chars: 20000,
    max_patch_chars: 50000,
    network: false,
    keep_alive_command: 'sleep infinity',
    cpu_request: '100m',
    cpu_limit: '1',
    memory_request: '128Mi',
    memory_limit: '512Mi',
    env: {},
    secret_env: {},
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        text('id', 'ID', {
          required: true,
          help: 'Lowercase slug; immutable after creation',
        }),
        text('image', 'Image', { required: true, wide: true }),
        selectField('backend', 'Backend', [
          { value: '', label: 'Default' },
          { value: 'local', label: 'Local' },
          { value: 'docker', label: 'Docker' },
          { value: 'kubernetes', label: 'Kubernetes' },
        ], { emptyAsNull: true }),
        text('workdir', 'Working directory'),
        booleanField('network', 'Network enabled'),
        text('keep_alive_command', 'Keep-alive command'),
      ],
    },
    {
      title: 'Limits',
      fields: [
        numberField('timeout_seconds', 'Command timeout seconds'),
        numberField('session_timeout_seconds', 'Session timeout seconds'),
        numberField('max_output_chars', 'Max output characters'),
        numberField('max_file_chars', 'Max file characters'),
        numberField('max_patch_chars', 'Max patch characters'),
        text('cpu_request', 'CPU request'),
        text('cpu_limit', 'CPU limit'),
        text('memory_request', 'Memory request'),
        text('memory_limit', 'Memory limit'),
      ],
    },
    {
      title: 'Environment',
      fields: [
        kvField('env', 'Environment'),
        jsonField('secret_env', 'Secret environment', {
          rows: 5,
          defaultValue: {},
          help: 'Map env names to {"secret": "...", "key": "..."}',
        }),
      ],
    },
  ],
};

const PROMPT_SCHEMA: KindFormSchema = {
  defaults: { id: '', name: '', enabled: true, version: 1, body: '' },
  sections: [
    {
      title: 'Basics',
      fields: [
        text('id', 'ID', { required: true }),
        text('name', 'Name'),
        booleanField('enabled', 'Enabled'),
        numberField('version', 'Version'),
      ],
    },
    {
      title: 'Prompt',
      fields: [
        markdown('body', 'Body', {
          help: 'Prompt template body; preview renders Markdown',
        }),
      ],
    },
  ],
};

const MODEL_ALIAS_SCHEMA: KindFormSchema = {
  defaults: {
    id: '',
    provider: 'litellm',
    description: '',
    enabled: true,
    context_tokens: null,
    max_output_tokens: null,
  },
  sections: [
    {
      title: 'Basics',
      fields: [
        text('id', 'ID', { required: true }),
        text('provider', 'Provider'),
        textarea('description', 'Description', { rows: 2 }),
        booleanField('enabled', 'Enabled'),
        numberField('context_tokens', 'Context tokens', { emptyAsNull: true }),
        numberField('max_output_tokens', 'Max output tokens', { emptyAsNull: true }),
      ],
    },
  ],
};

const ROUTING_SCHEMA: KindFormSchema = {
  defaults: {
    enabled: false,
    embedding_model: 'embedding-default',
    embedding_dim: 1024,
    document_prefix: '',
    query_prefix: '',
    k: 3,
    sim_threshold: 0.35,
    abs_min: 0.5,
  },
  sections: [
    {
      title: 'Routing',
      fields: [
        booleanField('enabled', 'Routing enabled'),
        text('embedding_model', 'Embedding model'),
        numberField('embedding_dim', 'Embedding dimension'),
        numberField('k', 'Candidates (k)'),
        numberField('sim_threshold', 'Similarity threshold'),
        numberField('abs_min', 'Absolute minimum score'),
        text('document_prefix', 'Document prefix'),
        text('query_prefix', 'Query prefix'),
      ],
    },
  ],
};

const SANDBOX_SETTINGS_SCHEMA: KindFormSchema = {
  defaults: {
    backend: 'local',
    allow_local_backend: false,
    manage_network_policy: true,
    namespace: 'brass-sandboxes',
    runner_port: 8080,
    startup_timeout_seconds: 60,
    default_profile: 'default',
    allowed_secrets: [],
  },
  sections: [
    {
      title: 'Sandbox globals',
      fields: [
        selectField('backend', 'Backend', [
          { value: 'local', label: 'Local' },
          { value: 'docker', label: 'Docker' },
          { value: 'kubernetes', label: 'Kubernetes' },
        ]),
        booleanField('allow_local_backend', 'Allow local backend'),
        booleanField('manage_network_policy', 'Manage network policy'),
        text('namespace', 'Namespace'),
        numberField('runner_port', 'Runner port'),
        numberField('startup_timeout_seconds', 'Startup timeout seconds'),
        text('default_profile', 'Default profile'),
        listField('allowed_secrets', 'Allowed secret names'),
      ],
    },
  ],
};

const SECURITY_POLICY_SCHEMA: KindFormSchema = {
  defaults: {
    default: 'deny',
    authenticated: { agents: ['*'], tools: ['*'], deny_agents: [], deny_tools: [] },
    roles: {},
    users: {},
    services: {},
    approval_required: [],
  },
  sections: [
    {
      title: 'Policy',
      fields: [
        selectField('default', 'Default decision', [
          { value: 'deny', label: 'Deny' },
          { value: 'allow', label: 'Allow' },
        ]),
        listField('approval_required', 'Approval-required tools', {
          help: 'Glob patterns such as pullini:*delete*, one line or comma separated',
        }),
      ],
    },
    {
      title: 'Authenticated rule',
      description: 'Baseline allow lists for every authenticated caller.',
      fields: [
        listField('authenticated.agents', 'Allowed agents'),
        listField('authenticated.tools', 'Allowed tools'),
        listField('authenticated.deny_agents', 'Denied agents'),
        listField('authenticated.deny_tools', 'Denied tools'),
      ],
    },
    {
      title: 'Role, user and service rules',
      description: 'Maps of rule name to AccessRule objects, edited as JSON.',
      fields: [
        jsonField('roles', 'Roles', { defaultValue: {}, rows: 5 }),
        jsonField('users', 'Users', { defaultValue: {}, rows: 5 }),
        jsonField('services', 'Services', { defaultValue: {}, rows: 5 }),
      ],
    },
  ],
};

const SCHEMAS: Record<RegistryKind, KindFormSchema> = {
  agent: AGENT_SCHEMA,
  workflow: WORKFLOW_SCHEMA,
  mcp: MCP_SCHEMA,
  skill: SKILL_SCHEMA,
  script: SCRIPT_SCHEMA,
  sandbox_profile: SANDBOX_PROFILE_SCHEMA,
  prompt: PROMPT_SCHEMA,
  model_alias: MODEL_ALIAS_SCHEMA,
  routing_settings: ROUTING_SCHEMA,
  sandbox_settings: SANDBOX_SETTINGS_SCHEMA,
  security_policy: SECURITY_POLICY_SCHEMA,
};

const LABELLED_KINDS: RegistryKind[] = [
  'agent',
  'workflow',
  'mcp',
  'skill',
  'script',
  'sandbox_profile',
  'prompt',
  'model_alias',
];

for (const kind of LABELLED_KINDS) {
  SCHEMAS[kind].sections[0].fields.push(
    kvField('labels', 'Labels', {
      help: 'Optional selection metadata, one key=value per line',
    }),
  );
}

export function getKindFormSchema(kind: RegistryKind): KindFormSchema {
  return SCHEMAS[kind];
}

export function getEmptyRecordPayload(kind: RegistryKind): Record<string, unknown> {
  return structuredClone(SCHEMAS[kind].defaults);
}
