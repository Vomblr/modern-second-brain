// Запросы к серверу панели и формы его ответов (brain/views.py).
import type { BaseFilters } from "./route";
export type Fact = {
  id: number; topic: string; type: string; text: string; valid_from: string;
  due: string | null; overdue_days: number; age_days: number; records: number[];
};
export type Change = {
  id: number; topic: string; text: string; kind: "replaced" | "done" | "cancelled" | "decision";
  old_text: string | null; at: string;
};
export type Source = {
  source: string; title: string; about: string; records: number; week: number;
  error: string | null; silent_days: number | null;
};
export type Sync = {
  state: string; finished_at: string | null;
  progress: { done: number; total: number; current: string | null } | null;
  errors: { source: string; error: string }[];
  sources: string[];
  setup_needed: boolean;
};
export type Home = {
  generated_at: string;
  counts: { sources_on: number; sources_all: number; records: number; knowledge: number; facts: number; topics: number };
  attention: { overdue: Fact[]; open: Fact[]; stale: Fact[]; priorities: Fact[] };
  changes: { total: number; items: Change[] };
  work: { records: number; projects: number; items: { key: string; name: string; count: number; last_title: string; topic: string | null }[] };
  weekly: { week: string; count: number }[];
  sources: Source[];
  week_topics: string[];
  fact_types: { type: string; title: string; count: number }[];
  topics: { total: number; kinds: Record<string, number>; top: { name: string; kind: string; total: number }[] };
  sync: Sync;
};
export type Atom = { type: string; text: string };
export type SearchItem = {
  id: number; title: string; source: string; source_title: string; project: string; updated_at: string; atom: Atom | null;
};
export type SearchResult = { total: number; capped: boolean; items: SearchItem[] };
export type RecordCard = {
  id: number; source: string; source_title: string; title: string; project: { key: string; name: string } | null;
  location: string | null; started_at: string | null; updated_at: string; summary: string | null;
  questions: string[]; keywords: string[]; atoms: Atom[];
  facts: { id: number; topic: string; type: string; text: string; status: string }[];
  similar: { id: number; source: string; title: string; updated_at: string; score: number }[];
  preview: string; body_len: number;
  status: "card" | "wait" | "err"; error: string | null; source_url: string | null;
  artifacts: { links: { url: string; host: string; path: string }[]; files: string[]; commands: string[] };
};
export type SearchParams = { q: string; type: string; days: number; source: string };

// Раздел «Проекты» (brain/topic_views.py).
export type TopicCard = {
  name: string; kind: string; facts: number; open: number; overdue: number; parts: number; records: number;
  last: string; types: Record<string, number>;
};
export type TopicList = {
  topics: TopicCard[];
  all: { name: string; kind: string; facts: number; depth: number }[];
  folders: { total: number; linked: number; linked_records: number };
};
export type TopicFact = Fact & { part: string | null; stale: boolean; status: string; closed_at: string | null };
export type FolderLink = {
  key: string; name: string; origin: "manual" | "name" | "facts"; votes: [number, number] | null; records: number; topic: string;
};
export type RecordRow = { id: number; title: string; source: string; source_title: string; folder: string; updated_at: string };
export type TopicPage = {
  name: string; kind: string; aliases: string[]; parent: string | null;
  parts: { name: string; facts: number }[];
  facts: Record<string, TopicFact[]>;
  history: TopicFact[];
  folders: FolderLink[];
  records: { total: number; items: RecordRow[] };
  from_facts: number; last: string;
};
export type FreeFolder = { key: string; name: string; records: number; manual: boolean };
export type Edit = { ok: boolean; message: string; name: string | null };

// Раздел «База» (brain/base_views.py).
export type FeedItem = {
  id: number; title: string; source: string; source_title: string; folder: string; updated_at: string;
  topics: string[]; status: "card" | "wait" | "err"; atoms: Atom[]; atoms_total: number;
};
export type Feed = { total: number; knowledge: number; items: FeedItem[] };
export type SourceRow = {
  source: string; title: string; about: string; hint: string; records: number; week: number; nocard: number;
  waiting: number; skipped: number | null; ran: boolean; last_success: string | null; error: string | null;
  silent_days: number | null; usual_days: number | null; quiet: boolean;
};
export type Sources = { items: SourceRow[]; pending: number; batch_limit: number };

// Раздел «Граф» (brain/graph_views.py): записи и центры компактными массивами.
export type GraphHub = {
  key: string; label: string; kind: string; records: number; facts: number; last: string; by_source: [number, number][];
};
export type GraphData = {
  sources: { source: string; title: string }[];
  hubs: GraphHub[];
  hub_links: [number, number, number, number][];          // центр, центр, общие записи, похожие записи
  records: [number, string, number, string, number[]][];  // id, название, источник, дата, центры
  pairs: [number, number, number][];                       // id, id, сходство
};

// Экран «Настройка» (brain/setup_views.py). Секреты сервер не возвращает: только «сохранён» или нет.
export type Check = { ok: boolean; text: string; command?: string };
export type SetupField = {
  key: string; label: string; kind: "text" | "list" | "secret" | "paths"; help: string; required: boolean;
  value?: string | string[]; saved?: boolean;
};
export type SetupSource = {
  source: string; title: string; enabled: boolean; detect: string | null; need: string; help: string; fields: SetupField[];
  scan?: { at?: string; candidates: number; skipped: Record<string, number>; examples: { path: string; reason: string }[] };
};
export type SetupProvider = {
  name: string; base_url: string; model: string; custom: boolean; requires_key: boolean; has_key: boolean;
};
export type SetupModel = {
  provider: string; base_url: string; model: string; has_key: boolean; configured: boolean; providers: SetupProvider[];
};
export type SetupState = {
  needed: boolean; done: boolean; model: SetupModel; sources: SetupSource[];
  mcp: { command: string; claude_code: string; codex: string; claude_desktop: string };
  autostart: { on: boolean; status: string };
  knowledge: { enabled: boolean; owner: string };
};
export type SourcePayload = {
  enabled: boolean; fields?: Record<string, string>; secrets?: Record<string, string>; force?: boolean;
};

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit, retry = true): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { credentials: "same-origin", ...init });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "Сервер остановлен. Открой базу из значка в меню.");
  }
  // База занята синхронизацией: одна повторная попытка.
  if (res.status === 503 && retry) {
    await new Promise((done) => setTimeout(done, 800));
    return request<T>(path, init, false);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(res.status, (data as { error?: string }).error || `Ошибка ${res.status}`);
  return data as T;
}

export const api = {
  home: () => request<Home>("/api/home"),
  status: () => request<Sync>("/api/status"),
  search: (p: SearchParams, signal?: AbortSignal) => {
    const query = new URLSearchParams({ q: p.q });
    if (p.type) query.set("type", p.type);
    if (p.days) query.set("days", String(p.days));
    if (p.source) query.set("source", p.source);
    return request<SearchResult>(`/api/search?${query}`, { signal });
  },
  record: (id: number) => request<RecordCard>(`/api/records/${id}`),
  recordBody: (id: number) => request<{ body: string }>(`/api/records/${id}/body`),
  setStatus: (id: number, status: "done" | "active" | "wrong" | "dropped") =>
    post<{ ok: boolean; message: string }>(`/api/facts/${id}/status`, { status }),
  topics: () => request<TopicList>("/api/topics"),
  topic: (name: string) => request<TopicPage>(topicPath(name)),
  renameTopic: (name: string, to: string) => post<Edit>(topicPath(name, "rename"), { name: to }),
  setParent: (name: string, parent: string | null) => post<Edit>(topicPath(name, "parent"), { parent }),
  setKind: (name: string, kind: string) => post<Edit>(topicPath(name, "kind"), { kind }),
  mergeTopic: (name: string, into: string) => post<Edit>(topicPath(name, "merge"), { into }),
  moveFact: (id: number, topic: string) => post<Edit>(`/api/facts/${id}/move`, { topic }),
  folders: () => request<{ items: FreeFolder[] }>("/api/folders"),
  linkFolder: (key: string, topic: string | null) => post<Edit>(`/api/folders/${encodeURIComponent(key)}`, { topic }),
  resetFolder: (key: string) => post<Edit>(`/api/folders/${encodeURIComponent(key)}`, { reset: true }),
  feed: (f: BaseFilters, offset = 0, signal?: AbortSignal) => request<Feed>(`/api/feed?${feedQuery(f, { offset })}`, { signal }),
  feedTypes: () => request<Record<string, number>>("/api/feed/types"),
  feedMarkdown: (f: BaseFilters) => request<{ markdown: string; total: number; truncated: boolean }>(`/api/feed/markdown?${feedQuery(f)}`),
  sources: () => request<Sources>("/api/sources"),
  startSync: () => post<{ ok: boolean; message: string }>("/api/sync", {}),
  graph: () => request<GraphData>("/api/graph"),
  setup: () => request<SetupState>("/api/setup"),
  setupModel: (body: { base_url: string; model: string; api_key?: string }) =>
    post<{ model: SetupModel; check: Check }>("/api/setup/model", body),
  setupSource: (name: string, body: SourcePayload) =>
    post<{ source: SetupSource; check: Check | null }>(`/api/setup/sources/${name}`, body),
  pickDocumentPath: (kind: "file" | "folder") => post<{ path: string }>("/api/setup/documents/pick", { kind }),
  setupAutostart: (on: boolean) => post<{ on: boolean; status: string; message: string }>("/api/setup/autostart", { on }),
  setupKnowledge: (body: { enabled: boolean; owner: string }) =>
    post<{ enabled: boolean; owner: string }>("/api/setup/knowledge", body),
  setupFinish: (body: { sources: Record<string, boolean>; autostart: boolean }) =>
    post<{ ok: boolean; message: string; autostart: string | null }>("/api/setup/finish", body),
};

function feedQuery(f: BaseFilters, extra: Record<string, number> = {}): string {
  const query = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...f, ...extra })) if (v) query.set(k, String(v));
  return query.toString();
}

function post<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

const topicPath = (name: string, action?: string) => `/api/topics/${encodeURIComponent(name)}${action ? `/${action}` : ""}`;
