/**
 * Which task pages the board and Home read, and how they are put together.
 *
 * GET /api/tasks/ returns one page, newest first by creation date. With hundreds of
 * closed tasks, an old task that still waits for a person falls off that page: its
 * column counted it but showed nothing to approve. The board therefore reads each
 * column on its own, closed ones in short pages: 200 mixed tasks are 700 KB and took 7 s.
 */
const page = (status, limit = 200) => `/api/tasks/?status=${status}&limit=${limit}`;

/** Home's newest tasks of any status. */
export const NEWEST_TASKS = '/api/tasks/?limit=50';

/** Statuses that wait for a person. */
export const WAITING_PAGES = {
  inReview: page('in_review'),
  needsClarification: page('needs_clarification'),
  blocked: page('blocked'),
};

/** Everything that is not closed. */
export const OPEN_PAGES = {
  ...WAITING_PAGES,
  todo: page('todo'),
  inProgress: page('in_progress'),
};

/** Home: what waits for a person and what is being worked on. */
export const HOME_PAGES = { ...WAITING_PAGES, inProgress: OPEN_PAGES.inProgress };

export const BOARD_PAGES = {
  ...OPEN_PAGES,
  done: page('done', 50),
  failed: page('failed', 50),
  wontDo: page('wont_do', 25),
};

/**
 * in_progress, but no agent has it: sent back, approved or reopened work, or work at the
 * approval gate. With `rerun_requested` an agent is still on it and starts again after.
 */
export const waitsForAgent = (task) => task.status === 'in_progress' && !task.rerun_requested
  && Boolean(task.pending_agent_run || (task.requires_approval && !task.execution_approved));

/** Finished work that the agency checks and closes itself; nobody has to approve it. */
export const agencyReviews = (task) => task.status === 'in_review' && task.review_by === 'agency';

/** A task at the approval gate that the agency's reviewer decides about; nobody has to approve it. */
export const agencyDecides = (task) => task.approval_by === 'agency';

const idOf = (t) => t.task_id || t.id;

/** One list from several responses: each task once, in its latest version, newest first. */
export function mergeTaskPages(...responses) {
  const byId = new Map();
  responses.forEach((response) => (response?.tasks || []).forEach((task) => {
    const seen = byId.get(idOf(task));
    // The pages are read separately, so a task that just moved can be in two of them.
    if (!seen || (task.updated_at || 0) > (seen.updated_at || 0)) byId.set(idOf(task), task);
  }));
  return [...byId.values()].sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
}

/** Whether the task lists in `keys` are still loading, and the first error among them. */
export function listState(states, keys) {
  return {
    loading: keys.some((key) => states[key]?.loading),
    error: keys.map((key) => states[key]?.error).find(Boolean) || null,
  };
}

/** The tasks of `data` (a useSafeData result) read through `pages`, plus the newest page if it was read. */
export function tasksFrom(data, pages) {
  return mergeTaskPages(data.tasks, ...Object.keys(pages).map((key) => data[key]));
}
