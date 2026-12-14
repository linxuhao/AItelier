<script lang="ts">
  import { onMount } from 'svelte';
  import { getUsageStatus, type UsageProvider, type UsageSnapshot, type UsageWindow } from '../lib/api';
  import { formatFullTime, formatMessageTime } from '../lib/format';
  import { langStore } from '../stores/i18n';
  import { t } from '../lib/i18n.svelte';
  // Provider quota (design usage-status r3 section 11): one card per account the backend
  // recognised, from the snapshot's structured fields; the unqueried entries share one line;
  // the summary is the backend's Chinese sentence (on purpose: one rule set, in the backend).
  // The backend polls the providers every 5 minutes; this reads its snapshot every 60 s,
  // which never makes a provider request. There is no "refresh now".
  const HIGH = 80;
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
  const cards = $derived((snap?.providers ?? []).filter(p => p.status !== 'not_queried'));
  const unqueried = $derived((snap?.providers ?? []).filter(p => p.status === 'not_queried').map(p => p.id));
  function windowName(w: UsageWindow): string {
    const key = 'steward.usageWindow.' + w.name;
    return t(key) === key ? w.name : t(key);
  }
  function reason(p: UsageProvider): string {
    if (p.status === 'no_key') return t('steward.usageNoKey');
    if (p.status === 'config_mismatch') return t('steward.usageConfigMismatch');
    const key = 'steward.usageReason.' + (p.reason ?? '');
    return t('steward.usageFailed').replace('{reason}', t(key) === key ? (p.reason ?? '?') : t(key));
  }
  const SYMBOL: Record<string, string> = {USD: '$', CNY: '¥', EUR: '€'};
  function money(currency: string, amount: string | null): string {
    if (amount === null) return t('steward.usageUnknown');
    return SYMBOL[currency] ? SYMBOL[currency] + amount : amount + ' ' + currency;
  }
</script>

<section class="steward-usage">
  <p class="intro">{t('steward.usageIntro')}</p>
  {#if error}<p class="error">{error}</p>{/if}
  {#if snap}
    {#each cards as p (p.id)}
      <article class="card">
        <header><strong>{p.label}</strong>
          {#if p.status === 'ok' && p.available === true}<span class="mark">{t('steward.usageAvailable')}</span>
          {:else if p.status === 'ok' && p.available === false}<span class="mark off">{t('steward.usageNotAvailable')}</span>{/if}
        </header>
        {#if p.status !== 'ok'}
          <p class="error">{reason(p)}</p>
        {:else}
          {#each p.windows as w (w.name)}
            {@const pct = w.used_percent}
            <div class="window" class:high={pct !== null && pct >= HIGH}>
              <span class="name">{windowName(w)}</span>
              <progress value={pct === null ? undefined : Math.min(pct, 100)} max="100"></progress>
              <span class="pct">{pct === null ? t('steward.usageUnknown') : pct + '%'}</span>
              {#if w.resets_at}<time class="at" datetime={w.resets_at} title={formatFullTime(w.resets_at, $langStore) || undefined}>{t('steward.usageResets').replace('{when}', formatMessageTime(w.resets_at, $langStore))}</time>{/if}
            </div>
          {/each}
          {#each p.balances as b, i (i)}
            <p class="balance">{t('steward.usageBalance')} {money(b.currency, b.total)}</p>
          {/each}
        {/if}
      </article>
    {/each}
    {#if unqueried.length}<p class="muted">{t('steward.usageNotQueried').replace('{list}', unqueried.join(', '))}</p>{/if}
    <p class="summary">{snap.summary_zh}</p>
    <p class="at">{snap.checked_at
      ? t('steward.usageCheckedAt').replace('{when}', formatMessageTime(snap.checked_at, $langStore))
      : t('steward.usageNotChecked')}</p>
  {:else if !error}<p class="muted">{t('steward.usageNotChecked')}</p>{/if}
</section>

<style>
  .steward-usage{font-size:13px;}
  .intro,.muted{color:var(--pico-muted-color);}
  .card{margin:0 0 10px;padding:12px 14px;border:1px solid var(--pico-muted-border-color);border-radius:8px;}
  header{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 6px;padding:0;background:none;border:0;}
  .mark{font-size:11px;padding:1px 6px;border-radius:5px;background:var(--pico-primary);color:var(--pico-primary-inverse);}
  .mark.off{background:var(--pico-del-color, #c62828);color:#fff;}
  .window{display:grid;grid-template-columns:5em minmax(80px,1fr) 4.5em auto;gap:8px;align-items:center;margin:0 0 4px;}
  .window progress{margin:0;}
  .window.high .pct{color:var(--pico-del-color, #c62828);font-weight:600;}
  .window.high progress{accent-color:var(--pico-del-color, #c62828);}
  .pct{text-align:right;}
  .at{color:var(--pico-muted-color);font-size:11px;}
  .balance{margin:4px 0 0;}
  .summary{margin:12px 0 2px;}
  .error{color:var(--pico-del-color);margin:0;}
</style>
