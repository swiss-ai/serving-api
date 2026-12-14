<script>
  import { getModelLogo } from '@lib/modelLogos';
  import { getApiUrl } from '../lib/config';

  export let elosData = {}; // Initial model data: {model: {input, output, total, requests, lastActive}}
  export let enableDateFilter = false;

  // Two rankings over the same usage_daily store: by model and by the
  // institution (email domain) of the people making the requests.
  const VIEWS = {
    model: { label: 'Models', nameLabel: 'Model', path: '/v1/leaderboard', listKey: 'models', nameKey: 'model' },
    institution: {
      label: 'Institutions',
      nameLabel: 'Institution',
      path: '/v1/leaderboard/institutions',
      listKey: 'institutions',
      nameKey: 'institution',
    },
  };

  let view = 'model';
  let timeRange = 30; // Default to 30 days
  let loading = false;
  let rows = Object.entries(elosData).map(([name, t]) => ({ name, ...t }));

  // Text sorts A to Z on the first click, numbers largest first.
  let sortKey = 'total';
  let sortDir = 'desc';

  // Calendar-day windows against usage_daily (days=1 is "today"), matching
  // the My Usage page — same store, same semantics, same windows, same labels.
  const timeRanges = [1, 7, 30, 90].map(d => ({
    label: d === 1 ? 'Today' : `${d} days`,
    value: d,
  }));

  $: columns = [
    { key: 'name', label: VIEWS[view].nameLabel, text: true },
    ...(view === 'institution' ? [{ key: 'users', label: 'Users' }] : []),
    { key: 'requests', label: 'Requests' },
    { key: 'input', label: 'Input Tokens' },
    { key: 'output', label: 'Output Tokens' },
    { key: 'total', label: 'Total Tokens' },
  ];

  // The rank is always the position by total tokens, whatever the table is
  // sorted by, so a model keeps its number when the order changes.
  $: ranked = rows
    .filter(({ name, total }) => {
      return total > 0 &&
             !name.startsWith('/') &&
             !name.startsWith('[') &&
             !name.startsWith('@');
    })
    .sort((a, b) => b.total - a.total)
    .map((row, index) => ({
      ...row,
      rank: index + 1,
      displayName: view === 'model' ? getDisplayName(row.name) : row.name,
      logo: view === 'model' ? getModelLogo(row.name) : null,
      detail: view === 'institution' && row.domain && row.domain !== row.name ? row.domain : '',
      subtitle: formatLastActive(row.lastActive),
    }));

  $: sortedRankings = [...ranked].sort((a, b) => {
    const order = sortKey === 'name'
      ? a.displayName.localeCompare(b.displayName)
      : (a[sortKey] || 0) - (b[sortKey] || 0);
    return (sortDir === 'asc' ? order : -order) || a.rank - b.rank;
  });

  function sortBy(column) {
    if (sortKey === column.key) {
      sortDir = sortDir === 'asc' ? 'desc' : 'asc';
    } else {
      sortKey = column.key;
      sortDir = column.text ? 'asc' : 'desc';
    }
  }

  function getDisplayName(modelName) {
    return modelName.replace('-responses', '').replace(/apertus3-/, '');
  }
  
  function getRankIcon(rank) {
    switch(rank) {
      case 1: return '🥇';
      case 2: return '🥈'; 
      case 3: return '🥉';
      default: return '';
    }
  }
  
  function getRankColor(rank) {
    switch(rank) {
      case 1: return 'text-yellow-600 dark:text-yellow-400';
      case 2: return 'text-gray-500 dark:text-gray-400';
      case 3: return 'text-amber-600 dark:text-amber-400';
      default: return 'text-gray-700 dark:text-gray-300';
    }
  }

  function formatLastActive(iso) {
    if (!iso) return '';
    const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86400000);
    if (days <= 0) return 'active today';
    if (days === 1) return 'active yesterday';
    return `active ${days}d ago`;
  }

  function formatNumber(num) {
    if (num === undefined || num === null) return '0';
    if (num >= 1_000_000_000) {
      return (num / 1_000_000_000).toFixed(1) + 'B';
    }
    if (num >= 1_000_000) {
      return (num / 1_000_000).toFixed(1) + 'M';
    }
    if (num >= 1_000) {
      return (num / 1_000).toFixed(1) + 'K';
    }
    return num.toString();
  }

  async function fetchData() {
    loading = true;
    const requested = view;
    const { path, listKey, nameKey } = VIEWS[requested];
    try {
      const response = await fetch(`${getApiUrl()}${path}?days=${timeRange}`);
      if (!response.ok) throw new Error('Network response was not ok');
      const result = await response.json();
      if (requested !== view) return; // the other tab was opened meanwhile

      rows = (result[listKey] || [])
        .filter(item => item[nameKey])
        .map(item => ({
          name: item[nameKey],
          domain: item.domain || null,
          users: item.users || 0,
          input: item.prompt_tokens || 0,
          output: item.completion_tokens || 0,
          total: item.total_tokens || 0,
          requests: item.requests || 0,
          lastActive: item.last_active || null,
        }));
    } catch (error) {
      console.error("Failed to fetch data:", error);
    } finally {
      loading = false;
    }
  }

  function handleTimeRangeChange(days) {
    timeRange = days;
    fetchData();
  }

  function handleViewChange(next) {
    if (next === view) return;
    view = next;
    rows = [];
    if (sortKey === 'users') sortKey = 'total';
    fetchData();
  }

  const pill = (active) =>
    `px-3 py-1.5 text-sm font-medium rounded-lg transition-colors ${
      active
        ? 'bg-blue-600 text-white shadow-sm'
        : 'bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700'
    }`;
</script>

<div class="w-full space-y-4">
  <div class="flex flex-wrap gap-4 items-center justify-center sm:justify-between">
    <div class="flex gap-2" role="tablist" aria-label="Ranking">
      {#each Object.entries(VIEWS) as [key, { label }]}
        <button
          role="tab"
          aria-selected={view === key}
          class={pill(view === key)}
          on:click={() => handleViewChange(key)}
        >
          {label}
        </button>
      {/each}
    </div>
    {#if enableDateFilter}
      <div class="flex flex-wrap gap-2">
        {#each timeRanges as range}
          <button
            class={pill(timeRange === range.value)}
            on:click={() => handleTimeRangeChange(range.value)}
            disabled={loading}
          >
            {range.label}
          </button>
        {/each}
      </div>
    {/if}
  </div>

  <div class="relative min-h-[200px] {loading ? 'opacity-50 pointer-events-none' : ''} transition-opacity duration-200">
      {#if loading}
        <div class="absolute inset-0 flex items-center justify-center z-10">
          <div class="px-4 py-2 bg-white/80 dark:bg-slate-900/80 rounded-full shadow-lg text-sm font-medium text-blue-600 dark:text-blue-400">
            Updating...
          </div>
        </div>
      {/if}

      {#if sortedRankings.length > 0}
        <div class="overflow-x-auto">
          <table class="w-full">
            <thead>
              <tr class="border-b border-gray-200 dark:border-gray-700">
                <th class="text-left py-3 px-2 font-semibold text-gray-700 dark:text-gray-300">Rank</th>
                {#each columns as column}
                  <th
                    class="py-3 {column.text ? 'text-left px-4' : 'text-right px-2'} font-semibold text-gray-700 dark:text-gray-300"
                    aria-sort={sortKey === column.key ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'}
                  >
                    <button
                      class="inline-flex items-center gap-1 hover:text-blue-600 dark:hover:text-blue-400"
                      title="Sort by {column.label.toLowerCase()}"
                      on:click={() => sortBy(column)}
                    >
                      {column.label}
                      <span aria-hidden="true" class="w-3 text-xs {sortKey === column.key ? '' : 'opacity-30'}">
                        {sortKey === column.key && sortDir === 'asc' ? '▲' : '▼'}
                      </span>
                    </button>
                  </th>
                {/each}
              </tr>
            </thead>
            <tbody>
              {#each sortedRankings as row (row.name)}
                <tr class="border-b border-gray-100 dark:border-gray-800 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors">
                  <td class="py-3 px-2">
                    <div class="flex items-center space-x-2">
                      <span class="font-bold {getRankColor(row.rank)} text-lg">
                        #{row.rank}
                      </span>
                      <span class="text-lg">
                        {getRankIcon(row.rank)}
                      </span>
                    </div>
                  </td>
                  <td class="py-3 px-4">
                    <div class="flex items-center space-x-3">
                      {#if row.logo}
                        <img src={row.logo} alt="" class="w-6 h-6 rounded-sm flex-shrink-0" />
                      {/if}
                      <div>
                        <div class="font-medium text-gray-900 dark:text-gray-100" title={row.name}>{row.displayName}</div>
                        {#if row.displayName !== row.name}
                          <div class="text-xs text-gray-500 dark:text-gray-400">{row.name}</div>
                        {/if}
                        {#if row.detail}
                          <div class="text-xs text-gray-500 dark:text-gray-400">{row.detail}</div>
                        {/if}
                        <div class="text-xs text-gray-500 dark:text-gray-400">{row.subtitle}</div>
                      </div>
                    </div>
                  </td>
                  {#each columns.slice(1) as column}
                    <td class="py-3 px-2 text-right">
                      <div
                        class="font-mono {column.key === 'total' ? 'font-semibold text-gray-900 dark:text-gray-100' : 'text-gray-700 dark:text-gray-300'}"
                        title={(row[column.key] || 0).toLocaleString()}
                      >
                        {formatNumber(row[column.key] || 0)}
                      </div>
                    </td>
                  {/each}
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {:else if !loading}
        <div class="text-center py-8 text-gray-500 dark:text-gray-400">
          No data available for this time range.
        </div>
      {/if}
  </div>
</div> 