<script>
  import { getApiUrl } from '../lib/config';

  // "Where your key was used": the caller's own addresses. Shown on the API
  // key page (a short list) and on the usage page (the full list for the
  // selected period).

  // Provided by the page after its server-side session check — sessions are
  // auth-astro cookies, so there is no token in localStorage to read here.
  export let accessToken = '';
  // Period to show. The usage page changes it with its period buttons.
  export let days = 30;
  // Show at most this many rows, most recently seen first. 0 = all.
  export let limit = 0;
  // Where the full list lives, linked when rows are hidden by `limit`.
  export let moreHref = '';
  // Whether "rotate your key" links to the key page. Off on that page itself.
  export let linkToKeyPage = true;

  let addresses = [];
  let loading = true;
  let error = null;
  // Credit line for the country database, when the deployment has one.
  let geoAttribution = '';
  // The period the current request is for, so a late reply for a period the
  // user has since switched away from is dropped.
  let wanted = days;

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

  // Timestamps arrive as ISO strings in the API server's clock; shown to the
  // minute, as sent.
  function formatSeen(iso) {
    return iso ? iso.slice(0, 16).replace('T', ' ') : '–';
  }

  async function fetchAddresses(selectedDays) {
    wanted = selectedDays;
    loading = true;
    error = null;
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
      // Signed out is reported by the page's own request, not here.
      if (res.status === 401 || res.status === 403) return;
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      const data = await res.json();
      if (selectedDays === wanted) {
        addresses = data.addresses || [];
        geoAttribution = data.geo_attribution || '';
      }
    } catch (e) {
      if (selectedDays === wanted) {
        error = e.name === 'AbortError' ? 'Timed out after 20s.' : e.message;
      }
    } finally {
      if (selectedDays === wanted) loading = false;
    }
  }

  // Runs in the browser on mount and again whenever the period changes.
  $: if (typeof window !== 'undefined') fetchAddresses(days);

  $: shown = limit > 0 ? addresses.slice(0, limit) : addresses;
  $: hidden = addresses.length - shown.length;
</script>

<div class="space-y-3">
  <h2 class="text-lg font-semibold text-slate-900 dark:text-white">
    Where your key was used
  </h2>
  <p class="text-sm text-slate-500 dark:text-slate-400">
    Addresses your API key was used from in the last {days}
    {days === 1 ? 'day' : 'days'}. If you see one you don't recognise,
    {#if linkToKeyPage}
      <a href="/api_key" class="underline hover:text-slate-900 dark:hover:text-white"
        >rotate your key</a
      >.
    {:else}
      rotate your key below.
    {/if}
  </p>
  {#if loading}
    <p class="text-center text-slate-500 dark:text-slate-400 py-6">Loading…</p>
  {:else if error}
    <p class="text-center text-red-600 dark:text-red-400 py-6">{error}</p>
  {:else if !addresses.length}
    <p class="text-center text-slate-500 dark:text-slate-400 py-6">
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
          {#each shown as a}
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
    {#if hidden > 0 && moreHref}
      <p class="text-sm text-slate-500 dark:text-slate-400">
        Showing the {shown.length} most recent of {addresses.length}.
        <a href={moreHref} class="underline hover:text-slate-900 dark:hover:text-white"
          >See all</a
        >.
      </p>
    {/if}
    {#if geoAttribution}
      <p class="text-xs text-slate-400 dark:text-slate-500">
        Countries are approximate. {geoAttribution}
      </p>
    {/if}
  {/if}
</div>
