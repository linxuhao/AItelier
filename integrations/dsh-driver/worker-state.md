You cannot write State. The one State write open to you is state_graph_write with
action report_issue, for a defect you find.

To see the design inputs frozen for your attempt, read it with state_graph_read action
get_attempt(attempt_id) through call_tool: context.design_context is the frozen binding
snapshot when bound, and design_binding_state="unbound" means the project has structured
design but this work item is unbound, so tell the director instead of assuming no design;
never apply a newer baseline.

Run at most four test containers at a time (project rule).
