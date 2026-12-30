/**
 * agent_id → 该 agent 注册的 IM 账号（User.name / 头像）。
 *
 * WHY THIS EXISTS
 * ---------------
 * An agent's IM account is not stored anywhere the client can read directly — it
 * only exists as a **group member row** (`members[].is_agent && .agent_id`). The
 * private-chat entry looked that up in `g-default` alone, so any agent that lives
 * in another group answered 「还没有 IM 账号，私信暂不可用」 while its avatar was
 * sitting in the very group the user was looking at (reported 2026-10-31 for
 * `game_qa-001`, which belongs to the project group).
 *
 * So: collect from **every** group the user can see. First sighting wins, which
 * keeps the display name stable when an agent is in several groups.
 */
import { groupAPI, type GroupListItem, type GroupResponse } from '../services/api';

export type AgentImEntry = { name: string; avatar: string | null };

/** Pure collector — the part worth testing without a network. */
export function collectAgentImDirectory(
  groups: Array<Pick<GroupResponse, 'members'> | null | undefined>,
): Record<string, AgentImEntry> {
  const map: Record<string, AgentImEntry> = {};
  for (const g of groups) {
    for (const m of g?.members || []) {
      if (!m?.is_agent || !m.agent_id) continue;
      const id = String(m.agent_id).trim();
      if (!id || map[id]) continue;
      map[id] = { name: String(m.name || '').trim(), avatar: m.avatar ?? null };
    }
  }
  return map;
}

let cached: Record<string, AgentImEntry> | null = null;
let inflight: Promise<Record<string, AgentImEntry>> | null = null;

async function fetchDirectory(): Promise<Record<string, AgentImEntry>> {
  const list = await groupAPI.getGroups();
  // Default collaboration group first: if an agent is in several, the name the
  // collaborator list shows should win over a project-group override.
  const ids = list
    .map((g: GroupListItem) => String(g.id))
    .sort((a, b) => (a === 'g-default' ? -1 : b === 'g-default' ? 1 : 0));
  const details = await Promise.all(
    ids.map((id) => groupAPI.getGroup(id).catch(() => null)),
  );
  return collectAgentImDirectory(details);
}

/**
 * Cached directory. `force` re-reads once — used after a miss, so an agent that
 * was added to a group a minute ago resolves without a page reload.
 */
export async function loadAgentImDirectory(opts?: { force?: boolean }): Promise<Record<string, AgentImEntry>> {
  if (opts?.force) {
    cached = null;
    inflight = null;
  }
  if (cached) return cached;
  if (!inflight) {
    inflight = fetchDirectory()
      .then((map) => {
        cached = map;
        return map;
      })
      .finally(() => {
        inflight = null;
      });
  }
  return inflight;
}

/** Test hook: drop the cache so each test starts from a clean slate. */
export function resetAgentImDirectoryCache(): void {
  cached = null;
  inflight = null;
}
