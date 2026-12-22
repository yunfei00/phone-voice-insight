<script setup lang="ts">
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import api from '@/api/client'
import type { AssistantMessage } from '@/types/api'
const props = defineProps<{
  message: AssistantMessage
  conversation: string
  latest: boolean
  disabled: boolean
}>()
defineEmits<{ retry: [] }>()
const rating = ref(props.message.rating || {}),
  busy = ref(false)
const reasons = [
  '产品识别错误',
  '时间范围错误',
  '数据不准确',
  '没有理解问题',
  '上下文丢失',
  '缺少图表',
  '分析不够深入',
  '其他',
]
async function rate(value: string, reason = '') {
  if (busy.value) return
  busy.value = true
  try {
    rating.value = (
      await api.post('/assistant/conversations/' + props.conversation + '/rate/', {
        message: props.message.id,
        value: rating.value.value === value && rating.value.reason === reason ? 'clear' : value,
        reason,
      })
    ).data
  } finally {
    busy.value = false
  }
}
async function copy() {
  try {
    await navigator.clipboard.writeText(props.message.content)
    ElMessage.success('已复制回答')
  } catch {
    ElMessage.warning('浏览器未允许复制，请选择回答文字后复制')
  }
}
</script>
<template>
  <div class="actions">
    <button :disabled="busy" :aria-pressed="rating.value === 'up'" @click="rate('up')">满意</button>
    <el-dropdown trigger="click" @command="(reason: string) => rate('down', reason)">
      <button :disabled="busy" :aria-pressed="rating.value === 'down'">
        {{ rating.reason || '不满意' }}
      </button>
      <template #dropdown
        ><el-dropdown-menu
          ><el-dropdown-item v-for="r in reasons" :key="r" :command="r"
            >{{ r === rating.reason ? '取消评价 · ' : '' }}{{ r }}</el-dropdown-item
          ></el-dropdown-menu
        ></template
      >
    </el-dropdown>
    <button @click="copy">复制</button>
    <button v-if="latest" :disabled="disabled" @click="$emit('retry')">重新回答</button>
  </div>
</template>
<style scoped>
.actions {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 10px 0;
  flex-wrap: wrap;
}
button {
  border: none;
  background: transparent;
  color: #a6bdd2;
  cursor: pointer;
  font-size: 13px;
  padding: 4px 0;
}
button:hover,
button[aria-pressed='true'] {
  color: #42d6c6;
}
</style>
