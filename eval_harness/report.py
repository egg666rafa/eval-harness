"""Human-readable projection; JSON rows and receipts remain authoritative."""
def write_report(root, r):
    repeat = r['unified_repeats']
    unified = r['unified_score']
    observed = r['repeats']
    lines = [
        '# EvalHarness round 1', '', f"Verdict: **{r['verdict']}** (evaluation acceptance, not an ability threshold).", '',
        f"- Primary operations: {r['tasks']} tasks; concurrency {r['concurrency']}; {r['elapsed_seconds']:.1f} s; {r['throughput_tasks_per_minute']:.2f} tasks/min; valid scoring rate {r['valid_score_rate']:.1%}.",
        f"- Unified score (service excluded): {unified['passed']}/{unified['valid']} scored; {unified['scheduled']} scheduled. Unscored rows remain null.",
        f"- Official reported model: `{r['provider_model_reported']}`; `thinking.enabled`, `reasoning_effort=low`, SSE.",
        f"- Primary usage: {r['primary_usage_known_requests']}/{r['primary_model_requests']} requests known; mean known tokens per scheduled task: {r['avg_known_tokens_per_scheduled_task']}.",
        f"- Window-rate USD/task (primary, estimate): {r['avg_window_cost_per_scheduled_task_usd']}; total known USD at posted rate incl. probe and repeats: {r['total_known_window_cost_usd']:.6f}; peak-rate estimate {r['total_known_peak_cost_usd']:.6f}; unresolved costs for {r['total_unknown_charge_requests']} requests. No invoice.",
        f"- Repeats: {observed['usable_pairs']}/{observed['planned_pairs']} valid pairs across both lanes. Unified: {repeat['usable_pairs']}/{len(repeat['pairs'])}; Pass@2={repeat['pass_at_2']}; Pass^2={repeat['pass_all_2']}; disagreement={repeat['paired_disagreement']}; |observed Δ|={repeat['observed_abs_mean_delta']}. No certified population noise band.",
        f"- Residue by kind: primary {r['primary_residual']}; repeats {r['repeat_residual']}; direct SCB subprocess scope {r['all_docker_residual']}.",
        '', '| Operational outcome (all primary trials) | Count |', '|---|---:|',
        *[f'| {k} | {count} |' for k, count in r['disposition'].items()], '',
        '## Live service (separate, excluded from unified score and noise figures)', '',
        *[f"- {x['case']}: primary {x['primary']} ({x['primary_score']}), repeat {x['repeat']} ({x['repeat_score']})." for x in r['service_repeats']], '',
        'Raw receipts: `official-primary.json`, `official-repeat.json`, `usage.json`, `parity.json`, and `live-manifest.json`.',
    ]
    (root / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
