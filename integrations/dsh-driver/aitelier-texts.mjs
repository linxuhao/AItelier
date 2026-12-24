/** AItelier's wording for dsh-director: the labels, texts and tool descriptions that
 *  name State, its tools and its MCP servers. Moved verbatim from runtime.mjs and
 *  tool-discovery.mjs (plugin design step 2), so this deployment's requests and its
 *  persisted message kinds are byte-for-byte what they were before the split. The
 *  generic plugin has its own neutral defaults (../dsh-director/lib/core.mjs). */
import { DORMANT_MIN_MINUTES, DORMANT_MAX_MINUTES } from '../dsh-director/lib/core.mjs';

export const stateInjectionSource = 'aitelier-driver-state';
/** Source kind for a State runtime event. Deliberately NOT `user`: a routine
 *  tick is not the owner speaking, and labelling it `user` made a driver hunt for
 *  a message that was never sent. */
export const runtimeEventSource = 'aitelier-runtime-event';
/** Source kind for the one-line plan brief a bound child gets after compaction. */
export const todoBriefSource = 'aitelier-todo-brief';
/** Source of the runtime's continuation question: not input, not a goal round, not a wake source. */
export const continueSource = 'aitelier-continue';

export const labels = Object.freeze({
  runtimeEvent: runtimeEventSource,
  continue: continueSource,
  todoBrief: todoBriefSource,
  context: stateInjectionSource,
  // The system clock line (message-time design 3.2): not input, never a wake source.
  clock: 'aitelier-clock',
  contextSection: 'aitelier:state',
  sectionPrefix: 'aitelier',
});

/** What a blocker that waits on the user must be: a question they can see. */
export const askTheUser = 'Anything that waits on your user (a ruling, an authorization, a hold only they can lift) must be an open question block they can see: check list_user_questions and ask, with send_user_message segments, each such decision that is not already open, before you answer NOTHING_LEFT or go dormant.';
export const continuationQuestion = 'AItelier continuation check: you ended a turn. Your goal is to finish the whole State DAG (every unfinished node and active issue_work item). Before parking, look for more work you can do now, in parallel with anything running: ready frontier nodes, unfinished DAG nodes, open issues you can close or advance, next steps you promised yourself, results you can collect. If there is one, do it now. If not, answer with one line that starts with NOTHING_LEFT: naming why each candidate is blocked or what you are waiting on. For a long background job you started, call watch_process with its pid instead of polling it. ' + askTheUser;
export const reviewInstruction = 'Recheck live State DAG (every unfinished node and ready frontier), open issues, next steps you promised yourself, results you can collect, worker capacity and prior blockers. Continue independent authorized work; a blocked task does not block the whole project. ' + askTheUser + ' If nothing is actionable, reply with one line that starts with NOTHING_LEFT: naming why each candidate is blocked; if nothing is in flight either, call idle_dormant with that reason, how long to sleep, and waiting_on (required whenever unfinished State DAG nodes remain) instead.';

export const discoveryTexts = Object.freeze({
  sectionName: 'aitelier:tool-discovery',
  section: 'MCP capabilities are available through search_tools(query) and call_tool(name, arguments). Search names/descriptions to retrieve only the relevant full parameter schemas; then use call_tool with the exact name and arguments. For AgentMCP image, OCR, PDF, audio or video work, for example search_tools({query:"agentmcp image",limit:3}), then call_tool({name:"<exact returned tool name>",arguments:{/* fields from its returned schema */}}). Search again after compaction if you need an earlier schema. Known names may be called without searching first. The everyday coding and coordination tools are listed directly; less-used ones (glob, web_fetch, web_search, goals, MCP resources and the rest) are not listed but are found with search_tools and called the same way. Discovery does not change your existing permissions.',
  searchDescription: 'Find available tools by name or description and return their parameter schemas (default 5, maximum 10). Includes the less-used native tools that are not listed (glob, web_fetch, web_search, goals, MCP resources) and the deferred MCP capabilities: State writes, pipelines, provider management, AgentMCP images/OCR/PDF/audio/video, devmcp and zvec. Use call_tool to invoke a result. The catalog follows live MCP updates and your own agent scope.',
});

export const texts = Object.freeze({
  askTheUser, continuationQuestion, reviewInstruction,
  reviewDue: 'AItelier director review due:\n',
  jobFinished: 'AItelier background job finished:\n',
  todoHandback: 'AItelier todo handback:\n',
  todoBatch: 'AItelier todo batch:\n',
  modelCompletion: 'AItelier model completion',
  contextHeader: 'AItelier driver state — startup / post-compaction snapshot:\n',
  toolDiscoverySection: discoveryTexts.section,
  heldWork: 'you hold live State claims',
  remainingWork: 'the State DAG still has unfinished nodes; finish them, or pass waiting_on naming specifically what you are waiting on',
  slotFree: 'AItelier worker slot free:\n',
  workersResumed: 'AItelier workers resumed after a restart:\n',
  wakesOn: ['State event', 'inbox message', 'owner message', 'child message', 'wake_after_minutes running out'],
  triageNote: 'These open issues have no work item and no DAG node left to do (none, or only VERIFIED or SUPERSEDED ones), so nothing else brings them back. Before you sleep again, triage each one you can decide now: resolve_issue (fixed, duplicate, moot, rejected or observed, naming the State record that took it), start_issue_work, or a node that takes it (both are refused while the project\'s node budget is full). Closing one is a claim too: close only what you measured or already ruled on. Leave one you cannot decide yet; the next sleep names others. A decision only your user can make is an open question, not an open issue.',
  ruleReviewNote: 'These are standing rules (force in_force) you have gone longest without being shown; every one is re-sent whole in each snapshot. For each you can decide now: still in force, leave it; replaced by a newer rule, supersede_driver_note_entry with that one; reading it can no longer change any decision, delist_driver_note_entry (its body stays readable at its address). Retire only what you know is obsolete; a rule that records your user\'s ruling stays until your user changes it. Leave one you cannot decide yet; the next review names others.',
  ruleReviewHeading: '\n\nStanding rules to review:\n',
  tools: {
    search_tools: discoveryTexts.searchDescription,
    todo_status: 'Read the frozen todo plan of a State attempt: brief, goal, next item, done and remaining items. Call it first, and again whenever you lost track (for example after compaction).',
    todo_plan: 'Director only. Freeze the todo plan of a State attempt before dispatching its native child, by expanding a repository template (see todo_templates) with params bound to that template\'s declared params. context_hash is the one start_external_attempt returned. A wrongly typed, missing or unknown param refuses the plan. Items cannot be supplied: when no template fits, add one under todo_templates/ through a reviewed code change.',
    todo_batch_plan: 'Director only. Freeze a todo BATCH for a State attempt from a kind: batch template (todo_templates lists find_verify): one find sub-plan per dimension now, one verify sub-plan per finding once every finder passed. Same arguments as todo_plan. dispatch holds the finder prompts, cut to the batch\'s max_parallel (concurrent finders; the rest are pending), each with its prompt_sha256: give each one verbatim to its own new native subagent, followed by a last line "prompt_sha256: <that sha>". A batch template refuses todo_plan, an ordinary template refuses this tool.',
    todo_finish: 'Director only. Re-evaluate every item of an attempt\'s plan; only when all pass, write the Git bundle, its sha256 and the candidate report and return their paths for report_external_attempt. When the host supplies compatible present bases the bundle is a delta against one (git_bundle adds base_commit); otherwise it is a full bundle. Top-level bundle_form (delta or full), bundle_bytes and, for full, bundle_fallback_reason make the chosen form and any fallback visible. Otherwise it is refused with the failing items. For a batch attempt it re-runs nothing: every sub-plan must already have passed, and the candidate also names the fan-in summary (evidence: false - record evidence from each verify report).',
    idle_dormant: `Director only. Call only when the entire State DAG is finished, OR when nothing is actionable/in flight and you explicitly pass waiting_on naming specifically what you are waiting on (for example an owner ruling, external system, peer driver, or scheduled window): stops the 15-minute idle review (no model turns while nothing happens) and compacts a large context once. wake_after_minutes (${DORMANT_MIN_MINUTES}-${DORMANT_MAX_MINUTES}) is how long you choose to sleep: when it runs out with no input you get one review, so pick it from when something you wait on could have changed. You stay subscribed: any State event, inbox message, owner message or child message wakes you earlier and the review resumes. Before calling it, every decision you wait on from your user must already be an open question block (list_user_questions). Refused with waiting_on_required while unfinished State DAG nodes or active issue_work remain and waiting_on is omitted. Also refused while you have a live child, a live State claim or an unfinished todo plan whose State attempt has not settled. A plan whose work item could not be read also refuses, but as unverified_plans rather than unfinished_plans: retry that read, never finish an unread plan, because nobody knows whether it is still work. Open issues never refuse it: a successful call reports them and names a few untracked ones to triage.`,
  },
});
