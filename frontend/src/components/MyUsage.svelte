<script>
  import { onMount } from 'svelte';
  import { getApiUrl } from '../lib/config';

  // Provided by the page after its server-side session check — sessions are
  // auth-astro cookies, so there is no token in localStorage to read here.
  export let accessToken = '';

  let days = 30;
  let models = [];
  let totals = null;
  let loading = true;
  let error = null;
  let signedOut = false;
  // "Where your key was used": fetched alongside the usage numbers for the
  // same period, but with its own state so that one failing does not blank
  // the other.
  let addresses = [];
  let addressesLoading = true;
  let addressesError = null;
  // Credit line for the country database, when the deployment has one.
  let geoAttribution = '';
  // ISO country code -> name in the browser's language, e.g. CH -> Switzerland.
  const regionNames =
    typeof Intl !== 'undefined' && Intl.DisplayNames
      ? new Intl.DisplayNames(undefined, { type: 'region' })
      : null;
  function countryName(code) {
    if (!code) return '–';
    try {
      return (regionNames && regionNames.of(code)) || code;
    } catch {
      return code;
    }
  }

  function formatTokens(num) {
    if (num >= 1_000_000) return (num / 1_000_000).toFixed(1) + 'M';
    if (num >= 1_000) return (num / 1_000).toFixed(1) + 'K';
    return (num ?? 0).toString();
  }

  async function fetchData(selectedDays) {
    days = selectedDays;
    loading = true;
    error = null;
    signedOut = false;
    try {
      const token = accessToken;
      if (!token) {
        signedOut = true;
        return;
      }
      const abort = new AbortController();
      const timer = setTimeout(() => abort.abort(), 20000);
      let res;
      try {
        res = await fetch(`${getApiUrl()}/v1/profile/usage?days=${selectedDays}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: abort.signal,
        });
      } finally {
        clearTimeout(timer);
      }
      if (res.status === 401 || res.status === 403) {
        signedOut = true;
        return;
      }
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      const data = await res.json();
      models = data.models || [];
      totals = data.totals || null;
    } catch (e) {
      error =
        e.name === 'AbortError' ? 'Timed out after 20s.' : e.message;
    } finally {
      loading = false;
    }
  }

  // Timestamps arrive as ISO strings in the API server's clock; shown to the
  // minute, as sent.
  function formatSeen(iso) {
    return iso ? iso.slice(0, 16).replace('T', ' ') : '–';
  }

  async function fetchAddresses(selectedDays) {
    addressesLoading = true;
    addressesError = null;
    try {
      const token = accessToken;
      if (!token) return;
      const abort = new AbortController();
      const timer = setTimeout(() => abort.abort(), 20000);
      let res;
      try {
        res = await fetch(`${getApiUrl()}/v1/profile/addresses?days=${selectedDays}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: abort.signal,
        });
      } finally {
        clearTimeout(timer);
      }
      // Signed out is reported once, by the usage request above.
      if (res.status === 401 || res.status === 403) return;
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      const data = await res.json();
      // Ignore a reply for a period the user has since switched away from.
      if (selectedDays === days) {
        addresses = data.addresses || [];
        geoAttribution = data.geo_attribution || '';
      }
    } catch (e) {
      addressesError =
        e.name === 'AbortError' ? 'Timed out after 20s.' : e.message;
    } finally {
      addressesLoading = false;
    }
  }

  function load(selectedDays) {
    fetchData(selectedDays);
    fetchAddresses(selectedDays);
  }

  onMount(() => load(days));
</script>

<div class="space-y-6">
  <div class="flex justify-center gap-2">
    {#each [1, 7, 30, 90] as d}
      <button
        class="px-4 py-1.5 rounded-lg text-sm font-medium transition-colors
          {days === d
          ? 'bg-slate-900 text-white dark:bg-white dark:text-slate-900'
          : 'bg-slate-100 text-slate-600 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300'}"
        on:click={() => load(d)}
      >
        {d === 1 ? 'Today' : `${d} days`}
      </button>
    {/each}
  </div>

  {#if loading}
    <p class="text-center text-slate-500 dark:text-slate-400 py-10">Loading…</p>
  {:else if signedOut}
    <p class="text-center text-slate-500 dark:text-slate-400 py-10">
      Sign in to see your usage.
    </p>
  {:else if error}
    <p class="text-center text-red-600 dark:text-red-400 py-10">{error}</p>
  {:else if !models.length}
    <p class="text-center text-slate-500 dark:text-slate-400 py-10">
      No requests recorded in this window.
    </p>
  {:else}
    {#if totals}
      <div class="grid grid-cols-2 md:grid-cols-4 gap-4">
        {#each [['Requests', totals.requests], ['Input tokens', totals.prompt_tokens], ['Output tokens', totals.completion_tokens], ['Total tokens', totals.total_tokens]] as [label, value]}
          <div class="rounded-lg border border-slate-200 dark:border-slate-700 p-4 text-center">
            <div class="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">
              {label}
            </div>
            <div class="mt-1 text-2xl font-semibold tabular-nums text-slate-900 dark:text-white">
              {label === 'Requests' ? value.toLocaleString() : formatTokens(value)}
            </div>
          </div>
        {/each}
      </div>
    {/if}

    <div class="overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b border-slate-200 dark:border-slate-700 text-left text-slate-500 dark:text-slate-400">
            <th class="py-2 pr-4">Model</th>
            <th class="py-2 pr-4 text-right">Requests</th>
            <th class="py-2 pr-4 text-right">Input</th>
            <th class="py-2 pr-4 text-right">Output</th>
            <th class="py-2 text-right">Total</th>
          </tr>
        </thead>
        <tbody>
          {#each models as m}
            <tr class="border-b border-slate-100 dark:border-slate-800">
              <td class="py-2 pr-4 font-medium text-slate-900 dark:text-white">{m.model}</td>
              <td class="py-2 pr-4 text-right tabular-nums">{m.requests.toLocaleString()}</td>
              <td class="py-2 pr-4 text-right tabular-nums">{formatTokens(m.prompt_tokens)}</td>
              <td class="py-2 pr-4 text-right tabular-nums">{formatTokens(m.completion_tokens)}</td>
              <td class="py-2 text-right tabular-nums">{formatTokens(m.total_tokens)}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}

  {#if !signedOut}
    <div class="space-y-3 border-t border-slate-200 dark:border-slate-700 pt-6">
      <h2 class="text-lg font-semibold text-slate-900 dark:text-white">
        Where your key was used
      </h2>
      <p class="text-sm text-slate-500 dark:text-slate-400">
        Addresses your API key was used from. If you see one you don't
        recognise,
        <a href="/api_key" class="underline hover:text-slate-900 dark:hover:text-white"
          >rotate your key</a
        >.
      </p>
      {#if addressesLoading}
        <p class="text-center text-slate-500 dark:text-slate-400 py-10">Loading…</p>
      {:else if addressesError}
        <p class="text-center text-red-600 dark:text-red-400 py-10">{addressesError}</p>
      {:else if !addresses.length}
        <p class="text-center text-slate-500 dark:text-slate-400 py-10">
          No addresses recorded in this window.
        </p>
      {:else}
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="border-b border-slate-200 dark:border-slate-700 text-left text-slate-500 dark:text-slate-400">
                <th class="py-2 pr-4">Address</th>
                <th class="py-2 pr-4">Network</th>
                <th class="py-2 pr-4">Country</th>
                <th class="py-2 pr-4 text-right">Requests</th>
                <th class="py-2 pr-4 text-right">First seen</th>
                <th class="py-2 text-right">Last seen</th>
              </tr>
            </thead>
            <tbody>
              {#each addresses as a}
                <tr class="border-b border-slate-100 dark:border-slate-800">
                  <td class="py-2 pr-4 font-medium text-slate-900 dark:text-white">{a.address}</td>
                  <td class="py-2 pr-4">{a.network || '–'}</td>
                  <td class="py-2 pr-4">{countryName(a.country)}</td>
                  <td class="py-2 pr-4 text-right tabular-nums">{a.requests.toLocaleString()}</td>
                  <td class="py-2 pr-4 text-right tabular-nums">{formatSeen(a.first_seen)}</td>
                  <td class="py-2 text-right tabular-nums">{formatSeen(a.last_seen)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if geoAttribution}
          <p class="text-xs text-slate-400 dark:text-slate-500">
            Countries are approximate. {geoAttribution}
          </p>
        {/if}
      {/if}
    </div>
  {/if}
</div>
