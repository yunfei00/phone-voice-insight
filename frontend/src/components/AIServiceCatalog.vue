<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import axios from 'axios'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  deleteAIModelService,
  getAIModelServices,
  getAIServiceModels,
  importAIServiceModels,
  saveAIModelService,
} from '@/api'
import type { AIModelService, AIModelServicePayload, AssistantModelProfile } from '@/types/api'

const props = defineProps<{ profiles: AssistantModelProfile[] }>()
const emit = defineEmits<{ refresh: []; edit: [profile: AssistantModelProfile]; personal: [] }>()
const services = ref<AIModelService[]>([])
const selectedId = ref<number>()
const search = ref('')
const modelSearch = ref('')
const saving = ref(false)
const saveError = ref('')
const loading = ref(false)
const discovery = ref(false)
const importing = ref(false)
const importOpen = ref(false)
const available = ref<string[]>([])
const selectedModels = ref<string[]>([])
const manual = ref('')
const importSearch = ref('')
const selectedService = computed(() =>
  services.value.find((service) => service.id === selectedId.value),
)
const filteredServices = computed(() =>
  services.value.filter((service) =>
    (service.name + ' ' + service.base_url).toLowerCase().includes(search.value.toLowerCase()),
  ),
)
const models = computed(() =>
  props.profiles.filter((item) => item.service_id === selectedId.value && selectedId.value != null),
)
const legacy = computed(() => props.profiles.filter((item) => !item.service_id))
const visibleModels = computed(() =>
  models.value.filter((item) =>
    (item.model + ' ' + item.name).toLowerCase().includes(modelSearch.value.toLowerCase()),
  ),
)
const existing = computed(() => new Set(models.value.map((item) => item.model)))
const visibleAvailable = computed(() =>
  available.value.filter((name) => name.toLowerCase().includes(importSearch.value.toLowerCase())),
)
const selectable = computed(() =>
  visibleAvailable.value.filter((name) => !existing.value.has(name)),
)
const form = reactive<AIModelServicePayload>({
  name: '',
  provider: 'openai_compatible',
  base_url: '',
  api_key: '',
  name_prefix: '',
  ollama_keep_alive: '10m',
  ollama_num_ctx: 0,
  is_active: true,
  thinking_mode: '',
  temperature: 0,
  timeout_seconds: 60,
  max_output_tokens: 1500,
})

function choose(service?: AIModelService): void {
  saveError.value = ''
  selectedId.value = service?.id
  modelSearch.value = ''
  Object.assign(
    form,
    service
      ? {
          name: service.name,
          provider: service.provider,
          base_url: service.base_url,
          api_key: '',
          name_prefix: service.name_prefix,
          ollama_keep_alive: service.ollama_keep_alive ?? '10m',
          ollama_num_ctx: service.ollama_num_ctx ?? 0,
          is_active: service.is_active,
          thinking_mode: service.thinking_mode,
          temperature: Number(service.temperature),
          timeout_seconds: service.timeout_seconds,
          max_output_tokens: service.max_output_tokens,
        }
      : {
          name: '',
          provider: 'openai_compatible',
          base_url: '',
          api_key: '',
          name_prefix: '',
          ollama_keep_alive: '10m',
          ollama_num_ctx: 0,
          is_active: true,
          thinking_mode: '',
          temperature: 0,
          timeout_seconds: 60,
          max_output_tokens: 1500,
        },
  )
}

async function load(): Promise<void> {
  loading.value = true
  try {
    services.value = await getAIModelServices()
    choose(services.value.find((item) => item.id === selectedId.value) || services.value[0])
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '读取模型服务失败')
  } finally {
    loading.value = false
  }
}

function serviceError(error: unknown, fallback: string): string {
  if (!axios.isAxiosError(error)) return error instanceof Error ? error.message : fallback
  const response = error.response?.data
  const data = response?.detail && typeof response.detail === 'object' ? response.detail : response
  const labels: Record<string, string> = {
    base_url: 'API 地址',
    name: '服务名称',
    provider: '接口类型',
    api_key: 'API Key',
    ollama_keep_alive: '驻留策略',
    ollama_num_ctx: '上下文长度',
    temperature: 'Temperature',
    timeout_seconds: '请求超时',
    max_output_tokens: '输出 Tokens',
    thinking_mode: '思考模式',
    detail: '',
    non_field_errors: '',
  }
  if (data && typeof data === 'object') {
    const messages = Object.entries(labels).flatMap(([field, label]) => {
      const value: unknown = data[field]
      const errors = Array.isArray(value) ? value : [value]
      return errors
        .filter((item): item is string => typeof item === 'string')
        .map((item) => (label ? label + '：' + item : item))
    })
    if (messages.length) return messages.join('；')
  }
  return error.response?.status
    ? fallback + '（HTTP ' + error.response.status + '）'
    : fallback + '，请检查网络连接'
}

async function save(): Promise<void> {
  saveError.value = ''
  if (!form.name.trim() || !form.base_url.trim()) {
    ElMessage.warning('请输入服务名称及 API 地址')
    return
  }
  saving.value = true
  try {
    const payload = { ...form, name: form.name.trim(), base_url: form.base_url.trim() }
    if (!payload.api_key) delete payload.api_key
    const result = await saveAIModelService(payload, selectedId.value)
    selectedId.value = result.id
    await load()
    emit('refresh')
    ElMessage.success('服务配置已保存')
  } catch (error) {
    saveError.value = serviceError(error, '保存服务失败')
    ElMessage.error(saveError.value)
  } finally {
    saving.value = false
  }
}

async function remove(): Promise<void> {
  const id = selectedId.value
  if (!id || models.value.length) return
  try {
    await ElMessageBox.confirm('确定删除此空服务？', '删除服务', { type: 'warning' })
  } catch {
    return
  }
  try {
    await deleteAIModelService(id)
    selectedId.value = undefined
    await load()
    emit('refresh')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '删除服务失败')
  }
}

function openImport(): void {
  available.value = []
  selectedModels.value = []
  manual.value = ''
  importSearch.value = ''
  importOpen.value = true
}

async function discover(): Promise<void> {
  if (!selectedId.value) return
  discovery.value = true
  try {
    available.value = await getAIServiceModels(selectedId.value)
    ElMessage.success(`获取到 ${available.value.length} 个模型`)
  } catch (error) {
    ElMessage.warning(serviceError(error, '获取模型列表失败，请手动输入'))
  } finally {
    discovery.value = false
  }
}

function toggleAll(checked: unknown): void {
  const names = new Set(selectedModels.value)
  for (const model of selectable.value) {
    if (checked) names.add(model)
    else names.delete(model)
  }
  selectedModels.value = [...names]
}

const toImport = computed(() =>
  [
    ...new Set([
      ...selectedModels.value,
      ...manual.value.split(/\r?\n/).map((name) => name.trim()),
    ]),
  ].filter((name) => name && !existing.value.has(name)),
)

async function submitImport(): Promise<void> {
  if (!selectedId.value || !toImport.value.length) return
  if (toImport.value.length > 200) {
    ElMessage.warning('每批最多添加200个模型')
    return
  }
  importing.value = true
  try {
    const result = await importAIServiceModels(selectedId.value, toImport.value)
    importOpen.value = false
    ElMessage.success(
      `新增 ${result.created.length} 个模型，跳过 ${result.skipped.length} 个重复模型`,
    )
    await load()
    emit('refresh')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '导入模型失败')
  } finally {
    importing.value = false
  }
}
onMounted(load)
</script>

<template>
  <div v-loading="loading" class="service-layout">
    <section class="panel service-nav">
      <div class="catalog-header">
        <h2>模型服务</h2>
        <el-button type="primary" @click="choose()">新增服务</el-button>
      </div>
      <el-input v-model="search" clearable placeholder="搜索服务名称或地址" />
      <div class="service-list">
        <button
          v-for="service in filteredServices"
          :key="service.id"
          class="service-row"
          :class="{ active: service.id === selectedId }"
          @click="choose(service)"
        >
          <strong>{{ service.name }}</strong
          ><span
            >{{ profiles.filter((profile) => profile.service_id === service.id).length }} 个模型 ·
            {{ service.is_active ? '启用' : '停用' }}</span
          >
        </button>
        <el-empty v-if="!filteredServices.length" :image-size="48" description="暂无模型服务" />
      </div>
      <el-divider />
      <el-button @click="emit('personal')">个人默认模型</el-button>
      <div v-if="legacy.length" class="legacy-list">
        <p>未分组的旧模型</p>
        <el-button v-for="profile in legacy" :key="profile.id" @click="emit('edit', profile)">{{
          profile.name
        }}</el-button>
      </div>
    </section>
    <section class="panel service-detail">
      <div class="catalog-header">
        <h2>{{ selectedService?.name || '新增模型服务' }}</h2>
        <el-tag v-if="selectedService" :type="selectedService.is_active ? 'success' : 'info'">{{
          selectedService.is_active ? '启用' : '停用'
        }}</el-tag>
      </div>
      <el-alert v-if="saveError" :title="saveError" type="error" :closable="false" show-icon />
      <p v-if="form.provider === 'ollama'">
        填写 Ollama 服务根地址，例如
        http://192.168.1.100:11434。保存无需模型名称；保存后批量获取模型列表。内网地址须加入后端受信任白名单。
      </p>
      <el-form label-position="top">
        <div class="service-grid">
          <el-form-item label="服务名称"
            ><el-input v-model="form.name" maxlength="80"
          /></el-form-item>
          <el-form-item label="模型名称前缀（选填）"
            ><el-input v-model="form.name_prefix" maxlength="60" placeholder="例如 5090"
          /></el-form-item>
          <el-form-item label="接口类型"
            ><el-select v-model="form.provider" :disabled="Boolean(models.length)">
              <el-option label="OpenAI 兼容" value="openai_compatible" /><el-option
                label="Ollama"
                value="ollama"
              /> </el-select
          ></el-form-item>
          <el-form-item label="API 地址"
            ><el-input v-model="form.base_url" placeholder="http://192.168.x.x:11434"
          /></el-form-item>
          <el-form-item v-if="form.provider !== 'ollama'" label="API Key">
            <el-input
              v-model="form.api_key"
              type="password"
              show-password
              autocomplete="new-password"
              :placeholder="selectedService?.api_key_masked || '请输入 Key'"
            />
          </el-form-item>
          <el-form-item v-if="form.provider === 'ollama'" label="默认模型驻留策略">
            <el-select v-model="form.ollama_keep_alive">
              <el-option label="空闲10分钟后卸载" value="10m" />
              <el-option label="空闲30分钟后卸载" value="30m" />
              <el-option label="空闲1小时后卸载" value="1h" />
              <el-option label="永久常驻" value="-1" />
              <el-option label="使用后立即卸载" value="0" />
              <el-option label="跟随服务器默认" value="default" />
            </el-select>
          </el-form-item>
          <el-form-item v-if="form.provider === 'ollama'" label="默认上下文长度">
            <el-select v-model="form.ollama_num_ctx">
              <el-option label="跟随服务器默认" :value="0" />
              <el-option
                v-for="size in [4096, 8192, 16384, 32768, 65536]"
                :key="size"
                :label="String(size)"
                :value="size"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="启用服务"><el-switch v-model="form.is_active" /></el-form-item>
        </div>
        <el-collapse
          ><el-collapse-item title="新增模型默认参数">
            <div class="service-grid">
              <el-form-item label="思考模式"
                ><el-select v-model="form.thinking_mode"
                  ><el-option label="默认" value="" /><el-option
                    label="启用"
                    value="enabled" /><el-option label="禁用" value="disabled" /></el-select
              ></el-form-item>
              <el-form-item label="请求超时（秒）"
                ><el-input-number v-model="form.timeout_seconds" :min="10" :max="300"
              /></el-form-item>
              <el-form-item label="Temperature"
                ><el-input-number v-model="form.temperature" :min="0" :max="2" :step="0.1"
              /></el-form-item>
              <el-form-item label="最大输出 Tokens"
                ><el-input-number v-model="form.max_output_tokens" :min="128" :max="32768"
              /></el-form-item>
            </div> </el-collapse-item
        ></el-collapse>
        <div class="catalog-header">
          <el-button type="primary" :loading="saving" @click="save">保存服务</el-button>
          <el-button
            v-if="selectedService"
            :disabled="Boolean(models.length)"
            type="danger"
            plain
            @click="remove"
            >删除空服务</el-button
          >
        </div>
      </el-form>
      <el-divider />
      <div class="catalog-header">
        <h3>服务下的模型 · {{ models.length }}</h3>
        <el-button type="primary" :disabled="!selectedId" @click="openImport"
          >批量添加模型</el-button
        >
      </div>
      <el-input v-model="modelSearch" clearable placeholder="搜索模型" />
      <el-table :data="visibleModels" max-height="380" empty-text="暂无模型，保存服务后可批量添加">
        <el-table-column prop="name" label="显示名称" min-width="150" />
        <el-table-column prop="model" label="实际模型" min-width="130" />
        <el-table-column label="能力" width="85">
          <template #default="{ row }">
            <el-tag :type="row.supports_vision ? 'success' : 'info'">
              {{ row.supports_vision ? '视觉' : '文本' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90"
          ><template #default="{ row }">{{
            row.is_active ? '启用' : '停用'
          }}</template></el-table-column
        >
        <el-table-column label="操作" width="86"
          ><template #default="{ row }"
            ><el-button link type="primary" @click="emit('edit', row)">编辑</el-button></template
          ></el-table-column
        >
      </el-table>
    </section>
    <el-dialog v-model="importOpen" title="批量添加模型" width="min(680px, 94vw)">
      <el-button :loading="discovery" @click="discover">获取服务端模型列表</el-button>
      <el-input v-model="importSearch" clearable placeholder="搜索可用模型" />
      <el-checkbox
        :model-value="
          selectable.length > 0 && selectable.every((name) => selectedModels.includes(name))
        "
        @change="toggleAll"
        >全选当前未添加模型</el-checkbox
      >
      <div class="import-list">
        <el-checkbox-group v-model="selectedModels">
          <div v-for="name in visibleAvailable" :key="name">
            <el-checkbox :value="name" :disabled="existing.has(name)"
              >{{ name }} {{ existing.has(name) ? '（已添加）' : '' }}</el-checkbox
            >
          </div>
        </el-checkbox-group>
      </div>
      <p>也可手动输入实际模型名，每行一个。</p>
      <el-input v-model="manual" type="textarea" :rows="4" placeholder="model-a&#10;model-b" />
      <p>
        显示名称预览：{{
          toImport
            .slice(0, 3)
            .map((name) =>
              selectedService?.name_prefix ? selectedService.name_prefix + ' - ' + name : name,
            )
            .join('、')
        }}
      </p>
      <template #footer
        ><el-button @click="importOpen = false">取消</el-button
        ><el-button
          type="primary"
          :loading="importing"
          :disabled="!toImport.length"
          @click="submitImport"
          >添加 {{ toImport.length }} 个模型</el-button
        ></template
      >
    </el-dialog>
  </div>
</template>

<style scoped>
.service-layout {
  display: grid;
  grid-template-columns: minmax(200px, 260px) minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}
.service-nav,
.service-detail {
  min-width: 0;
}
.catalog-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin: 12px 0;
  flex-wrap: wrap;
}
.service-list,
.legacy-list {
  max-height: 440px;
  overflow-y: auto;
  margin-top: 12px;
}
.service-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 100%;
  text-align: left;
  padding: 12px;
  border: 1px solid var(--el-border-color);
  background: transparent;
  border-radius: 6px;
  margin-bottom: 6px;
  color: inherit;
  cursor: pointer;
  overflow-wrap: anywhere;
}
.service-row.active {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary);
}
.service-row span {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.service-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 18px;
}
.import-list {
  max-height: 280px;
  overflow-y: auto;
}
.legacy-list .el-button {
  display: block;
  margin: 6px 0;
}
@media (max-width: 900px) {
  .service-layout,
  .service-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .service-list {
    max-height: 240px;
  }
}
</style>
