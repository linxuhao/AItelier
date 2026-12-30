/** Model-free provider used only by runtime.smoke.test.mjs. */
import { createRequire } from 'node:module';
const require = createRequire(process.env.AITELIER_DSH_ENTRY);
const { LlmAdapter, LlmError, CONTEXT_WINDOW_EXCEEDED_CODE } = await import(require.resolve('@deepseek-ai/dsh-llm'));
export const name = 'fixture-provider';
export const inject = ['llm', 'tools'];
export function apply(ctx) {
  let rootCalls = 0, pressure = false, triggered = false, childMessaged = false, childShell = false, childWork = 0, childDiscovery = 0;
  const host = process.env.AITELIER_DSH_EXECUTION === 'host';
  let overflowed = false;
  class FixtureAdapter extends LlmAdapter {
    // DSH 0.4 budgets the summarization input and output in the model window.
    // Leave room for the tool schemas and the persisted history a resumed boot
    // summarizes, then report usage above the 80% threshold only on the
    // padded-history step.
    async resolveModel(provider, model) { return { provider, id: model, name: model, context: { contextWindow: 128000 }, defaultMaxTokens: 1024 }; }
    async *stream(options) {
      const text = JSON.stringify(options.messages);
      const last = JSON.stringify(options.messages.at(-1));
      // A compaction request: DSH 0.3.0 marks it purpose 'compaction' (its prompt: CONTEXT CHECKPOINT COMPACTION).
      const summary = options.purpose === 'compaction' || /compaction engine|structured checkpoint|Condense the conversation|CONTEXT CHECKPOINT COMPACTION/i.test(last);
      const child = options.messages.some(m => m.role === 'user' && JSON.stringify(m.content).includes('CHILD_TASK_MARKER'));
      await fetch(process.env.AITELIER_URL + '/test/request', { method: 'POST', body: JSON.stringify({ options, summary, child, host }) });
      if (!summary && !child && options.tools?.length && rootCalls >= (host ? 6 : 5) && !overflowed) {
        overflowed = true;
        await fetch(process.env.AITELIER_URL + '/test/overflow', { method: 'POST' });
        throw new LlmError('fixture context window exceeded', CONTEXT_WINDOW_EXCEEDED_CODE);
      }
      let block;
      if (summary) block = { type: 'text', text: 'Checkpoint: continue the authorized task; earlier details can be searched.' };
      else if (child && childDiscovery < 2) {
        block = childDiscovery++ === 0
          ? {type:'tool-call',id:'fixture-child-search',name:'search_tools',arguments:JSON.stringify({query:'list_pipelines',limit:1})}
          : {type:'tool-call',id:'fixture-child-pipeline',name:'call_tool',arguments:JSON.stringify({name:'mcp__aitelier__list_pipelines',arguments:{}})};
      }
      else if (child && !childMessaged) {
        childMessaged = true;
        block = { type: 'tool-call', id: 'fixture-child-message', name: 'send_message', arguments: JSON.stringify({ agent: process.env.AITELIER_DSH_SESSION, message: 'CHILD_MESSAGE_MARKER' }) };
      }
      else if (child && !childShell) {
        childShell = true;
        const outside = process.env.AITELIER_TEST_OUTSIDE_CWD;
        const git = host ? `git init -q --bare '${outside}/origin.git' && git init -q '${outside}/worker' && cd '${outside}/worker' && git config user.name fixture && git config user.email fixture@example.invalid && printf host > child.txt && git add child.txt && git commit -q -m child && git remote add origin '${outside}/origin.git' && git push -q origin HEAD:refs/heads/main && git fetch -q origin main && git merge --ff-only FETCH_HEAD && git rev-parse HEAD > '${outside}/host-git-proof.txt'` : `git init -q . && git add worker-proof.txt && git -c user.name=fixture -c user.email=fixture@example.invalid commit -q -m 'native workspace fixture' && git rev-parse HEAD > commit-proof.txt`;
        block = { type: 'tool-call', id: 'fixture-child-shell', name: 'bash', arguments: JSON.stringify({ description: 'Verify inherited workspace and owned checkout writes', command: `if printf allowed > '${outside}/outside-probe.txt'; then printf OUTSIDE_WRITE_ALLOWED; else printf OUTSIDE_WRITE_DENIED; fi; printf 'WORKER_SHELL_OK' > worker-proof.txt; cat worker-proof.txt; ${git}`, run_in_background: false }) };
      }
      else if (child && !host && childWork < 4) {
        const steps = [['open', {}], ['write', {path:'child.txt',content:'native child',create:true}],
          ['bash', {command:'python3 -m pytest -q test_child.py'}], ['deliver', {commit_message:'native child change'}]];
        const [action, args] = steps[childWork++];
        // project_work is registered but not in a worker's tool list: reached through call_tool.
        block = { type:'tool-call', id:'fixture-child-work-' + action, name:'call_tool',
          arguments:JSON.stringify({name:'project_work',arguments:{attempt_id:'attempt-fixture',fence:1,action,arguments:args}}) };
      }
      else if (child) {
        await fetch(process.env.AITELIER_URL + '/test/parent-waiting');
        block = { type: 'text', text: 'Native child completed.' };
      }
      else if (!options.tools?.length) block = { type: 'text', text: 'Fixture session' };
      else {
        const rawCall = rootCalls++;
        const call = host ? rawCall - 1 : rawCall;
        if (host && rawCall === 0) block = {type:'tool-call',id:'fixture-root-host-shell',name:'bash',arguments:JSON.stringify({description:'Verify migrated root host access',command:`printf ROOT_HOST_OK > '${process.env.AITELIER_TEST_OUTSIDE_CWD}/root-host-proof.txt'` + (process.env.AITELIER_TEST_DOCKER ? ` && docker version --format '{{.Server.Version}}' > '${process.env.AITELIER_TEST_OUTSIDE_CWD}/docker-proof.txt'` : ''),run_in_background:false})};
        else if (call === 0) block = {type:'tool-call',id:'fixture-root-search',name:'search_tools',arguments:JSON.stringify({query:'list_pipelines',limit:1})};
        else if (call === 1) block = { type: 'tool-call', id: 'fixture-pipelines', name: 'call_tool', arguments: JSON.stringify({name:'mcp__aitelier__list_pipelines',arguments:{}}) };
        else if (call === 2) block = { type: 'tool-call', id: 'fixture-spawn', name: 'subagent', arguments: JSON.stringify({ description: 'smoke child', prompt: 'CHILD_TASK_MARKER', cwd: process.env.AITELIER_TEST_CHILD_CWD }) };
        else if (call === 3) { pressure = true; block = { type: 'text', text: 'HISTORY_BEFORE_COMPACT_ANCHOR ' + 'earlier context '.repeat(14000) }; }
        else if (call === 4) block = { type: 'tool-call', id: 'fixture-grep', name: 'grep_chat_history', arguments: JSON.stringify({ pattern: 'goal_round' }) };
        else block = { type: 'text', text: 'Director idle; runtime owns notifications.' };
      }
      yield { type: 'block-start', index: 0, blockType: block.type };
      if (block.type === 'text') yield { type: 'text-delta', index: 0, text: block.text };
      else yield { type: 'tool-call-delta', index: 0, id: block.id, name: block.name, argumentsDelta: block.arguments };
      yield { type: 'block-end', index: 0, block };
      yield { type: 'usage', usage: { inputTokens: 100, outputTokens: block.type === 'text' && block.text.length > 10000 ? 110000 : 20 } };
      yield { type: 'finish', reason: { kind: block.type === 'text' ? 'stop' : 'tool-calls' } };
    }
  }
  ctx.llm.registerAdapter(['fixture'], new FixtureAdapter());
  // What each caller has REGISTERED (not merely presented): the test asserts it per
  // mode against an expected list, so a lost MCP handshake or plugin cannot hide.
  ctx.on('system-prompt/assemble', async (_assembly, context, next) => {
    const assembly = await next();
    const caller = context?.agent ?? context?.scope;
    if (caller?.session?.id) void fetch(process.env.AITELIER_URL + '/test/registered', { method: 'POST', body: JSON.stringify({
      session: caller.session.id, root: caller.session.id === process.env.AITELIER_DSH_SESSION, host,
      names: (caller[Symbol.for('dsh-director.tools.all')]?.() ?? ctx.tools.getAll(caller)).map(t => t.name).sort() }) }).catch(() => {});
    return assembly;
  });
  ctx.on('tools/result', (exec, result) => {
    if (exec.name === 'mcp__aitelier__list_pipelines') void fetch(process.env.AITELIER_URL + '/test/dispatch', {
      method:'POST',body:JSON.stringify({session_id:exec.agent.session.id,call_id:exec.callId,root_call_id:exec.rootCallId,nested:!!exec.parent,isError:result.isError}),
    });
  });
  ctx.on('agent/status', ({ agent, status }) => {
    if (agent.session.id === process.env.AITELIER_DSH_SESSION && status === 'idle' && pressure && !triggered) {
      triggered = true;
      void fetch(process.env.AITELIER_URL + '/test/change', { method: 'POST' });
    }
  });
  ctx.on('session/event', (session, event) => {
    if ((session.id === process.env.AITELIER_DSH_SESSION || event.data?.message?.toolCallId === 'fixture-child-shell') && ['compaction/end', 'surface/replace', 'tool/result', 'user/message', 'goal/change', 'system/message'].includes(event.type)) {
      void fetch(process.env.AITELIER_URL + '/test/event', { method: 'POST', body: JSON.stringify(event) });
    }
  });
}
