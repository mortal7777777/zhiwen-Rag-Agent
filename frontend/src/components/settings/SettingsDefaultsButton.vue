<template>
  <button
    type="button"
    class="settings-defaults-link"
    :disabled="busy"
    :title="title"
    @click="$emit('click')"
  >
    {{ label }}
  </button>
</template>

<script setup>
defineProps({
  label: { type: String, default: '使用默认值' },
  title: { type: String, default: '清除本页保存过的覆盖项，恢复默认值' },
  busy: { type: Boolean, default: false },
})
defineEmits(['click'])
</script>
