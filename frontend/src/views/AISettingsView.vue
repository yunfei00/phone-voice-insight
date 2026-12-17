<script setup lang="ts">
import type { FormInstance, FormRules } from 'element-plus'
import { ElDialog, ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'

import {
  getPersonalAIConfiguration,
  getAssistantModels,
  getAssistantAvailableModels,
  discoverAssistantModels,
  createAssistantModel,
  deleteAssistantModel,
  updateAssistantModel,
  testAssistantModel,
  selectAssistantModel,
  selectStructuredModel,
  getOllamaModels,
  savePersonalAIConfiguration,
  testPersonalAIConfiguration,
} from '@/api'
import type {
  AIConfigurationPayload,
  AssistantModelList,
  AssistantModelPoolConfig,
  AssistantModelProfile,
  StructuredModelPoolConfig,
} from '@/types/api'
import { useAuthStore } from '@/stores/auth'
import AIServiceCatalog from '@/components/AIServiceCatalog.vue'

const auth = useAuthStore()
const assistantModels = ref<AssistantModelList>()
const selectedProfileId = ref<number | null>(null)
const tab = ref('services')
const editorOpen = ref(false)
const automaticName = ref(false)
const supportsVision = ref(false)
function modelSupportsVision(id: number): boolean {
  return Boolean(assistantModels.value?.results.find((item) => item.id === id)?.supports_vision)
}
const ollamaKeepAlive = ref<AssistantModelProfile['ollama_keep_alive']>('')
const ollamaNumCtx = ref<number | null>(null)
const managedProfile = computed(
  () =>
    assistantModels.value?.results.find((item) => item.id === selectedProfileId.value)
      ?.service_id != null,
)
const assistantSelection = ref<number[]>([])
const assistantOptions = reactive<Record<number, AssistantModelPoolConfig>>({})
function syncAssistantOptions(ids: number[]): void {
  for (const id of ids) {
    assistantOptions[id] ??= { model_id: id, priority: (ids.indexOf(id) + 1) * 10 }
  }
}
function assistantModelName(id: number): string {
  return assistantModels.value?.results.find((item) => item.id === id)?.name || String(id)
}
function assistantCoolingDown(id: number): boolean {
  return Boolean(
    assistantModels.value?.assistant_models?.find((item) => item.model_id === id)?.cooling_down,
  )
}
const structuredSelection = ref<number[]>([])
const structuredOptions = reactive<Record<number, StructuredModelPoolConfig>>({})
const totalPoolConcurrency = computed(() =>
  structuredSelection.value.reduce((sum, id) => sum + (structuredOptions[id]?.concurrency ?? 1), 0),
)
function syncStructuredOptions(ids: number[]): void {
  for (const id of ids) {
    structuredOptions[id] ??= {
      model_id: id,
      concurrency: 1,
      requests_per_minute: 10,
      priority: 100,
    }
  }
}
const assigning = ref(false)
const loading = ref(false)
const saving = ref(false)
const testing = ref(false)
const discovering = ref(false)
const ollamaModels = ref<string[]>([])
const availableModels = ref<string[]>([])
const configured = ref(false)
const maskedKey = ref('')
const displayName = ref('')
const updatedAt = ref<string | null>(null)
const formRef = ref<FormInstance>()
const form = reactive<AIConfigurationPayload>({
  provider: 'openai_compatible',
  base_url: '',
  api_key: '',
  model: '',
  thinking_mode: '',
  timeout_seconds: 60,
  temperature: 0,
  max_output_tokens: 1500,
  is_active: true,
})
const rules: FormRules = {
  base_url: [
    { required: true, message: '请输入服务地址', trigger: 'blur' },
    { type: 'url', message: '请输入完整 URL，例如 https://api.deepseek.com', trigger: 'blur' },
  ],
  api_key: [
    {
      validator: (_rule, value: string, callback: (error?: Error) => void) => {
        callback(
          form.provider === 'ollama' || (configured.value && maskedKey.value) || value
            ? undefined
            : new Error('首次配置必须填写 API Key'),
        )
      },
      trigger: 'blur',
    },
  ],
  model: [{ required: true, message: '请输入模型名称', trigger: 'blur' }],
}

async function loadConfiguration(): Promise<void> {
  loading.value = true
  try {
    const configuration = await getPersonalAIConfiguration()
    Object.assign(form, {
      provider: configuration.provider === 'ollama' ? 'ollama' : 'openai_compatible',
      base_url: configuration.base_url,
      api_key: '',
      model: configuration.model === 'NOT_CONFIGURED' ? '' : configuration.model,
      thinking_mode: configuration.thinking_mode,
      timeout_seconds: configuration.timeout_seconds,
      temperature: Number(configuration.temperature),
      max_output_tokens: configuration.max_output_tokens,
      is_active: configuration.is_active,
    })
    configured.value = configuration.configured
    maskedKey.value = configuration.api_key_masked
    updatedAt.value = configuration.updated_at
  } finally {
    loading.value = false
  }
}

function editProfile(profile: AssistantModelProfile): void {
  automaticName.value = Boolean(profile.automatic_name)
  supportsVision.value = Boolean(profile.supports_vision)
  ollamaKeepAlive.value = profile.ollama_keep_alive ?? ''
  ollamaNumCtx.value = profile.ollama_num_ctx ?? null
  editorOpen.value = true
  availableModels.value = []
  displayName.value = profile.name
  selectedProfileId.value = profile.id
  configured.value = profile.api_key_configured
  maskedKey.value = profile.api_key_masked
  Object.assign(form, {
    provider: profile.provider,
    base_url: profile.base_url,
    api_key: '',
    model: profile.model,
    thinking_mode: profile.thinking_mode,
    timeout_seconds: profile.timeout_seconds,
    temperature: Number(profile.temperature),
    max_output_tokens: profile.max_output_tokens,
    is_active: profile.is_active,
  })
}

async function removeProfile(profile: AssistantModelProfile): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确定删除模型“${profile.name}”吗？删除后无法恢复，历史对话仍保留原有记录。`,
      '删除模型',
      { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await deleteAssistantModel(profile.id)
    if (selectedProfileId.value === profile.id) {
      editorOpen.value = false
      selectedProfileId.value = null
    }
    await loadAssistantModels()
    ElMessage.success('模型已删除')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '删除模型失败')
  }
}

async function removeSelectedProfile(): Promise<void> {
  const profile = assistantModels.value?.results.find((item) => item.id === selectedProfileId.value)
  if (profile) await removeProfile(profile)
}

async function choosePersonal(): Promise<void> {
  editorOpen.value = true
  availableModels.value = []
  displayName.value = ''
  selectedProfileId.value = null
  await loadConfiguration()
}

async function assignAssistantModel(): Promise<void> {
  if (!assistantSelection.value.length) {
    ElMessage.warning('至少选择一个智能助手模型')
    return
  }
  syncAssistantOptions(assistantSelection.value)
  if (
    assistantSelection.value.some(
      (id) =>
        !Number.isInteger(assistantOptions[id].priority) ||
        assistantOptions[id].priority < 1 ||
        assistantOptions[id].priority > 1000,
    )
  ) {
    ElMessage.warning('优先级必须为 1 至 1000 的整数')
    return
  }
  assigning.value = true
  try {
    await selectAssistantModel(assistantSelection.value.map((id) => ({ ...assistantOptions[id] })))
    await loadAssistantModels()
    ElMessage.success('智能助手模型池已更新，将按优先级自动故障切换')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '分配模型失败')
  } finally {
    assigning.value = false
  }
}

async function assignStructuredModel(): Promise<void> {
  if (!structuredSelection.value.length || totalPoolConcurrency.value > 32) {
    ElMessage.warning('至少选择一个模型，总并发不得超过32')
    return
  }
  syncStructuredOptions(structuredSelection.value)
  assigning.value = true
  try {
    await selectStructuredModel(
      structuredSelection.value.map((id) => ({ ...structuredOptions[id] })),
    )
    await loadAssistantModels()
    ElMessage.success('结构化分析模型池已更新，任务自动分配给可用模型')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '分配模型失败')
  } finally {
    assigning.value = false
  }
}

async function saveConfiguration(): Promise<boolean> {
  if (!(await formRef.value?.validate().catch(() => false))) {
    ElMessage.warning('请检查模型名称、服务地址等必填项')
    return false
  }
  saving.value = true
  try {
    const payload = { ...form }
    if (!payload.api_key) delete payload.api_key
    if (selectedProfileId.value !== null) {
      const profilePayload = {
        ...payload,
        name: displayName.value.trim() || payload.model.trim(),
        automatic_name: automaticName.value,
        supports_vision: supportsVision.value,
        ...(payload.provider === 'ollama'
          ? { ollama_keep_alive: ollamaKeepAlive.value, ollama_num_ctx: ollamaNumCtx.value }
          : {}),
      }
      const saved = selectedProfileId.value
        ? await updateAssistantModel(selectedProfileId.value, profilePayload)
        : await createAssistantModel(profilePayload)
      selectedProfileId.value = saved.id
      displayName.value = saved.name
      configured.value = saved.api_key_configured
      maskedKey.value = saved.api_key_masked
      form.api_key = ''
      await loadAssistantModels()
      ElMessage.success('模型已保存到统一模型库')
    } else {
      const saved = await savePersonalAIConfiguration(payload)
      configured.value = saved.configured
      maskedKey.value = saved.api_key_masked
      updatedAt.value = saved.updated_at
      form.api_key = ''
      ElMessage.success('个人默认模型已保存')
    }
    return true
  } catch (error) {
    ElMessage.error(
      error instanceof Error ? error.message : '保存模型失败，请检查服务地址及后端日志',
    )
    return false
  } finally {
    saving.value = false
  }
}

async function fetchAvailableModels(): Promise<void> {
  if (!form.base_url.trim()) {
    ElMessage.warning('请先填写模型服务地址')
    return
  }
  discovering.value = true
  try {
    availableModels.value = selectedProfileId.value
      ? await getAssistantAvailableModels(selectedProfileId.value)
      : await discoverAssistantModels({
          provider: form.provider,
          base_url: form.base_url.trim(),
          ...(form.api_key ? { api_key: form.api_key } : {}),
        })
    ollamaModels.value = form.provider === 'ollama' ? availableModels.value : []
    if (!availableModels.value.length) ElMessage.warning('服务已连接，但没有返回模型；仍可手动输入')
    else ElMessage.success(`已获取 ${availableModels.value.length} 个模型，请选择后保存`)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '获取模型列表失败，请检查后端连接')
  } finally {
    discovering.value = false
  }
}

async function discoverOllamaModels(): Promise<void> {
  if (form.provider !== 'ollama') return
  if (selectedProfileId.value !== null) {
    ElMessage.info('请先保存该模型，再使用连接测试验证本地 Ollama 服务')
    return
  }
  if (!form.base_url) {
    ElMessage.warning('请先填写 Ollama 服务地址')
    return
  }
  discovering.value = true
  try {
    await savePersonalAIConfiguration({ ...form, api_key: undefined } as AIConfigurationPayload)
    ollamaModels.value = (await getOllamaModels()).models
    if (!ollamaModels.value.length) ElMessage.warning('Ollama 可访问，但没有已安装的模型')
  } catch {
    ElMessage.error('无法读取 Ollama 模型，请确认服务地址可从 Docker 后端访问')
  } finally {
    discovering.value = false
  }
}

async function saveAndTest(): Promise<void> {
  if (!(await saveConfiguration())) return
  testing.value = true
  try {
    const result = selectedProfileId.value
      ? await testAssistantModel(selectedProfileId.value)
      : await testPersonalAIConfiguration()
    ElMessage.success(`连接成功：${result.model}，耗时 ${result.latency_ms} ms`)
  } finally {
    testing.value = false
  }
}

async function loadAssistantModels(): Promise<void> {
  if (auth.isAdmin) {
    assistantModels.value = await getAssistantModels()
    const assistantPool = assistantModels.value.assistant_models
    assistantSelection.value = assistantPool
      ? assistantPool.map((item) => item.model_id)
      : assistantModels.value.assistant_model_id
        ? [assistantModels.value.assistant_model_id]
        : []
    syncAssistantOptions(assistantSelection.value)
    for (const item of assistantPool || []) {
      assistantOptions[item.model_id] = { model_id: item.model_id, priority: item.priority }
    }
    const selected = assistantModels.value.structured_models || []
    structuredSelection.value = selected.length
      ? selected.map((item) => item.model_id)
      : assistantModels.value.structured_model_id
        ? [assistantModels.value.structured_model_id]
        : []
    syncStructuredOptions(structuredSelection.value)
    for (const item of selected) {
      structuredOptions[item.model_id] = {
        model_id: item.model_id,
        concurrency: item.concurrency,
        requests_per_minute: item.requests_per_minute,
        priority: item.priority,
      }
    }
  }
}

onMounted(() => {
  void loadConfiguration()
  void loadAssistantModels()
})
</script>

<template>
  <div v-loading="loading">
    <header class="page-header">
      <div>
        <h1 class="page-title">AI 配置 · 模型管理</h1>
        <p class="page-description">
          统一管理模型连接参数；结构化分析可启用多个模型并行处理，智能助手按优先级故障切换。
        </p>
      </div>
      <el-tag :type="configured ? 'success' : 'warning'">
        {{ configured ? '已配置' : '未配置' }}
      </el-tag>
    </header>

    <el-alert
      title="API Key 会加密保存，页面和接口只显示末四位；留空表示保留已保存的密钥。"
      type="info"
      show-icon
      :closable="false"
      class="notice"
    />

    <el-tabs v-if="auth.isAdmin" v-model="tab">
      <el-tab-pane label="模型服务管理" name="services" />
      <el-tab-pane label="结构化分析模型池" name="structured" />
      <el-tab-pane label="智能助手模型池" name="assistant" />
    </el-tabs>
    <AIServiceCatalog
      v-if="auth.isAdmin && tab === 'services'"
      :profiles="assistantModels?.results || []"
      @refresh="loadAssistantModels"
      @edit="editProfile"
      @personal="choosePersonal"
    />
    <section v-if="auth.isAdmin && tab === 'structured'" class="panel pool-panel">
      <h3>AI 结构化分析 / AI 任务中心使用模型</h3>
      <div class="model-actions">
        <el-select
          v-model="structuredSelection"
          multiple
          collapse-tags
          collapse-tags-tooltip
          placeholder="选择一个或多个分析模型"
          style="width: 100%"
          @change="syncStructuredOptions"
        >
          <el-option
            v-for="item in assistantModels?.results"
            :key="item.id"
            :label="`${item.name}（${item.model}）`"
            :value="item.id"
            :disabled="!item.is_active || item.service_active === false"
          />
        </el-select>
        <el-button type="primary" :loading="assigning" @click="assignStructuredModel"
          >保存分析模型池</el-button
        >
      </div>
      <p>有图任务优先分配视觉模型；不可用时仅分析已有文本。</p>
      <p>
        已选 {{ structuredSelection.length }} 个模型，总并发 {{ totalPoolConcurrency }}（上限32）。
      </p>
      <div v-for="id in structuredSelection" :key="id" class="pool-member-config">
        <template v-if="structuredOptions[id]">
          <strong>{{ assistantModels?.results.find((item) => item.id === id)?.name || id }}</strong>
          <el-tag v-if="modelSupportsVision(id)" type="success">视觉</el-tag>
          <el-tag v-else type="info">文本</el-tag>
          <label>
            并发数
            <el-input-number
              v-model="structuredOptions[id].concurrency"
              :min="1"
              :max="8"
              size="small"
            />
          </label>
          <label>
            每分钟请求上限
            <el-input-number
              v-model="structuredOptions[id].requests_per_minute"
              :min="1"
              :max="120"
              size="small"
            />
          </label>
        </template>
      </div>
    </section>
    <section v-if="auth.isAdmin && tab === 'assistant'" class="panel pool-panel">
      <h3>智能助手模型池</h3>
      <div class="model-actions">
        <el-select
          v-model="assistantSelection"
          multiple
          collapse-tags
          collapse-tags-tooltip
          placeholder="选择主模型和备用模型"
          style="width: 100%"
          @change="syncAssistantOptions"
        >
          <el-option
            v-for="item in assistantModels?.results"
            :key="item.id"
            :label="`${item.name}（${item.provider} · ${item.model}）`"
            :value="item.id"
            :disabled="!item.is_active || item.service_active === false"
          />
        </el-select>
        <el-button type="primary" :loading="assigning" @click="assignAssistantModel"
          >保存助手模型池</el-button
        >
      </div>
      <p>优先级数字越小越优先；相同优先级按选择顺序。失败模型暂时冷却 60 秒，后续自动恢复尝试。</p>
      <div v-for="id in assistantSelection" :key="id" class="pool-member-config">
        <template v-if="assistantOptions[id]">
          <strong>{{ assistantModelName(id) }}</strong>
          <label>
            优先级
            <el-input-number
              v-model="assistantOptions[id].priority"
              :min="1"
              :max="1000"
              :precision="0"
              size="small"
            />
          </label>
          <el-tag v-if="assistantCoolingDown(id)" type="warning">暂时冷却</el-tag>
        </template>
      </div>
    </section>
    <component
      :is="auth.isAdmin ? ElDialog : 'section'"
      v-model="editorOpen"
      class="panel settings-panel"
      width="min(760px, 94vw)"
      :title="selectedProfileId === null ? '个人默认模型' : '编辑模型'"
    >
      <h2 v-if="!auth.isAdmin">
        {{
          selectedProfileId === null
            ? '个人默认模型'
            : selectedProfileId === 0
              ? '新增模型'
              : '编辑模型'
        }}
      </h2>
      <el-form ref="formRef" :model="form" :rules="rules" label-position="top">
        <el-alert
          v-if="managedProfile"
          title="接口地址及 Key 由所属服务统一管理"
          type="info"
          :closable="false"
        />
        <el-form-item label="接口类型">
          <el-select v-model="form.provider" :disabled="managedProfile">
            <el-option label="OpenAI 兼容接口" value="openai_compatible" />
            <el-option label="本地 Ollama" value="ollama" />
          </el-select>
        </el-form-item>
        <el-form-item label="API 地址" prop="base_url">
          <el-input
            v-model="form.base_url"
            :disabled="managedProfile"
            :placeholder="
              form.provider === 'ollama'
                ? 'http://host.docker.internal:11434'
                : 'https://api.deepseek.com'
            "
          />
        </el-form-item>
        <el-form-item
          v-if="!managedProfile && form.provider !== 'ollama'"
          label="API Key"
          prop="api_key"
        >
          <el-input
            v-model="form.api_key"
            type="password"
            show-password
            autocomplete="new-password"
            :placeholder="maskedKey || '请输入 API Key'"
          />
        </el-form-item>
        <el-form-item v-if="managedProfile" label="自动命名（继承服务前缀）"
          ><el-switch v-model="automaticName"
        /></el-form-item>
        <el-form-item v-if="selectedProfileId !== null" label="显示名称（可选）">
          <el-input
            v-model="displayName"
            :disabled="managedProfile && automaticName"
            :placeholder="form.model || '默认使用实际模型名称'"
            maxlength="80"
          />
          <div class="field-hint">关闭自动命名后可单独修改显示名称，不影响实际模型标识。</div>
        </el-form-item>
        <el-form-item label="实际模型名称" prop="model">
          <el-select
            v-if="form.provider === 'ollama' || availableModels.length"
            v-model="form.model"
            filterable
            allow-create
            default-first-option
            placeholder="选择已安装模型或输入模型名称"
          >
            <el-option
              v-for="name in [...new Set([...ollamaModels, ...availableModels])]"
              :key="name"
              :label="name"
              :value="name"
            />
          </el-select>
          <el-input v-else v-model="form.model" placeholder="例如 deepseek-flash" />
          <el-button
            v-if="selectedProfileId !== null"
            :loading="discovering"
            @click="fetchAvailableModels"
            >获取模型列表</el-button
          >
          <el-button
            v-if="form.provider === 'ollama' && selectedProfileId === null"
            :loading="discovering"
            @click="discoverOllamaModels"
            >保存并获取本地模型列表</el-button
          >
        </el-form-item>
        <el-form-item v-if="selectedProfileId !== null" label="视觉能力（结构化分析）">
          <el-switch v-model="supportsVision" active-text="支持图片输入" inactive-text="纯文本" />
          <div class="field-hint">
            仅对支持图片输入的模型启用。附件图片可能发送到此模型服务（包括在线服务）。
          </div>
        </el-form-item>
        <div class="advanced-grid">
          <el-form-item label="思考模式">
            <el-select v-model="form.thinking_mode">
              <el-option label="跟随模型默认" value="" />
              <el-option label="启用" value="enabled" />
              <el-option label="禁用" value="disabled" />
            </el-select>
          </el-form-item>
          <el-form-item label="请求超时（秒）">
            <el-input-number v-model="form.timeout_seconds" :min="10" :max="300" />
          </el-form-item>
          <el-form-item label="Temperature">
            <el-input-number v-model="form.temperature" :min="0" :max="2" :step="0.1" />
          </el-form-item>
          <el-form-item label="最大输出 Tokens">
            <el-input-number v-model="form.max_output_tokens" :min="128" :max="32768" :step="128" />
          </el-form-item>
        </div>
        <div v-if="form.provider === 'ollama' && selectedProfileId !== null" class="advanced-grid">
          <el-form-item label="模型驻留策略">
            <el-select v-model="ollamaKeepAlive">
              <el-option label="继承服务默认（未分组默认10分钟）" value="" />
              <el-option label="空闲10分钟后卸载" value="10m" />
              <el-option label="空闲30分钟后卸载" value="30m" />
              <el-option label="空闲1小时后卸载" value="1h" />
              <el-option label="永久常驻" value="-1" />
              <el-option label="使用后立即卸载" value="0" />
              <el-option label="跟随服务器默认" value="default" />
            </el-select>
          </el-form-item>
          <el-form-item label="上下文长度">
            <el-select v-model="ollamaNumCtx" :empty-values="[]" :value-on-clear="null">
              <el-option label="继承服务默认" :value="null" />
              <el-option label="跟随服务器默认" :value="0" />
              <el-option
                v-for="size in [4096, 8192, 16384, 32768, 65536]"
                :key="size"
                :label="String(size)"
                :value="size"
              />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="启用配置">
          <el-switch v-model="form.is_active" />
        </el-form-item>
        <div class="actions">
          <el-button type="primary" :loading="saving" @click="saveConfiguration"
            >保存配置</el-button
          >
          <el-button :loading="testing" @click="saveAndTest">保存并测试连接</el-button>
          <el-button
            v-if="selectedProfileId !== null && selectedProfileId > 0"
            type="danger"
            plain
            @click="removeSelectedProfile"
            >删除模型</el-button
          >
        </div>
      </el-form>
      <p v-if="updatedAt && selectedProfileId === null" class="updated-at">
        最后更新：{{ new Date(updatedAt).toLocaleString() }}
      </p>
    </component>
  </div>
</template>

<style scoped>
.pool-panel {
  max-width: 1100px;
}
.pool-panel .pool-member-config {
  grid-template-columns: minmax(180px, 1fr) repeat(2, minmax(140px, 1fr));
  align-items: center;
}
@media (max-width: 760px) {
  .pool-panel .pool-member-config {
    grid-template-columns: 1fr;
  }
}

.pool-member-config {
  display: grid;
  gap: 8px;
  padding: 10px 0;
  border-bottom: 1px solid var(--el-border-color);
}
.pool-member-config label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.model-library {
  margin-bottom: 18px;
}
.model-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.notice {
  margin-bottom: 18px;
}
.settings-layout {
  display: grid;
  grid-template-columns: minmax(280px, 340px) minmax(0, 1fr);
  align-items: start;
  gap: 20px;
  max-width: 1440px;
}
.settings-layout.single-column {
  grid-template-columns: minmax(0, 920px);
}
.settings-panel {
  min-width: 0;
}
.model-library {
  position: sticky;
  top: 16px;
}
.model-library .model-actions {
  align-items: stretch;
  flex-direction: column;
}
.model-library .model-actions .el-button {
  margin-left: 0;
  width: 100%;
  justify-content: flex-start;
}
.model-library .model-actions .el-select {
  width: 100% !important;
}
.model-library .model-actions .el-button + .el-button {
  margin-left: 0;
}
.advanced-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0 22px;
}
.actions {
  display: flex;
  gap: 10px;
  margin-top: 10px;
}
.updated-at {
  margin: 20px 0 0;
  color: #8a93a5;
  font-size: 13px;
}
@media (max-width: 640px) {
  .advanced-grid {
    grid-template-columns: 1fr;
  }
  .actions {
    align-items: stretch;
    flex-direction: column;
  }
}
@media (max-width: 980px) {
  .settings-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .model-library {
    position: static;
  }
}
</style>
