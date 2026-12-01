<template>
    <div class="alignment-wrappers" :class="{ 'alignment-dark': isDark }" ref="wrapperRef">
      <table
        v-for="(chunk, index) in chunks"
        :key="index"
        class="alignment-table"
      >
        <tr>
          <th class="label-cell">ID</th>
          <td v-for="item in chunk" :key="item.id">{{ item.id }}</td>
        </tr>
        <tr>
          <th class="label-cell">Origin</th>
          <td
            v-for="item in chunk"
            :key="item.id + '_base'"
            :class="getType(item)"
          >
            {{ item.base }}
          </td>
        </tr>
        <tr>
          <th class="label-cell">sup-tRNA</th>
          <td
            v-for="item in chunk"
            :key="item.id + '_sup'"
            :class="getType(item)"
          >
            {{ item.sup_base }}
          </td>
        </tr>
      </table>
    </div>
  </template>
  
  <script lang="ts" setup>
  import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
  
  interface AlignmentItem {
    id: string;
    base: string;
    sup_base: string;
  }
  
  const props = defineProps<{
    alignmentData: AlignmentItem[];
    chunkSize?: number;
  }>();

  const isDark = ref(false);
  let themeObserver: MutationObserver | null = null;
  const media = window.matchMedia('(prefers-color-scheme: dark)');

  const syncTheme = () => {
    const root = document.documentElement;
    const explicit = root.getAttribute('data-theme');
    isDark.value = explicit === 'dark' || (!explicit && root.classList.contains('dark')) || (!explicit && media.matches);
  };

  // 列数自适应：chunkSize 是「每块最大列数」，实际列数按容器宽度收窄，
  // 保证每一块都完整落在可视宽度内，不会被右侧裁掉。
  const maxChunkSize = props.chunkSize || 20;
  const columnsPerChunk = ref(Math.min(maxChunkSize, 12));
  const wrapperRef = ref<HTMLElement | null>(null);
  let perColumnWidth = 0;
  let labelColumnWidth = 0;
  let resizeObserver: ResizeObserver | null = null;
  let resizeTimer: number | null = null;

  const measureColumns = (): boolean => {
    const wrapper = wrapperRef.value;
    if (!wrapper) return false;
    // 取所有分块中的最大值：个别分块可能因标签更长而更宽，必须按最宽的一块来算，
    // 否则收窄后仍会有分块溢出被裁。
    let widestPerColumn = 0;
    let widestLabel = 0;
    wrapper.querySelectorAll('table').forEach((table) => {
      const firstRow = table.rows?.[0];
      if (!firstRow || firstRow.cells.length < 2) return;
      const labelWidth = firstRow.cells[0].getBoundingClientRect().width;
      const dataColumns = firstRow.cells.length - 1;
      const perColumn = (table.getBoundingClientRect().width - labelWidth) / dataColumns;
      if (perColumn > widestPerColumn) widestPerColumn = perColumn;
      if (labelWidth > widestLabel) widestLabel = labelWidth;
    });
    if (widestPerColumn <= 0) return false;
    perColumnWidth = widestPerColumn;
    labelColumnWidth = widestLabel;
    return true;
  };

  const fitColumnsToWidth = () => {
    const wrapper = wrapperRef.value;
    if (!wrapper) return;
    if (!perColumnWidth && !measureColumns()) return;
    // 预留 16px，避免横向滚动条出现/消失导致 clientWidth 抖动而反复重算
    const available = wrapper.clientWidth - labelColumnWidth - 16;
    if (available <= 0) return;
    // +0.5px 余量，抵消亚像素舍入
    const fit = Math.max(6, Math.floor(available / (perColumnWidth + 0.5)));
    const next = Math.min(maxChunkSize, fit);
    if (next !== columnsPerChunk.value) columnsPerChunk.value = next;
  };

  const scheduleFit = () => {
    if (resizeTimer !== null) window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => {
      resizeTimer = null;
      fitColumnsToWidth();
    }, 120);
  };

  onMounted(() => {
    syncTheme();
    themeObserver = new MutationObserver(syncTheme);
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-theme'] });
    if ('addEventListener' in media) {
      media.addEventListener('change', syncTheme);
    } else if ('addListener' in media) {
      media.addListener(syncTheme);
    }
    void nextTick(() => {
      fitColumnsToWidth();
      if (wrapperRef.value && typeof ResizeObserver !== 'undefined') {
        resizeObserver = new ResizeObserver(scheduleFit);
        resizeObserver.observe(wrapperRef.value);
      }
    });
  });

  onBeforeUnmount(() => {
    themeObserver?.disconnect();
    themeObserver = null;
    if ('removeEventListener' in media) {
      media.removeEventListener('change', syncTheme);
    } else if ('removeListener' in media) {
      media.removeListener(syncTheme);
    }
    resizeObserver?.disconnect();
    resizeObserver = null;
    if (resizeTimer !== null) {
      window.clearTimeout(resizeTimer);
      resizeTimer = null;
    }
  });

  // 切换记录时列标签可能变化（如 17a/20a 这类三字符标签），需要重新测量
  watch(
    () => props.alignmentData,
    () => {
      perColumnWidth = 0;
      void nextTick(() => fitColumnsToWidth());
    }
  );

  const chunks = computed(() => {
    const size = Math.max(1, columnsPerChunk.value);
    const result: AlignmentItem[][] = [];
    for (let i = 0; i < props.alignmentData.length; i += size) {
      result.push(props.alignmentData.slice(i, i + size));
    }
    return result;
  });
  
  /**
   * Determine cell type based on base and sup_base values
   */
  const getType = (item: AlignmentItem): 'match' | 'mismatch' | 'insertion' | 'deletion' => {
    return item.base === '-' && item.sup_base !== '-'
      ? 'insertion'
      : item.base !== '-' && item.sup_base === '-'
        ? 'deletion'
        : item.base === item.sup_base
          ? 'match'
          : 'mismatch';
  };
  </script>
  
  <style scoped>
.alignment-wrappers {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  --alignment-border: var(--app-border);
  --alignment-label-bg: var(--app-surface-2);
  --alignment-cell-bg: transparent;
  --alignment-table-bg: var(--app-surface);
  --alignment-text: var(--app-text);
  --alignment-match-bg: #C8E6C9;
  --alignment-mismatch-bg: #FFCDD2;
  --alignment-insertion-bg: #BBDEFB;
  --alignment-deletion-bg: #FFE0B2;
}
.alignment-table {
  border-collapse: collapse;
  margin: 8px 0;
  font-family: monospace;
  table-layout: fixed;
  background: var(--alignment-table-bg);
}
.alignment-table th,
.alignment-table td {
  border: 1px solid var(--alignment-border);
  padding: 2px 3px;
  text-align: center;
  white-space: nowrap;
  font-size: 12px;
  color: var(--alignment-text);
}
/* 固定列宽：否则 table-layout:fixed + width:auto 会让「含三字符标签（17a/V27）
   的分块」比其它分块更宽，导致某些块仍然超出容器被裁掉。 */
.alignment-table th.label-cell {
  width: 74px;
}
.alignment-table td {
  width: 29px;
}
.alignment-table td {
  background: var(--alignment-cell-bg);
}
.label-cell {
  background: var(--alignment-label-bg);
  font-weight: bold;
}
.alignment-table td.match {
  background-color: var(--alignment-match-bg);
}
.alignment-table td.mismatch {
  background-color: var(--alignment-mismatch-bg);
}
.alignment-table td.insertion {
  background-color: var(--alignment-insertion-bg);
}
.alignment-table td.deletion {
  background-color: var(--alignment-deletion-bg);
}

@media (prefers-color-scheme: dark) {
  .alignment-wrappers {
    --alignment-border: #2a3343;
    --alignment-label-bg: #1a2232;
    --alignment-cell-bg: #0f172a;
    --alignment-table-bg: #0b1220;
    --alignment-text: #e5e7eb;
    --alignment-match-bg: #183828;
    --alignment-mismatch-bg: #4a1f1f;
    --alignment-insertion-bg: #1b2a45;
    --alignment-deletion-bg: #4b2f1b;
  }
}

:global(:root[data-theme="dark"]) .alignment-wrappers {
  --alignment-border: #2a3343;
  --alignment-label-bg: #1a2232;
  --alignment-cell-bg: #0f172a;
  --alignment-table-bg: #0b1220;
  --alignment-text: #e5e7eb;
  --alignment-match-bg: #183828;
  --alignment-mismatch-bg: #4a1f1f;
  --alignment-insertion-bg: #1b2a45;
  --alignment-deletion-bg: #4b2f1b;
}

:global(html.dark) .alignment-wrappers {
  --alignment-border: #2a3343;
  --alignment-label-bg: #1a2232;
  --alignment-cell-bg: #0f172a;
  --alignment-table-bg: #0b1220;
  --alignment-text: #e5e7eb;
  --alignment-match-bg: #183828;
  --alignment-mismatch-bg: #4a1f1f;
  --alignment-insertion-bg: #1b2a45;
  --alignment-deletion-bg: #4b2f1b;
}

.alignment-wrappers.alignment-dark {
  --alignment-border: #2a3343;
  --alignment-label-bg: #1a2232;
  --alignment-cell-bg: #0f172a;
  --alignment-table-bg: #0b1220;
  --alignment-text: #e5e7eb;
  --alignment-match-bg: #183828;
  --alignment-mismatch-bg: #4a1f1f;
  --alignment-insertion-bg: #1b2a45;
  --alignment-deletion-bg: #4b2f1b;
}
  </style>
