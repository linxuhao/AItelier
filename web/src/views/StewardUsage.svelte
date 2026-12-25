<script lang="ts">
  import { onMount } from 'svelte';
  import { getUsageStatus, type UsageProvider, type UsageSnapshot } from '../lib/api';
  import { formatFullTime, formatMessageTime } from '../lib/format';
  import { accountQuota, balanceText, combinedQuota, isLow, leftText, windowLeft } from '../lib/quota';
  import { langStore } from '../stores/i18n';
  import { t } from '../lib/i18n.svelte';
  import TokenUsage from './TokenUsage.svelte';
  // Provider quota (design usage-status r3 section 11): the same combined number as the app
  // bar's badge, then one row per account the backend recognised with one column per window,
  // so accounts compare down a column. Everything says what is LEFT. Unqueried entries share
  // one line. The backend polls the providers every 5 minutes; this reads its snapshot every
  // 60 s, which never makes a provider request. There is no "refresh now".
  let snap = $state<UsageSnapshot | null>(null);
  let error = $state('');
  let alive = true;
  async function load() {
    try {
      const answer = await getUsageStatus();
      if (!alive) return;
      snap = answer; error = '';
    } catch (e) {
      if (alive) error = String(e instanceof Error ? e.message : e);
    }
  }
  onMount(() => {
    alive = true;
    void load();
    const timer = setInterval(() => void load(), 60_000);
    return () => { alive = false; clearInterval(timer); };
  });
  const COLUMN: Record<string, number> = {'5h': 1, weekly: 2, monthly: 3};
  const accounts = $derived((snap?.providers ?? []).filter(p => p.status !== 'not_queried'));
  const unqueried = $derived((snap?.providers ?? []).filter(p => p.status === 'not_queried').map(p => p.id));
  const quota = $derived(combinedQuota(snap?.providers ?? []));
  function windowName(name: string): string {
    const key = 'steward.usageWindow.' + name;
    return t(key) === key ? name : t(key);
  }
  function reason(p: UsageProvider): string {
    if (p.status === 'no_key') return t('steward.usageNoKey');
    if (p.status === 'config_mismatch') return t('steward.usageConfigMismatch');
    const key = 'steward.usageReason.' + (p.reason ?? '');
    return t('steward.usageFailed').replace('{reason}', t(key) === key ? (p.reason ?? '?') : t(key));
  }
</script>

<section class="steward-usage">
  {#if error}<p class="error">{error}</p>{/if}
  {#if snap}
    {#if quota.left !== null}
      <div class="total">
        <strong class:low={isLow(quota.left)}>{Math.round(quota.left)}%</strong>
        <div><span>{t('appbar.quota')}</span><small>{t('appbar.quotaNote').replace('{n}', String(quota.known))}</small></div>
      </div>
    {/if}
    {#each accounts as p (p.id)}
      <article class="account" class:spent={accountQuota(p).left === 0}>
        <div class="name"><strong>{p.label}</strong>
          {#if p.windows.length}{#each p.balances as b, i (i)}<small>{t('steward.usageBalance')} {balanceText(b)}</small>{/each}{/if}
        </div>
        {#if p.status !== 'ok'}
          <p class="error wide">{reason(p)}</p>
        {:else if !p.windows.length}
          <p class="wide">{t('steward.usageBalance')} {p.balances.map(balanceText).join(' · ') || t('steward.usageUnknown')}
            {#if p.available !== null}<small class:low={!p.available}>{t(p.available ? 'steward.usageAvailable' : 'steward.usageNotAvailable')}</small>{/if}</p>
        {:else}
          {#each p.windows as w (w.name)}
            {@const left = windowLeft(w)}
            <div class="window" class:low={isLow(left)} style:--col={COLUMN[w.name]}>
              <div class="head"><span>{windowName(w.name)}</span><span class="left">{leftText(left)}</span></div>
              <div class="bar" class:unknown={left === null}><b style:width={`${left ?? 0}%`}></b></div>
              {#if w.resets_at}<time datetime={w.resets_at} title={formatFullTime(w.resets_at, $langStore) || undefined}>{t('steward.usageResets').replace('{when}', formatMessageTime(w.resets_at, $langStore))}</time>{/if}
            </div>
          {/each}
        {/if}
      </article>
    {/each}
    {#if snap.tokens}<TokenUsage tokens={snap.tokens} />{/if}
    {#if unqueried.length}<p class="muted">{t('steward.usageNotQueried').replace('{list}', unqueried.join(', '))}</p>{/if}
    <p class="muted">{snap.checked_at
      ? t('steward.usageCheckedAt').replace('{when}', formatMessageTime(snap.checked_at, $langStore))
      : t('steward.usageNotChecked')}</p>
  {:else if !error}<p class="muted">{t('steward.usageNotChecked')}</p>{/if}
</section>

<style>
  .steward-usage{--ok:#2a9d5c;--low:#d03b3b;container-type:inline-size;font-size:13px;}
  p{margin:0;font-size:inherit;}
  small,time,.muted{color:var(--pico-muted-color);font-size:11px;line-height:1.4;}
  .muted{margin-top:8px;}
  .total{display:flex;align-items:center;gap:14px;margin:0 0 12px;}
  .total > strong{font-size:30px;line-height:1;font-variant-numeric:tabular-nums;}
  .total small{display:block;}
  .account{display:grid;grid-template-columns:minmax(6.5em,9em) repeat(3,minmax(0,1fr));gap:4px 20px;align-items:start;
    margin:0;padding:10px 0;background:none;border:0;border-top:1px solid var(--pico-muted-border-color);border-radius:0;box-shadow:none;}
  .name small{display:block;}
  .wide{grid-column:2 / -1;}
  .window{grid-row:1;grid-column:calc(var(--col) + 1);min-width:0;}
  .head{display:flex;justify-content:space-between;gap:6px;white-space:nowrap;}
  .head span:first-child{color:var(--pico-muted-color);}
  .left{font-variant-numeric:tabular-nums;}
  .bar{height:6px;margin:4px 0 3px;border-radius:3px;overflow:hidden;background:rgba(128,128,128,.25);}
  .bar.unknown{background:none;border:1px dashed rgba(128,128,128,.8);}
  .bar b{display:block;height:100%;border-radius:3px;background:var(--ok);}
  .window.low .left{font-weight:700;}
  .window.low .bar{background:color-mix(in srgb,var(--low) 35%,transparent);}
  .window.low .bar b{background:var(--low);}
  /* One used-up window stops the account, so what its other windows have left is moot. */
  .account.spent .window:not(.low){opacity:.45;}
  time{display:block;}
  .total strong.low,small.low,.error{color:var(--pico-del-color,#c62828);}
  @container (max-width:560px){
    .account{grid-template-columns:repeat(3,minmax(0,1fr));gap:6px 12px;}
    .name,.wide{grid-column:1 / -1;}
    .name{display:flex;align-items:baseline;gap:8px;}
    .window{grid-row:2;grid-column:var(--col);}
  }
</style>
