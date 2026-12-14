<script>
  // Whole-platform usage from /v1/platform/usage: totals for today, the last
  // 7 days and the last 30 days, and one bar per day. usage_daily is
  // aggregated by day, so there is nothing finer than a day to show.
  import { onMount } from 'svelte';
  import { getApiUrl } from '../lib/config';

  const RANGES = [7, 30, 90];
  const METRICS = [
    { key: 'requests', label: 'Requests' },
    { key: 'total_tokens', label: 'Tokens' },
    { key: 'active_users', label: 'Active users' },
  ];
  const WINDOWS = [
    { key: 'day', label: 'Today' },
    { key: 'week', label: 'Last 7 days' },
    { key: 'month', label: 'Last 30 days' },
  ];

  let days = 30;
  let metric = 'requests';
  let series = [];
  let windows = null;
  let loading = true;
  let error = null;
  let hovered = null; // index into series

  function compact(num) {
    if (num >= 1_000_000_000) return (num / 1_000_000_000).toFixed(1) + 'B';
    if (num >= 1_000_000) return (num / 1_000_000).toFixed(1) + 'M';
    if (num >= 10_000) return (num / 1_000).toFixed(1) + 'K';
    return (num ?? 0).toLocaleString();
  }

  // Parsed as local midnight: "2026-12-14" alone would be read as UTC and
  // can show the previous day west of Greenwich.
  const asDate = (iso) => new Date(`${iso}T00:00:00`);
  const shortDay = (iso) =>
    asDate(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  const longDay = (iso) =>
    asDate(iso).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });

  // Round the axis top up to 1, 2 or 5 times a power of ten.
  function niceMax(value) {
    if (value <= 0) return 1;
    const power = 10 ** Math.floor(Math.log10(value));
    return [1, 2, 5, 10].map((m) => m * power).find((v) => v >= value);
  }

  $: metricLabel = METRICS.find((m) => m.key === metric).label;
  $: axisMax = niceMax(Math.max(0, ...series.map((d) => d[metric])));
  $: ticks = [axisMax, axisMax / 2, 0];
  $: labelEvery = Math.ceil(series.length / 7);

  async function load(selectedDays) {
    days = selectedDays;
    loading = true;
    error = null;
    try {
      const res = await fetch(`${getApiUrl()}/v1/platform/usage?days=${selectedDays}`);
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      const data = await res.json();
      series = data.series || [];
      windows = data.windows || null;
    } catch (e) {
      error = e.message;
    } finally {
      loading = false;
    }
  }

  onMount(() => load(days));

  const pill = (active) =>
    `px-3 py-1.5 text-sm font-medium rounded-lg transition-colors ${
      active
        ? 'bg-slate-900 text-white dark:bg-white dark:text-slate-900'
        : 'bg-slate-100 text-slate-600 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700'
    }`;
</script>

<div class="space-y-6">
  {#if error}
    <p class="text-center text-red-600 dark:text-red-400 py-10">Could not load usage: {error}</p>
  {:else if !windows}
    <p class="text-center text-slate-500 dark:text-slate-400 py-10">Loading…</p>
  {:else}
    <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
      {#each WINDOWS as w}
        <div class="card p-6">
          <div class="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">{w.label}</div>
          <div class="mt-2 text-4xl font-semibold tabular-nums text-slate-900 dark:text-white" title={windows[w.key].requests.toLocaleString()}>
            {compact(windows[w.key].requests)}
          </div>
          <div class="text-sm text-slate-500 dark:text-slate-400">requests</div>
          <dl class="mt-4 grid grid-cols-2 gap-4 text-sm">
            <div>
              <dt class="text-slate-500 dark:text-slate-400">Tokens</dt>
              <dd class="font-medium tabular-nums text-slate-900 dark:text-white" title={windows[w.key].total_tokens.toLocaleString()}>
                {compact(windows[w.key].total_tokens)}
              </dd>
            </div>
            <div>
              <dt class="text-slate-500 dark:text-slate-400">Active users</dt>
              <dd class="font-medium tabular-nums text-slate-900 dark:text-white">
                {windows[w.key].active_users.toLocaleString()}
              </dd>
            </div>
          </dl>
        </div>
      {/each}
    </div>

    <div class="card p-6 space-y-6 !overflow-visible">
      <div class="flex flex-wrap gap-4 items-center justify-between">
        <h2 class="text-xl font-bold text-slate-900 dark:text-white">{metricLabel} per day</h2>
        <div class="flex flex-wrap gap-x-6 gap-y-2">
          <div class="flex gap-2" role="group" aria-label="Measure">
            {#each METRICS as m}
              <button class={pill(metric === m.key)} aria-pressed={metric === m.key} on:click={() => (metric = m.key)}>
                {m.label}
              </button>
            {/each}
          </div>
          <div class="flex gap-2" role="group" aria-label="Period">
            {#each RANGES as d}
              <button class={pill(days === d)} aria-pressed={days === d} disabled={loading} on:click={() => load(d)}>
                {d} days
              </button>
            {/each}
          </div>
        </div>
      </div>

      <div class="flex gap-3 {loading ? 'opacity-50' : ''} transition-opacity">
        <div class="flex flex-col justify-between h-56 text-xs tabular-nums text-right text-slate-500 dark:text-slate-400">
          {#each ticks as tick}
            <span class="leading-none">{compact(tick)}</span>
          {/each}
        </div>
        <div class="flex-1 min-w-0">
          <div class="relative h-56" role="img" aria-label="{metricLabel} per day over the last {days} days; the table below has the values">
            <div class="absolute inset-0 flex flex-col justify-between pointer-events-none">
              <div class="border-t border-slate-100 dark:border-slate-800"></div>
              <div class="border-t border-slate-100 dark:border-slate-800"></div>
              <div class="border-t border-slate-300 dark:border-slate-600"></div>
            </div>
            <div class="absolute inset-0 flex items-end">
              {#each series as d, i}
                <!-- The column is the hover target, wider and taller than its bar. -->
                <div
                  class="relative flex-1 h-full flex items-end justify-center px-px"
                  role="presentation"
                  on:mouseenter={() => (hovered = i)}
                  on:mouseleave={() => (hovered = null)}
                >
                  <div
                    class="w-full max-w-10 rounded-t bg-indigo-600 dark:bg-indigo-400 {hovered === null || hovered === i ? '' : 'opacity-40'} transition-opacity"
                    style="height: {(d[metric] / axisMax) * 100}%; min-height: {d[metric] > 0 ? 2 : 0}px"
                  ></div>
                  {#if hovered === i}
                    <div
                      class="absolute bottom-full mb-1 z-10 whitespace-nowrap rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-2 text-xs shadow-lg pointer-events-none
                        {i < series.length / 2 ? 'left-0' : 'right-0'}"
                    >
                      <div class="font-semibold text-slate-900 dark:text-white">{longDay(d.day)}</div>
                      <div class="text-slate-600 dark:text-slate-300 tabular-nums">
                        {d.requests.toLocaleString()} requests · {compact(d.total_tokens)} tokens · {d.active_users} users
                      </div>
                    </div>
                  {/if}
                </div>
              {/each}
            </div>
          </div>
          <div class="flex mt-2 text-xs text-slate-500 dark:text-slate-400">
            {#each series as d, i}
              <div class="flex-1 min-w-0 text-center whitespace-nowrap overflow-visible">
                {#if (series.length - 1 - i) % labelEvery === 0}{shortDay(d.day)}{/if}
              </div>
            {/each}
          </div>
        </div>
      </div>

      <details>
        <summary class="cursor-pointer text-sm text-indigo-600 dark:text-indigo-400">Show as a table</summary>
        <div class="overflow-x-auto mt-4 max-h-96 overflow-y-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="border-b border-slate-200 dark:border-slate-700 text-left text-slate-500 dark:text-slate-400">
                <th class="py-2 pr-4">Day</th>
                <th class="py-2 pr-4 text-right">Requests</th>
                <th class="py-2 pr-4 text-right">Input tokens</th>
                <th class="py-2 pr-4 text-right">Output tokens</th>
                <th class="py-2 text-right">Active users</th>
              </tr>
            </thead>
            <tbody>
              {#each [...series].reverse() as d}
                <tr class="border-b border-slate-100 dark:border-slate-800">
                  <td class="py-2 pr-4 font-medium text-slate-900 dark:text-white">{longDay(d.day)}</td>
                  <td class="py-2 pr-4 text-right tabular-nums">{d.requests.toLocaleString()}</td>
                  <td class="py-2 pr-4 text-right tabular-nums">{d.prompt_tokens.toLocaleString()}</td>
                  <td class="py-2 pr-4 text-right tabular-nums">{d.completion_tokens.toLocaleString()}</td>
                  <td class="py-2 text-right tabular-nums">{d.active_users.toLocaleString()}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  {/if}
</div>
