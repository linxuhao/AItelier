/** The directorHost contract, v1 (see ../host.d.ts).
 *
 *  A host is whatever connects dsh-director to a work/memory system: the
 *  backend adapter, the local-files reference host, or anyone else's. It is handed to
 *  the director through the cordis service `directorHost` (in process) - the
 *  interface is the product, the injection is only the wiring.
 *
 *  Loading REFUSES a host that cannot work, naming what is wrong, instead of
 *  degrading it to an empty one (design §9 MF3/MF4): a missing required operation,
 *  a version this director does not speak, or a capability it declares but does not
 *  implement. Optional operations that are absent degrade as `optionalDefaults`
 *  documents. */

import { readFileSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { ROOT_ROLES } from './roles.mjs';

export const HOST_MAJOR = 1;
export const REQUIRED_OPS = ['config', 'context', 'events'];
export const OPTIONAL_OPS = ['progress', 'workState', 'heldWork', 'remainingWork', 'openIssues', 'standingRules', 'roles', 'install', 'setup', 'texts', 'labels', 'attention', 'memory',
  'portfolio', 'handoff', 'proposals', 'channels', 'groups', 'catalog', 'media'];
/** v1.2 (plugin step 12): what each object-shaped capability must implement. */
const OBJECT_OPS = { attention: ['ask', 'close', 'list'], memory: ['ownerMessage'], portfolio: ['projects', 'project', 'conversation'],
  proposals: ['propose', 'withdraw'], channels: ['relay', 'bind', 'sourceOf', 'recordDelivery', 'list'],
  // Step 23 (design-steward 7.7): the family group's host side.
  groups: ['list', 'bind', 'relay', 'reply', 'recent', 'audience', 'ownerSpokeSince', 'familyNote', 'familyShow'],
  catalog: ['connections', 'resyncDue', 'humanInput'],
  // Step 24.2 (design-steward 7.8.12): the host's media library and its gateway fetch.
  media: ['ingest', 'resolve', 'read', 'fetch'] };
/** The states a work item can be in (aligned with MCP Tasks / A2A task states). */
export const WORK_STATES = ['working', 'input_required', 'completed', 'failed', 'cancelled', 'unknown'];
/** States after which nothing of the work item may run again. */
export const SETTLED_WORK_STATES = new Set(['completed', 'failed', 'cancelled']);
const REQUIRED_CONFIG = ['sessionId', 'provider', 'model', 'stateDir', 'dshEntry', 'rolesFile', 'todo'];
const REQUIRED_TODO = ['module', 'stateDirEnv'];

/** Throws, naming every problem, unless `host` satisfies directorHost ^1. */
export function validateHost(host) {
  if (!host || typeof host !== 'object') throw new Error('directorHost missing: no host was provided');
  const problems = [];
  const version = typeof host.version === 'string' ? host.version : '';
  const major = Number(/^(\d+)\.\d+\.\d+/.exec(version)?.[1]);
  if (major !== HOST_MAJOR) problems.push(`expected directorHost ^${HOST_MAJOR}, host declares ${version || 'no version'}`);
  for (const op of REQUIRED_OPS) {
    const value = host[op];
    if (op === 'config' ? (!value || typeof value !== 'object') : typeof value !== 'function') problems.push(`missing required op: ${op}`);
  }
  const config = host.config;
  const isText = value => typeof value === 'string' && value.length > 0;
  if (config && typeof config === 'object' && !Array.isArray(config)) {
    // Every required field must be a non-empty string - present is not enough.
    for (const key of REQUIRED_CONFIG.filter(k => k !== 'todo'))
      if (config[key] === undefined || config[key] === null || config[key] === '') problems.push(`missing config: ${key}`);
      else if (!isText(config[key])) problems.push(`config: ${key} must be a non-empty string, got ${JSON.stringify(config[key])}`);
    // The role table must be a readable file with the director's and the worker's
    // prompts next to it (refused here, not as an ENOENT at boot).
    if (isText(config.rolesFile)) {
      let table;
      try { table = JSON.parse(readFileSync(config.rolesFile, 'utf8')); }
      catch (error) { problems.push(`config: rolesFile ${config.rolesFile} is not a readable role table (${error.code ?? error.message})`); }
      const rootRole = ROOT_ROLES.includes(config.rootRole) ? config.rootRole : 'director';
      for (const role of [...new Set(['director', 'worker', rootRole])]) {
        const prompt = table?.[role]?.prompt;
        if (table && (typeof prompt !== 'string' || !existsSync(join(dirname(config.rolesFile), prompt))))
          problems.push(`config: rolesFile ${role} prompt ${prompt} is not next to ${config.rolesFile}`);
      }
    }
    const todo = config.todo;
    if (todo === undefined || todo === null) problems.push('missing config: todo');
    else if (typeof todo !== 'object' || Array.isArray(todo)) problems.push(`config: todo must be an object, got ${JSON.stringify(todo)}`);
    else {
      for (const key of REQUIRED_TODO)
        if (todo[key] === undefined || todo[key] === null || todo[key] === '') problems.push(`missing config: todo.${key}`);
        else if (!isText(todo[key])) problems.push(`config: todo.${key} must be a non-empty string, got ${JSON.stringify(todo[key])}`);
      // Optional, but typed: python defaults to python3 and cwd to the process's own
      // directory; anything else given must be a usable path string.
      for (const key of ['python', 'cwd'])
        if (todo[key] !== undefined && !isText(todo[key])) problems.push(`config: todo.${key} must be a non-empty string when given`);
    }
    if (config.maxActiveSubagents !== undefined && !(Number.isSafeInteger(config.maxActiveSubagents) && config.maxActiveSubagents > 0))
      problems.push('config: maxActiveSubagents must be a positive integer when given');
    if (config.reservedSlots !== undefined && !(Number.isSafeInteger(config.reservedSlots) && config.reservedSlots >= 1
      && config.reservedSlots < (config.maxActiveSubagents ?? 8)))
      problems.push('config: reservedSlots must be an integer from 1 to maxActiveSubagents - 1 when given (one slot stays reserved for resuming a worker)');
    // v1.2 (plugin step 12): the root session's role; the steward needs a steward entry above.
    if (config.rootRole !== undefined && !ROOT_ROLES.includes(config.rootRole))
      problems.push(`config: rootRole must be one of ${ROOT_ROLES.join(', ')} when given, got ${JSON.stringify(config.rootRole)}`);
    if (config.previousSessions !== undefined && !(Array.isArray(config.previousSessions) && config.previousSessions.every(isText)))
      problems.push('config: previousSessions must be a list of session ids when given');
    if (config.previousSessions?.length && !isText(config.sessionsRoot))
      problems.push('config: sessionsRoot is required with previousSessions');
    if (config.rotateBytes !== undefined && !(Number.isSafeInteger(config.rotateBytes) && config.rotateBytes > 0 && isText(config.sessionsRoot)))
      problems.push('config: rotateBytes must be a positive integer, with sessionsRoot, when given');
    for (const key of ['sessionEnv', 'projectId', 'permissionPreset', 'ownerLanguage', 'sessionsRoot'])
      if (config[key] !== undefined && !isText(config[key])) problems.push(`config: ${key} must be a non-empty string when given`);
    for (const key of ['startupErrorDetail', 'planKeysOptional'])
      if (config[key] !== undefined && typeof config[key] !== 'boolean') problems.push(`config: ${key} must be true or false when given`);
    // v1.2 (plugin step 11): the owner's memory; absent, no memory and no memory tools.
    const memory = config.memory;
    if (memory !== undefined) {
      if (!memory || typeof memory !== 'object' || Array.isArray(memory)) problems.push('config: memory must be an object when given');
      else {
        if (!isText(memory.userId)) problems.push('config: memory.userId must be a non-empty string');
        for (const key of ['root', 'backupRemote']) if (memory[key] !== undefined && !isText(memory[key])) problems.push(`config: memory.${key} must be a non-empty string when given`);
        const remote = memory.remote;
        if (remote !== undefined && (!remote || typeof remote !== 'object' || !isText(remote.url) || !isText(remote.name)))
          problems.push('config: memory.remote must be an object with url and name when given');
      }
    }
  } else if (config !== undefined && config !== null && typeof config !== 'function') {
    problems.push('config: must be an object');
  }
  // capabilities is required (host.d.ts): an array of the optional op names implemented.
  let declared = [];
  if (!Array.isArray(host.capabilities)) problems.push(`missing capabilities: an array of the optional ops this host implements (got ${host.capabilities === undefined ? 'none' : JSON.stringify(host.capabilities)})`);
  else if (host.capabilities.some(op => typeof op !== 'string')) problems.push('capabilities: every entry must be an op name string');
  else if (new Set(host.capabilities).size !== host.capabilities.length) {
    problems.push(`capabilities: duplicate entries (${[...new Set(host.capabilities.filter((op, i) => host.capabilities.indexOf(op) !== i))].join(', ')})`);
    // A repeated entry still declares its op names: without this the checks below
    // run against an empty list and blame the host for every optional op it does
    // implement.
    declared = [...new Set(host.capabilities)];
  } else declared = host.capabilities;
  for (const op of declared) {
    if (!OPTIONAL_OPS.includes(op)) problems.push(`unknown capability: ${op}`);
    else if (OBJECT_OPS[op] ? !OBJECT_OPS[op].every(name => typeof host[op]?.[name] === 'function')
      : op === 'texts' || op === 'labels' ? (!host[op] || typeof host[op] !== 'object') : typeof host[op] !== 'function')
      problems.push(`capability declared but not implemented: ${op}${OBJECT_OPS[op]?.length > 1 ? ` (${OBJECT_OPS[op].slice(0, -1).join(', ')} and ${OBJECT_OPS[op].at(-1)} must all be functions)` : ''}`);
  }
  // Step 24.2b: media.sendToOwner is optional (an owner turn's send_media); given, a function.
  if (declared.includes('media') && host.media && host.media.sendToOwner !== undefined && typeof host.media.sendToOwner !== 'function')
    problems.push('media.sendToOwner, when given, must be a function');
  if (Array.isArray(host.capabilities))
    for (const op of OPTIONAL_OPS) if (host[op] !== undefined && !declared.includes(op)) problems.push(`implemented but not declared: ${op}`);
  if (problems.length) throw new Error('directorHost refused: ' + problems.join('; '));
  return host;
}

/** Design-steward 3.8.1: why `tz` cannot be memory.timeZone (an IANA name, checked with
 *  Intl.DateTimeFormat), or undefined when it can; absent means UTC. A bad zone stops the
 *  memory module only (openMemory answers this as its error), never the host. */
export function memoryTimeZoneProblem(tz) {
  if (tz === undefined) return undefined;
  if (typeof tz !== 'string' || !tz) return `memory.timeZone must be an IANA time zone name, got ${JSON.stringify(tz)}`;
  try { new Intl.DateTimeFormat('en-US', { timeZone: tz }); return undefined; }
  catch (error) { return `memory.timeZone ${JSON.stringify(tz)} is not a time zone (${error.message})`; }
}

/** Design-steward 3.8.2: the two local embedding models memory.vector may name - their
 *  dimensions, and the prefixes a model wants in front of a query and of a stored entry. */
export const VECTOR_MODELS = Object.freeze({
  'bge-m3-q8_0': Object.freeze({ dims: 1024, query: '', passage: '' }),
  'multilingual-e5-small-q8_0': Object.freeze({ dims: 384, query: 'query: ', passage: 'passage: ' }),
});
const LOOPBACK = new Set(['127.0.0.1', 'localhost', '[::1]']);

/** Design-steward 3.8.2: why `memory.vector` cannot be used, or undefined when it can (or is
 *  absent: off). The url is loopback only, so the plugin's requests never leave the machine;
 *  the model is one of VECTOR_MODELS; it excludes memory.remote. Like the time zone, a bad
 *  vector stops the memory module only (openMemory answers this as its error). */
export function memoryVectorProblem(memory) {
  const v = memory?.vector;
  if (v === undefined) return undefined;
  if (!v || typeof v !== 'object' || Array.isArray(v)) return 'memory.vector must be an object with url and model';
  if (memory.remote !== undefined) return 'memory.remote and memory.vector are exclusive';
  let url;
  try { url = new URL(v.url); } catch { url = undefined; }
  if (!url || url.protocol !== 'http:' || !LOOPBACK.has(url.hostname) || url.username || url.password || url.search || url.hash)
    return `memory.vector.url must be http://127.0.0.1, http://localhost or http://[::1] (with a port), got ${JSON.stringify(v.url)}`;
  if (typeof v.model !== 'string' || !Object.hasOwn(VECTOR_MODELS, v.model))
    return `memory.vector.model must be one of ${Object.keys(VECTOR_MODELS).join(', ')}, got ${JSON.stringify(v.model)}`;
  if (v.timeoutMs !== undefined && !(Number.isSafeInteger(v.timeoutMs) && v.timeoutMs > 0))
    return 'memory.vector.timeoutMs must be a positive integer of milliseconds when given';
  return undefined;
}

/** What an absent optional operation means. */
export const optionalDefaults = Object.freeze({
  progress: () => {},                  // status reports are dropped (the runtime still logs)
  workState: async () => 'unknown',    // no work item is known to have settled
  heldWork: async () => [],            // the director holds no external locks
  remainingWork: async () => undefined, // no project work backlog tracked for dormancy
  openIssues: async () => undefined,   // no issue tracker: idle_dormant names no open issues
  standingRules: async () => undefined, // no notebook of rules: nothing is named to review
  roles: table => table,               // the table as loaded (a host's roles() must return its table synchronously)
  install: async () => {},             // no host-scoped tools or sections of its own
  setup: async () => {},               // no director-scope tools, sections or hooks of its own
  attention: undefined,                // no question channel: ask_owner / close_question refuse
  memory: undefined,                   // no owner-message check: memory_forget refuses (the owner can still forget)
  portfolio: undefined,                // no cross-project view: the portfolio tools are not registered
  handoff: undefined,                  // no handoff channel: handoff is not registered
  proposals: undefined,                // no proposals: propose / withdraw_proposal are not registered
  channels: undefined,                 // no owner chat channels: the ownerChannels service is not provided
  groups: undefined,                   // no family group: no group path, no family memory tools
  catalog: undefined,                  // no host catalog: a catalog role (the steward) finds no further tools
  media: undefined,                    // no media library: no storeMedia, no media_call / send_media
});

/** Whether a work state means nothing of that work may run again. */
export const isSettled = state => SETTLED_WORK_STATES.has(state);
