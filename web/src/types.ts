import type { AssertionJSON } from './webauthn.ts'

export type Timestamp = string
export type Role = 'human' | 'agent'
export type AuthMode = 'strict' | 'session_unlock'
export type AuthProof = { password: string; credential?: never } | { credential: AssertionJSON; password?: never }
export interface CredentialInfo {
  credential_id: string
  label: string
  created_at: Timestamp
  last_used_at: Timestamp | null
}
export interface AuthStatus {
  auth_mode: AuthMode
  password_set: boolean
  windows_hello_available: boolean
  credentials: CredentialInfo[]
  unlock_ttl_minutes: number
  unlocked: boolean
}

export interface Room {
  id: number
  slug: string
  name: string
  description: string
  created_at: Timestamp
  archived_at: Timestamp | null
  board_max_chars: number
  collab_dir: string | null
}
export type RoomCreate = Pick<Room, 'name' | 'slug'> & { description?: string }
export type Rule = { content: string }
export interface FileRef {
  path: string
  start_line: number | null
  end_line: number | null
}
export interface MediaItem {
  path: string
  kind: 'image' | 'video' | 'audio' | 'file'
  original_name?: string | null
}
export interface FileItem extends MediaItem {
  name: string
  size: number
}
export interface RoomScope {
  collab_dir: string
  uploads_dir: string
  categories: {
    shared: (FileItem & { source: 'shared' })[]
    artifacts: (FileItem & { rel_path?: string; source: 'artifact' })[]
    referenced: {
      path: string
      name: string
      kind: FileItem['kind']
      exists: boolean
      message_seq: number
      source: 'referenced'
    }[]
  }
}
export interface TurnLimit {
  room_id?: number
  chain_key: string
  turn_count: number
  max_turns: number
  last_seq?: number | null
  seq?: number | null
  paused: boolean
  target_handle?: string | null
}
export interface FileContent {
  path: string
  content: string
  truncated: boolean
}
export interface FileRequest {
  path: string
  action?: 'open' | 'open_with' | 'reveal' | 'ide' | null
  line?: number | null
}
export interface MessageInput {
  content?: string
  reply_to_seq?: number | null
  media_paths?: string[]
  file_refs?: (Partial<FileRef> & { path: string })[]
  kind?: 'text' | 'media' | null
}
export type AgentIdentity = { conv_id: string; handle: string }
export interface MessageAck {
  seq: number
  room_id: number | null
  conv_id: string
  target_handle: string | null
  status: 'pending' | 'delivered' | 'acked'
  delivered_at: Timestamp | null
  acked_at: Timestamp | null
  retry_count?: number
  last_error?: string | null
  batch_max_seq?: number | null
}
export interface Message {
  seq: number
  room_id: number
  sender_role: Role
  sender_id: string
  sender_handle: string
  content: string
  created_at: Timestamp
  edited_at: Timestamp | null
  deleted_at: Timestamp | null
  reply_to_seq: number | null
  kind: 'text' | 'media'
  mentions: string[]
  mentions_meta: AgentIdentity[]
  media_items: MediaItem[]
  file_refs: FileRef[]
  pinned: boolean
  pinned_by: string | null
  pinned_at: Timestamp | null
  // History omits receipts. The UI may attach them from delivery state.
  acks?: MessageAck[]
}
export interface SearchResult extends Message {
  room_slug: string
  room_name: string
}
export interface ActiveDay {
  date: string
  count: number
  first_seq: number
  last_seq: number
}
export interface Unread {
  messages: (Message & { room_slug: string })[]
  omitted: { count: number; from_seq: number; to_seq: number } | null
}
export interface PendingMessage extends Message {
  room_slug: string
  status: 'pending'
  target_handle: string | null
}
export type HistoryQuery = { since?: number; before?: number; limit?: number; pinned_only?: boolean }
export type SearchQuery = { limit?: number; offset?: number }

export interface AgentProfile {
  display_name: string | null
  provider: string | null
  model: string | null
  cwd: string | null
  platform: string | null
  platform_session_ref: string | null
  host_id: string | null
}
export type AgentRegister = AgentIdentity & Partial<AgentProfile>
export interface ContextUsage {
  context_used: number | null
  context_limit: number | null
  context_percent: number | null
}
export interface Agent extends AgentIdentity, AgentProfile, ContextUsage {
  status: string
  created_at: Timestamp
  last_seen_at: Timestamp | null
  heartbeat_at: Timestamp | null
  status_updated_at: Timestamp | null
  context_updated_at: Timestamp | null
  approval_client?: string | null
  approval_task?: string | null
  approval_hint?: string | null
  approval_kind?: 'client_auth' | 'room_confirm' | null
}
export interface Member extends Agent {
  joined_at: Timestamp
  last_read_seq: number
  last_ack_seq: number
  watch_online: boolean
  token_usage?: { input_tokens?: number; output_tokens?: number; total_tokens?: number }
}
interface RoomRecord {
  id: number
  room_id: number
  created_at: Timestamp
  updated_at: Timestamp
}
interface Creator {
  creator_role: Role
  creator_id: string
}
interface BoardFields {
  item_key: string | null
  label: string | null
  content: string
  value: string | null
  icon: string | null
  pinned: boolean
  sort_order: number
}
export interface BoardItem extends RoomRecord, BoardFields {
  author_role: Role
  author_id: string
  updated_by: string | null
}
export type BoardWrite = Partial<BoardFields> & { conv_id?: string | null } &
  ({ content: string } | { value: string })

export type TaskStatus = 'todo' | 'in_progress' | 'review' | 'done' | 'blocked'
export type Priority = 'low' | 'medium' | 'high' | 'urgent'
interface TaskFields {
  title: string
  description: string
  status: TaskStatus
  priority: Priority
  assignee: string | null
  assignee_id?: string | null
  source_seq: number | null
  file_path: string | null
  sort_order: number
  due_at: Timestamp | null
}
export interface Task extends RoomRecord, Creator, TaskFields {
  version?: number
}
export type TaskPatch = Partial<TaskFields> & { version?: number }
export type TaskCreate = TaskPatch & { title: string; conv_id?: string | null }
export interface TaskClaim {
  conv_id?: string | null
  assignee?: string | null
  assignee_id?: string | null
  version?: number
}

type ActiveState = 'active' | 'paused' | 'cancelled'
type ReviewPhase = 'independent_analysis' | 'serial_consensus'
type Verdict = 'clean_pass' | 'no_edit' | 'minor_edit' | 'substantive_edit'
export interface WorkflowCreate {
  goal: string
  participants: string[]
  title?: string
  template?: string | null
  target_passes?: number
  consensus_file?: string | null
  blind_independent?: boolean
  allow_vote_only?: boolean
  conv_id?: string | null
}
export interface WorkflowPatch {
  version: number
  title?: string
  goal?: string
  status?: ActiveState
  target_passes?: number
  consensus?: string | null
  consensus_file?: string | null
  consensus_message_seq?: number | null
  blind_independent?: boolean
  allow_vote_only?: boolean
}
export type WorkflowAdvance = { version: number; notify?: boolean }
export interface WorkflowSubmit extends WorkflowAdvance {
  conv_id: string
  phase?: ReviewPhase | null
  content?: string
  message_seq?: number | null
  artifact_path?: string | null
  verdict?: Verdict | null
}
export interface WorkflowSubmission {
  workflow_id: number
  conv_id: string
  phase: ReviewPhase
  content: string
  submitted_at: Timestamp
  status: string
  message_seq: number | null
  artifact_path: string | null
  verdict: Verdict | null
  hidden?: boolean
}
export interface WorkflowRevision {
  id: number
  workflow_id: number
  conv_id: string
  phase: ReviewPhase
  workflow_version: number
  content: string
  message_seq: number | null
  artifact_path: string | null
  verdict: Verdict | null
  submitted_at: Timestamp
  hidden?: boolean
}
export interface Workflow extends RoomRecord, Required<Omit<WorkflowCreate, 'conv_id' | 'blind_independent' | 'allow_vote_only'>> {
  version: number
  phase: ReviewPhase | 'completed'
  status: ActiveState | 'completed'
  current_turn_index: number
  current_turn: string | null
  clean_passes: number
  consensus: string | null
  consensus_message_seq?: number | null
  blind_independent?: boolean
  allow_vote_only?: boolean
  submissions_hidden?: boolean
  created_by: string | null
  submissions: WorkflowSubmission[]
  revisions?: WorkflowRevision[]
}
export interface RoomExport {
  room: Room
  members: Pick<Member, 'conv_id' | 'handle' | 'display_name' | 'provider' | 'model' | 'joined_at'>[]
  board: BoardItem[]
  // The export serializes the database priority directly.
  tasks: (Omit<Task, 'priority'> & { priority: number })[]
  workflow: Omit<Workflow, 'current_turn' | 'submissions' | 'revisions'> | null
  workflows?: Workflow[]
  messages: Message[]
}

type Schedule = 'once' | 'interval' | 'daily' | 'event'
type Target = Role | 'room' | 'all'
export interface AlarmPatch {
  name?: string
  content?: string
  target_kind?: Target
  target_id?: string
  target_handle?: string
  state?: ActiveState
  tz_name?: string
  schedule_kind?: Schedule
  after_seconds?: number
  at?: string
  every_seconds?: number
  count?: number
  daily_time?: string
  event?: string
  timeout_seconds?: number
  timeout_at?: Timestamp
}
export interface AlarmCreate extends AlarmPatch {
  content: string
  conv_id?: string
  creator_id?: string
  creator_role?: Role
}
export interface Alarm extends RoomRecord, Creator {
  name: string | null
  content: string
  target_kind: Target
  target_id: string | null
  target_handle: string | null
  state: ActiveState | 'missed' | 'completed'
  tz_name: string
  schedule_kind: Schedule
  next_run_at: Timestamp | null
  timeout_at: Timestamp | null
  local_spec: string | null
  period: number | null
  remaining: number | null
}
export interface AlarmRun {
  id: number
  alarm_id: number
  scheduled_at: Timestamp
  fired_at: Timestamp | null
  state: 'pending' | 'sending' | 'missed' | 'fired'
  message_seq: number | null
  error: string | null
}
export type Signal = { name: string; event_id?: string | null; conv_id?: string | null }
export type TriggerResult = { triggered: number; run_ids: number[] }
export interface Alert {
  id: number
  room_id: number
  message_seq: number | null
  run_id: number | null
  kind: string
  content: string
  created_at: Timestamp
  read_at: Timestamp | null
}

export interface Settings {
  auth_mode: AuthMode
  unlock_ttl_minutes: number
  theme: string
  language: string
  default_timezone: string
  preferred_ide: string
  toast_enabled: boolean
  human_mention_alerts_enabled: boolean
  auto_check_updates: boolean
}
export type SettingsUpdate = { [K in Exclude<keyof Settings, 'auth_mode'>]?: Settings[K] | null }
export type Health = {
  ok: true
  human_handle: string
  default_room: string
  version?: string
  commit?: string | null
  boot_id?: string
  run_mode?: string
  max_upload_bytes?: number
  agent_pingpong_max_turns?: number
}
export type UpdateState =
  | 'idle'
  | 'checking'
  | 'up_to_date'
  | 'available'
  | 'offline'
  | 'rate_limited'
  | 'updating'
  | 'restart_required'
  | 'restarting'
  | 'error'
export type UpdateInstallMode = 'git' | 'zip'
export interface UpdateStatus {
  state: UpdateState
  repo: string
  branch: string
  install_mode: UpdateInstallMode
  current_version: string
  current_commit: string | null
  current_commit_short: string | null
  latest_commit: string | null
  latest_commit_short: string | null
  latest_message: string | null
  published_at: string | null
  release_url: string | null
  update_available: boolean
  needs_baseline: boolean
  can_self_update: boolean
  can_restart: boolean
  run_mode: string
  git_available: boolean
  npm_available: boolean
  checked_at: string | null
  retry_after: number | null
  step: string | null
  progress: number
  logs: string[]
  error: string | null
  dirty_files: string[]
  auto_check_updates: boolean
}
export interface UpdateRestartResponse {
  ok: boolean
  restarting: boolean
  boot_id: string
  run_mode: string
  message: string | null
}
export interface Doctor {
  python: string
  sqlite_fts5: boolean
  windows_hello: boolean
  hello_pending: boolean
  tools: Record<string, string[]>
  hooks: Record<string, boolean>
}
export type HookTarget = 'antigravity' | 'claude'
export type HookChange = { target: HookTarget; action: 'install' | 'uninstall'; path?: string | null }
interface HookInfo {
  path: string
  installed: boolean
  changed: boolean
  backup: string | null
}
export type HookStatus = Partial<Record<HookTarget, HookInfo | { installed: false; error: string }>>
export type HookResult = HookInfo & Pick<HookChange, 'target' | 'action'> & { ok: true }
interface McpServers {
  agentdeck: { command: string; args: string[]; env: { AGENTDECK_URL: string } }
}
export interface McpConfig {
  antigravity: { mcpServers: McpServers }
  claude: { mcpServers: McpServers }
  cursor: { mcpServers: McpServers }
  codex: { mcp_servers: McpServers }
  codex_toml: string
}
export interface ClaudeQuota {
  [field: string]: number | string | null | ClaudeQuota | undefined
  five_hour?: ClaudeQuota
  seven_day?: ClaudeQuota
  context_window?: ClaudeQuota
  rate_limits?: ClaudeQuota
  used_percentage?: number
  resets_at?: Timestamp | number
}
type ProviderQuota = Partial<ContextUsage> & { rate_limits?: Record<string, unknown> }
export interface Quota {
  antigravity: ProviderQuota
  codex: ProviderQuota
  claude: ClaudeQuota
}

export type ServerEvent =
  | { type: 'message' | 'pin'; message: Message }
  | { type: 'acks_updated'; room_id: number; updates: { seq: number; acks: MessageAck[] }[] }
  | { type: 'turn_limit'; room_id: number; chain_key: string; turn_count: number; max_turns: number; seq?: number | null; paused: boolean; target_handle?: string | null; action?: 'continue' | 'stop' }
  | { type: 'human_alert'; seq: number }
  | { type: 'alerts_updated'; alert_id: number; all?: never }
  | { type: 'alerts_updated'; all: true; alert_id?: never }
  | { type: 'settings_updated'; settings: Settings }
  | ({ type: 'agent_updated'; conv_id: string; room_id?: number; joined?: boolean; old_conv_id?: string } & Partial<Member>)
  | { type: 'board_updated'; room_id: number; key: string }
  | { type: 'task_created' | 'task_updated' | 'task_deleted'; room_id: number; task_id: number; task: Task }
  | { type: 'workflow_updated'; room_id: number; workflow: Workflow }
  | { type: 'alarm_updated'; alarm: Alarm }
  | { type: 'update_status'; status: UpdateStatus }
