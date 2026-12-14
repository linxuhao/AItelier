/** DSH 0.3.0 dropped the `subagent` tool's `cwd` parameter, which directors use on
 *  about half their delegations (measured 2026-12-14: 1252 of 2035 calls) to start a
 *  child in its worktree. The subagents service still takes `cwd` on a start request
 *  and resolves it against the parent's directory as before, so the tool shown to a
 *  session gets the parameter back and its value rides to that start request. When the
 *  pinned DSH's tool already has `cwd`, the tool is returned unchanged. */
import { AsyncLocalStorage } from 'node:async_hooks';

const CWD = { type: 'string', description: 'Initial child working directory. Relative paths use your current directory; omitted inherits it. Later directory changes in either agent are independent.' };

export function installSubagentCwd(ctx, { toolName = 'subagent' } = {}) {
  const requested = new AsyncLocalStorage();
  let patched;
  // The start request is made inside the tool's own execute; the cwd the call asked
  // for is read there, from this call's async context only.
  const patch = () => {
    const service = ctx.get('subagents');
    if (!service || patched === service) return;
    const start = service.startActivation;
    service.startActivation = function (spec, ...rest) {
      const cwd = requested.getStore();
      return start.call(this, cwd === undefined || spec?.cwd !== undefined ? spec : { ...spec, cwd }, ...rest);
    };
    patched = service;
  };
  const wrapped = new WeakMap();
  return tool => {
    if (tool?.name !== toolName || tool.parameters?.properties?.cwd) return tool;
    let shown = wrapped.get(tool);
    if (!shown) {
      const strip = args => { const { cwd, ...rest } = args ?? {}; return { cwd, rest }; };
      shown = { ...tool,
        parameters: { ...tool.parameters, properties: { cwd: CWD, ...tool.parameters.properties } },
        async execute(args, exec) {
          const { cwd, rest } = strip(args);
          if (cwd !== undefined && typeof cwd !== 'string') throw new TypeError('subagent: cwd must be a string');
          patch();
          return requested.run(cwd, () => tool.execute(rest, exec));
        },
        ...(tool.presentCall ? { presentCall: args => tool.presentCall(strip(args).rest) } : {}),
        ...(tool.presentResult ? { presentResult: (args, ...more) => tool.presentResult(strip(args).rest, ...more) } : {}) };
      wrapped.set(tool, shown);
    }
    return shown;
  };
}
