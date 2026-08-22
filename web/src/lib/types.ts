// Shared shapes for the aanya PWA client, mirroring the wire formats used
// by orchestrator/server.py + orchestrator/pwa.py (see CLAUDE.md's "PWA
// client" and "Real-time WebSockets for the PWA" sections).

export interface AttachmentMeta {
  id: string | number;
  filename?: string;
  name?: string;
  content_type?: string;
  size?: number;
  path?: string;
  previewUrl?: string;
}

export interface StagedAttachment {
  localId: string;
  file: File;
  previewUrl: string | null;
  meta: AttachmentMeta | null;
  uploading: boolean;
  error: string | null;
}

export interface Conversation {
  id: string | number;
  title: string;
  message_count?: number;
  updated_at?: string;
}

export interface ConversationsResponse {
  conversations: Conversation[];
  total?: number;
  has_more?: boolean;
}

export interface RawMessage {
  query?: string;
  response?: string;
  outcome?: string;
  created_at?: string;
  user_attachments?: AttachmentMeta[];
  attachments?: AttachmentMeta[];
  activity?: Array<string | { text?: string; task_id?: string; taskId?: string }>;
  steps?: ThoughtStepData[];
  tasks?: TaskEventLike[];
}

export interface ConversationMessagesResponse {
  messages: RawMessage[];
  /** True while an agent run for this conversation is still in-flight server-side
   *  (even if the client's SSE stream was aborted — e.g. iOS suspend). */
  processing?: boolean;
}

export type TaskStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled' | string;

export interface TaskEventLike {
  id?: string | number;
  task_id?: string | number;
  title?: string;
  status?: TaskStatus;
  result?: string;
  error?: string;
  current_step?: string;
  conversation_id?: string | number;
  elapsed_seconds?: number;
  recent_activity?: Array<{ message: string; seconds_ago?: number }>;
  activity?: Array<string | { text?: string; message?: string }>;
}

export interface Task extends TaskEventLike {
  id: string;
}

export interface ThoughtStepData {
  kind: string;
  name?: string;
  args?: string;
  output?: string;
  icon?: string;
  raw?: string;
  taskId?: string | null;
  task_id?: string | null;
  status?: string;
}

export type WsEventKind =
  | 'hello'
  | 'ping'
  | 'pong'
  | 'snapshot'
  | 'activity'
  | 'task'
  | 'task_log'
  | 'error';

export interface WsEvent {
  type: WsEventKind;
  text?: string;
  task_id?: string | number;
  tasks?: TaskEventLike[];
  /** Recent task_log lines included on the handshake snapshot. */
  activity_backfill?: Array<{ type?: string; task_id?: string | number; message?: string }>;
  message?: string;
  error?: string;
  [key: string]: unknown;
}

export type SseEventKind = 'activity' | 'answer' | 'error' | 'task' | 'done';

export interface SseEvent {
  type: SseEventKind;
  text?: string;
  task_id?: string | number;
  answer?: string;
  attachments?: AttachmentMeta[];
  error?: string;
  status?: TaskStatus;
  result?: string;
  current_step?: string;
  title?: string;
  conversation_id?: string | number;
  [key: string]: unknown;
}

export interface ApiError extends Error {
  status?: number;
  isNetworkError?: boolean;
}

export type ConnState = 'idle' | 'busy' | 'error';

// ---------------------------------------------------------------------
// Chat message model (React state shape — mirrors app.js's per-message
// `el._thoughts` object, but as an immutable-update-friendly plain object
// instead of a DOM node property).
// ---------------------------------------------------------------------

export interface ChatThoughts {
  steps: ThoughtStepData[];
  startedAt: number;
  live: boolean;
  taskIds: string[];
  expectingTask?: boolean;
  outcome?: string;
  outcomeSpoken?: boolean;
  seenActivity?: string[];
}

export type MessageRole = 'user' | 'aanya' | 'error';

export interface ChatMessage {
  id: string;
  role: MessageRole;
  text: string;
  pending?: boolean;
  /** SSE aborted (e.g. iOS suspend) but the server is still working — keep
   *  showing a soft "processing in background" state, not a hard error. */
  background?: boolean;
  /** ISO timestamp — user bubbles show a WhatsApp-style clock under the text. */
  createdAt?: string;
  attachments?: AttachmentMeta[];
  thoughts?: ChatThoughts;
  taskStatuses?: Record<string, TaskStatus>;
}
