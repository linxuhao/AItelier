<script lang="ts">
  import { onMount } from 'svelte';
  import { getUsageStatus, type UsageProvider, type UsageSnapshot } from '../lib/api';
  import { formatMessageTime } from '../lib/format';
  import { combinedQuota } from '../lib/quota';
  import { langStore } from '../stores/i18n';
  import { t } from '../lib/i18n.svelte';
  // One cell per account, its fill = what is left; the number is their average. Cells get
  // thinner as accounts are added and past MAX_CELLS become one bar, so the badge never grows.
  const LOW = 20;         // left; the backend's alert line is 80% used
  const MAX_CELLS = 20;
  let snap = $state<UsageSnapshot | null>(null);
  let open = $state(false);
  let root = $state<HTMLElement | null>(null);
  onMount(() => {
    let alive = true;
    // The backend's snapshot, never a provider request. A failed read keeps the last one.
    const load = () => getUsageStatus().then(s => { if (alive) snap = s; }).catch(() => {});
    void load();
    const timer = setInterval(load, 60_000);
    return () => { alive = false; clearInterval(timer); };
  });
  const quota = $derived(combinedQuota(snap?.providers ?? []));
  const low = (left: number | null) => left !== null && left <= LOW;
  const leftText = (left: number | null) =>
    left === null ? t('steward.usageUnknown') : t('appbar.quotaLeft').replace('{pct}', String(Math.round(left)));
  const SYMBOL: Record<string, string> = {USD: '$', CNY: '¥', EUR: '€'};
  const money = (p: UsageProvider) => p.balances
    .map(b => b.total === null ? t('steward.usageUnknown') : (SYMBOL[b.currency] ?? b.currency + ' ') + b.total).join(' · ');
</script>

<svelte:window
  onclick={(e) => { if (open && !root?.contains(e.target as Node)) open = false; }}
  onkeydown={(e) => { if (e.key === 'Escape') open = false; }} />

{#if quota.accounts.length}
  <span class="quota" bind:this={root}>
    <button type="button" class="badge" aria-expanded={open} onclick={() => (open = !open)}
            title={t('appbar.quota')} aria-label={`${t('appbar.quota')}: ${leftText(quota.left)}`}>
      <span class="cells" aria-hidden="true">
        {#if quota.accounts.length <= MAX_CELLS}
          {#each quota.accounts as a (a.id)}
            <i class="cell" class:low={low(a.left)} class:unknown={a.left === null}><b style:height={`${a.left ?? 0}%`}></b></i>
          {/each}
        {:else}
          <i class="cell one" class:low={low(quota.left)}><b style:width={`${quota.left ?? 0}%`}></b></i>
        {/if}
      </span>
      <span class="pct">{quota.left === null ? '?' : Math.round(quota.left) + '%'}</span>
    </button>
    {#if open}
      <div class="panel">
        <strong>{t('appbar.quota')} · {quota.left === null ? '?' : Math.round(quota.left) + '%'}</strong>
        <div class="rows">
          {#each quota.accounts as a (a.id)}
            <div class="row" class:low={low(a.left)}>
              <span class="name">{a.label}</span>
              <span class="bar"><b style:width={`${a.left ?? 0}%`}></b></span>
              <span class="left">{leftText(a.left)}</span>
              <span class="when">{a.window
                ? t('steward.usageWindow.' + a.window.name) + (a.window.resets_at
                  ? ' · ' + t('steward.usageResets').replace('{when}', formatMessageTime(a.window.resets_at, $langStore)) : '')
                : ''}</span>
            </div>
          {/each}
          {#each quota.payg as p (p.id)}
            <div class="row"><span class="name">{p.label}</span><span class="money">{t('steward.usageBalance')} {money(p)}{p.available === false ? ' · ' + t('steward.usageNotAvailable') : ''}</span></div>
          {/each}
        </div>
        <small>{t('appbar.quotaNote').replace('{n}', String(quota.known))}
          {snap?.checked_at ? t('steward.usageCheckedAt').replace('{when}', formatMessageTime(snap.checked_at, $langStore)) : ''}</small>
      </div>
    {/if}
  </span>
{/if}

<style>
  .quota{--ok:#2a9d5c;--low:#d03b3b;position:relative;display:inline-block;vertical-align:middle;margin-left:.35rem;font-weight:400;}
  .badge{display:inline-flex;align-items:center;vertical-align:middle;gap:.4rem;width:auto;margin:0;padding:.05rem .5rem;font-size:.75rem;line-height:1.2;
    color:inherit;background:none;border:1px solid var(--pico-muted-border-color,#ddd);border-radius:999px;cursor:pointer;}
  .badge:hover,.badge[aria-expanded="true"]{background:var(--pico-secondary-focus,rgba(128,128,128,.12));}
  .pct{font-variant-numeric:tabular-nums;font-weight:600;}
  .cells{display:inline-flex;gap:2px;height:13px;}
  .cell{position:relative;width:6px;border-radius:1.5px;overflow:hidden;background:rgba(128,128,128,.28);}
  .cell b{position:absolute;left:0;bottom:0;width:100%;background:var(--ok);}
  .cells:has(.cell:nth-child(9)){gap:1px;}
  .cells:has(.cell:nth-child(9)) .cell{width:3px;border-radius:1px;}
  .cell.low{background:color-mix(in srgb,var(--low) 35%,transparent);}
  .cell.low b{background:var(--low);}
  .cell.unknown{background:none;border:1px dashed rgba(128,128,128,.8);}
  .cell.one{width:48px;height:7px;align-self:center;border-radius:4px;}
  .cell.one b{height:100%;}
  .panel{position:absolute;top:calc(100% + .5rem);left:0;z-index:10;width:max-content;max-width:min(30rem,92vw);padding:.7rem .85rem;
    font-size:.8rem;background:var(--pico-card-background-color,#fff);border:1px solid var(--pico-muted-border-color,#ddd);
    border-radius:.5rem;box-shadow:0 6px 24px rgba(0,0,0,.18);}
  .rows{display:grid;grid-template-columns:auto 5rem auto auto;gap:.3rem .7rem;align-items:center;margin:.5rem 0;max-height:50vh;overflow-y:auto;}
  .row{display:contents;}
  .bar{height:6px;border-radius:3px;overflow:hidden;background:rgba(128,128,128,.28);}
  .bar b{display:block;height:100%;background:var(--ok);border-radius:3px;}
  .row.low .bar{background:color-mix(in srgb,var(--low) 35%,transparent);}
  .row.low .bar b{background:var(--low);}
  .left{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;}
  .row.low .left{font-weight:700;}
  .name{white-space:nowrap;}
  .when,small{color:var(--pico-muted-color,#888);}
  .when{font-size:.72rem;}
  .money{grid-column:2 / -1;}
  small{display:block;line-height:1.45;width:0;min-width:100%;}
  @media (max-width:640px){
    .panel{position:fixed;top:calc(var(--ait-appbar-height) + .3rem);left:.5rem;right:.5rem;width:auto;max-width:none;}
    .rows{grid-template-columns:auto 3.5rem auto 1fr;gap:.35rem .5rem;}
  }
</style>
