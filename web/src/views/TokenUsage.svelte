<script lang="ts">
  import type { TokenUsage } from '../lib/api';
  import { formatTokens } from '../lib/format';
  import { t } from '../lib/i18n.svelte';
  // Tokens the platform's own model calls used, under the quota in the app bar and on the
  // steward's tab. The averages cover finished days and months only (core/token_usage.py).
  let { tokens }: { tokens: TokenUsage } = $props();
  const rows = $derived([
    {id: 'today', label: t('usage.today'), figures: tokens.today},
    {id: 'month', label: t('steward.usageWindow.monthly'), figures: tokens.month},
    {id: 'daily', label: t('usage.dailyAvg'), figures: tokens.daily_avg},
    {id: 'monthly', label: t('usage.monthlyAvg'), figures: tokens.monthly_avg},
  ]);
  const percent = (ratio: number | null | undefined) => ratio == null ? '—' : (ratio * 100).toFixed(1) + '%';
</script>

<div class="tokens">
  <div class="grid" role="table" aria-label={t('usage.tokens')}>
    <div class="row" role="row">
      <span class="title" role="columnheader">{t('usage.tokens')}</span>
      <span class="head" role="columnheader">{t('usage.input')}</span>
      <span class="head" role="columnheader">{t('usage.output')}</span>
      <span class="head" role="columnheader">{t('usage.cacheRatio')}</span>
    </div>
    {#each rows as r (r.id)}
      <div class="row" role="row" data-row={r.id}>
        <span role="rowheader">{r.label}</span>
        <span class="n" role="cell">{r.figures ? formatTokens(r.figures.input) : '—'}</span>
        <span class="n" role="cell">{r.figures ? formatTokens(r.figures.output) : '—'}</span>
        <span class="n" role="cell">{percent(r.figures?.cache_ratio)}</span>
      </div>
    {/each}
  </div>
  <small>{t('usage.averageNote').replace('{days}', String(tokens.days)).replace('{months}', String(tokens.months))}</small>
</div>

<style>
  .tokens{margin:.6rem 0;padding-top:.6rem;border-top:1px solid var(--pico-muted-border-color,#ddd);}
  .grid{display:grid;grid-template-columns:auto repeat(3,auto);justify-content:start;gap:.25rem 1.4rem;}
  .row{display:contents;}
  .title{font-weight:700;}
  .head,.n{text-align:right;white-space:nowrap;}
  .n{font-variant-numeric:tabular-nums;}
  .head,small{color:var(--pico-muted-color,#888);}
  .head{font-size:.92em;}
  small{display:block;margin-top:.35rem;font-size:.9em;line-height:1.45;width:0;min-width:100%;}
</style>
