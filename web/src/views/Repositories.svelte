<script lang="ts">
  import UnifiedDashboard from './UnifiedDashboard.svelte';
  import { nt } from '../lib/navigation.svelte';
  import { authStore } from '../stores/auth';
  import { st } from '../lib/stateI18n.svelte';
  const allowed = $derived($authStore.permissionResolved && $authStore.canWrite);
</script>
<section class="repository-tools">
  <nav aria-label={nt('repositories')}><a href="#/runs">← {nt('runs')}</a><a href="#/">{nt('projects')}</a></nav>
  {#if !allowed}<p role="status">{st('private')}</p>{:else}<UnifiedDashboard repositoryOnly={true}/>{/if}
</section>
<style>
  nav{display:flex;justify-content:flex-start;gap:1rem;flex-wrap:wrap;font-size:.8rem;margin-bottom:.8rem;}
</style>
