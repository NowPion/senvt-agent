<script setup lang="ts">
import { computed } from 'vue';
import { renderReply } from './markdown';

const props = defineProps<{ content: string }>();
const html = computed(() => renderReply(props.content));
</script>

<template>
  <div class="response" v-html="html" />
</template>

<style scoped>
.response {
  width:fit-content;
  min-width:0;
  max-width:100%;
  padding:12px 16px;
  background:var(--soft);
  border-radius:20px 20px 20px 5px;
  line-height:1.68;
  overflow-wrap:anywhere;
}
.response:empty { display:none }
.response :deep(> * + *) { margin-top:.8em }
.response :deep(:is(h1,h2,h3,h4,h5,h6)) { font-weight:680; line-height:1.4; text-wrap:pretty }
.response :deep(h1) { font-size:1.22em }
.response :deep(h2) { font-size:1.14em }
.response :deep(h3) { font-size:1.06em }
.response :deep(:is(h1,h2,h3,h4,h5,h6):not(:first-child)) { margin-top:1.15em }
.response :deep(:is(h1,h2,h3,h4,h5,h6) + *) { margin-top:.4em }
.response :deep(strong) { font-weight:660 }
.response :deep(a) { color:var(--accent); text-decoration:underline; text-underline-offset:3px }
.response :deep(ul), .response :deep(ol) { padding-inline-start:1.6em }
.response :deep(ul) { list-style:disc }
.response :deep(ol) { list-style:decimal }
.response :deep(ul ul) { list-style:circle }
.response :deep(li + li), .response :deep(li > * + *), .response :deep(li > :is(ol,ul)) { margin-top:.32em }
.response :deep(li::marker) { color:var(--muted); font-weight:550 }
.response :deep(hr) { border:0; border-top:1px solid var(--line) }
.response :deep(blockquote) { border-inline-start:3px solid var(--accent); padding-inline-start:12px; color:var(--muted) }
.response :deep(code) { font: .9em/1.6 ui-monospace, 'SF Mono', Menlo, Consolas, monospace }
.response :deep(:not(pre) > code) { padding:.12em .35em; border-radius:6px; background:var(--fill); white-space:break-spaces }
.response :deep(pre), .response :deep(.table-scroll) { max-width:100%; overflow-x:auto; border-radius:12px; overscroll-behavior-x:contain }
.response :deep(pre) { padding:14px 16px; background:var(--code-bg); color:var(--code-fg); white-space:pre; overflow-wrap:normal; tab-size:4 }
.response :deep(.table-scroll) { background:var(--surface); border:1px solid var(--line) }
.response :deep(table) { min-width:100%; border-collapse:collapse; font-size:.93em; line-height:1.5; text-align:left }
.response :deep(th), .response :deep(td) { padding:9px 12px; vertical-align:top; min-width:6em; max-width:32em; overflow-wrap:break-word }
.response :deep(th) { background:var(--fill); font-weight:620 }
.response :deep(td) { border-top:1px solid var(--line) }
@media (max-width:767px) {
  .response { padding:12px; font-size:.9375rem }
  .response :deep(th), .response :deep(td) { padding:8px 10px }
}
</style>
