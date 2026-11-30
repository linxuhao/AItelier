/** The director's standing rules (host.d.ts standingRules) from a /context answer: each
 *  notebook's rules in its snapshot order (created_at, entry_id: oldest first), the address
 *  rebuilt from address_prefix, and rules_chars exactly as /context counted it (one source:
 *  core/state_driver_index.snapshot_notebook). A notebook without rules_chars counts 0. */
export function standingRulesOf(snapshot) {
  return { notebooks: [['project', snapshot?.project_note], ['private', snapshot?.private_note]]
    .filter(([, book]) => Array.isArray(book?.rules))
    .map(([scope, book]) => ({ scope, rules_chars: Number.isInteger(book.rules_chars) ? book.rules_chars : 0,
      rules: book.rules.map(rule => ({ address: book.address_prefix + rule.id, line: rule.line })) })) };
}
