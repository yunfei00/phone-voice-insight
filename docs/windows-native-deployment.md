# Windows 原生部署、启动与日常运维手册

适用项目：Phone Voice Insight（PVI）  
维护日期：2026-12-12  
适用场景：公司 Windows 主机直接运行 Python / Node.js，已有 PostgreSQL、Redis 及历史采集数据，不使用 WSL 或 Docker 运行应用。

> **已有数据的环境：不要重新初始化数据库，不要覆盖 .env，不要切换 SQLite，不要清空 Redis 队列。** 本手册以本机访问为默认，实际数据库名称、账号、端口和 Redis 安装方式以当前部署为准。

## 1. 总共需要几个服务？

| 序号 | 服务 | 默认端口 | 作用 | 启动方式 |
| --- | --- | --- | --- | --- |
| 1 | PostgreSQL | 5432 | 帖子、回复、历史任务、用户及 AI 配置 | 已有 Windows 服务或现有数据库实例 |
| 2 | Redis 或现有兼容服务 | 6379 | 消息队列、缓存、任务结果 | 已有 Windows 服务或现有 Redis 实例 |
| 3 | Django API | 8000 | 页面接口、采集任务创建与恢复、AI 助手 | PowerShell 窗口 A |
| 4 | Celery Worker | 无独立 HTTP 端口 | 执行采集、分析和后台任务 | PowerShell 窗口 B |
| 5 | Celery Beat | 无独立 HTTP 端口 | 定时采集、任务巡检和异常恢复 | PowerShell 窗口 C |
| 6 | Vue / Vite | 5173 | 用户界面 | PowerShell 窗口 D |

完整系统共六个服务；若 PostgreSQL 与 Redis 已作为系统服务运行，只需另外打开四个应用终端。Worker 和 Beat 是两个不同的进程，不应省略 Beat，也不要同时运行两个 Beat。外部 AI API 不属于这六个本机服务；若模型在本机运行，还需单独启动对应模型服务。

启动顺序：PostgreSQL → Redis → Django → Worker → Beat → 前端。只更新应用时，不必重启数据库及 Redis。

## 2. 首次准备（已经部署过的机器可跳过安装）

使用 PowerShell，先进入**现有** Git 工作目录。例如：

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
git rev-parse --show-toplevel
git remote -v
git branch --show-current
git rev-parse --short HEAD
```

上述路径仅为示例，替换为实际目录，不要因此重新克隆一套工程。推荐 Python 3.12（仓库支持 >=3.12,<3.15）、uv、Node.js 22 及 Git。检查工具：

```powershell
git --version
uv --version
node --version
npm --version
```

首次安装依赖或升级依赖时，在仓库根目录执行：

```powershell
Push-Location backend
uv sync --frozen
if ($LASTEXITCODE -ne 0) { throw 'Backend dependency installation failed' }
Pop-Location

Push-Location frontend
npm ci
if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed' }
Pop-Location
```

不必手动激活虚拟环境；后端统一通过 uv run 使用项目依赖。公司网络访问 Git/npm/PyPI 受限时，使用公司批准的代理或软件源，不关闭 TLS 校验。

原有 scripts/setup.ps1 和 scripts/dev.ps1 包含 Docker 操作，不是本手册的原生 Windows 启动入口。不要在现有数据库环境中误执行 Docker 初始化。

## 3. 检查根目录 .env（配置只维护一份）

Django 的 base.py 自动读取仓库根目录 .env。PowerShell 进程中已有同名环境变量时优先使用进程变量，因此四个应用窗口必须使用同一个仓库和一致的配置。

```powershell
Test-Path .env
notepad .env
```

已有环境：保留原文件。只有全新部署且 .env 不存在时，才执行 Copy-Item .env.example .env，并完成实际配置后启动。Docker 示例中的 postgres、redis 服务名一般不能用于 Windows 本机直连。

下面是本机数据库/Redis 和本地浏览器访问的配置示例。逐项核对并修改必要字段，不要整段覆盖当前文件：

```dotenv
APP_ENV=development
DEBUG=true
ALLOWED_HOSTS=localhost,127.0.0.1
CSRF_TRUSTED_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
CORS_ALLOWED_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
SESSION_COOKIE_SECURE=false
CSRF_COOKIE_SECURE=false
TIME_ZONE=Asia/Shanghai

POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=5432
POSTGRES_DB=phone_voice_insight
POSTGRES_USER=pvi
# POSTGRES_PASSWORD 保留实际数据库密码

REDIS_HOST=127.0.0.1
REDIS_PORT=6379
REDIS_DB=0
REDIS_URL=redis://127.0.0.1:6379/0
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/1
```

- 上面的库名、用户、端口、Redis DB 编号只是默认示例。与现场已有配置不同的，保留现场值；有 Redis 密码时保留已配置的认证 URL，不在聊天或日志中公开。
- SECRET_KEY、AI_CREDENTIAL_ENCRYPTION_KEY、AI_API_KEY、AI_BASE_URL、AI_MODEL、AI Provider 及私有服务白名单保持原样。更换加密密钥可能导致已保存的 AI 凭据无法解密。
- HONOR_SHARED_COLLECTION_AUTHORIZED 仅在已取得源站授权时设置为 true。不要绕过访问控制、验证码或限流。
- 原生运行使用 config.settings.development，不是 config.settings.local；后者会切换到 SQLite 并启用同步任务模式。
- 上述 HTTP / DEBUG 配置只适用于受控本机开发/内部验证。不要直接暴露到公网；正式多人访问需另行设置 HTTPS、访问控制及正式部署方案。
- 前端开发模式的 Vite 代理默认转发 /api 到 http://127.0.0.1:8000；本手册统一使用该同源访问方式。不要混用 Docker 生产 /phone/ 路径。
- .env 修改后应重启 Django、Worker、Beat。前端涉及 VITE_ 变量时也重启。不要把 .env 或密码备份提交到 Git。

## 4. 启动 PostgreSQL 与 Redis

### 4.1 先查看现有服务，不要重复安装

```powershell
Get-Service | Where-Object {
    $_.Name -match 'postgres|redis|memurai' -or
    $_.DisplayName -match 'postgres|redis|memurai'
} | Format-Table Status,Name,DisplayName -AutoSize

Test-NetConnection 127.0.0.1 -Port 5432
Test-NetConnection 127.0.0.1 -Port 6379
```

如果使用远程数据库/Redis 或非默认端口，替换为实际 .env 中的主机和端口。如果 TCP 已通，先确认连接的是原实例，不要另开第二个实例。

若现有服务处于 Stopped，以管理员身份打开 PowerShell，使用上一条命令得到的真实 Name 启动。例如（名字必须自行替换）：

```powershell
Start-Service -Name '实际的PostgreSQL服务名'
Start-Service -Name '实际的Redis服务名'
```

没有 Windows 服务的 Redis/兼容服务，继续使用现场原有安装目录及启动命令，保留原配置、认证和持久化路径。不要下载来源不明的 Windows Redis 二进制，也不要因本手册而迁移现有 Redis。

### 4.2 数据库备份与 pgvector

首次升级前，以及涉及迁移的每次升级前，使用现有 PostgreSQL 版本匹配的 pg_dump，做可验证的数据库备份。下列示例需改成实际主机、端口、用户和数据库名；若命令不在 PATH，使用已安装 PostgreSQL 的 bin 目录。

```powershell
$backupDir = Join-Path $env:USERPROFILE 'PVI-backup'
New-Item -ItemType Directory -Force $backupDir | Out-Null
$backupFile = Join-Path $backupDir ("pvi-" + (Get-Date -Format yyyyMMdd-HHmmss) + ".dump")
pg_dump -h 127.0.0.1 -p 5432 -U pvi -d phone_voice_insight -W -Fc -f $backupFile
if ($LASTEXITCODE -ne 0) { throw 'Database backup failed' }
pg_restore --list $backupFile
```

备份命令中的 -W 会交互式要求密码。不要把密码放进命令历史。备份目录应限制访问；清单可读取不等于完成恢复演练，重要升级应在独立测试库验证恢复。

当前项目的 RAG 迁移需要 PostgreSQL 的 pgvector 扩展。仓库 Docker 参考使用 PostgreSQL 17 + pgvector 0.8.7；Windows 原生需要管理员确认现有 PostgreSQL 已安装与其主版本匹配的扩展。如出现 vector.control 缺失、CREATE EXTENSION 权限不足等，先解决数据库依赖再迁移；不要删除旧数据库、强行重建或跨主版本直接替换数据目录。

## 5. 依次启动四个应用进程

每一个窗口都从**同一实际仓库根目录**开始。PowerShell 环境变量是窗口级的，不能只在某一个窗口设置 Django 配置后假定其他窗口自动继承。以下命令适用于根目录 .env 已正确设置、PostgreSQL/Redis 已启动的情况。

### 窗口 A：Django 后端（8000）

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
Set-Location backend
$env:DJANGO_SETTINGS_MODULE = 'config.settings.development'
uv run python manage.py check
if ($LASTEXITCODE -ne 0) { throw 'Django check failed' }
uv run python manage.py migrate --noinput
if ($LASTEXITCODE -ne 0) { throw 'Database migration failed' }
uv run python manage.py runserver 127.0.0.1:8000 --noreload
```

看到 Starting development server at http://127.0.0.1:8000/ 后，保持窗口运行。--noreload 避免额外的自动重载子进程，升级时必须明确关闭并重启。

迁移会处理当前代码新增的数据库结构，而不是清空原表。只在已有备份且其他应用写入任务已停止时执行升级迁移。已有管理员账号沿用，不必每次创建。全新库才用 uv run python manage.py createsuperuser。

也可使用仓库现有 .\scripts\backend.ps1，但该脚本会硬编码本地 Redis URL 并默认 PostgreSQL 端口 5432；现场 Redis 有密码或使用不同主机/端口时，优先用上述命令及原 .env。

### 窗口 B：Celery Worker（实际执行采集）

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
Set-Location backend
$env:DJANGO_SETTINGS_MODULE = 'config.settings.development'
uv run celery -A config worker --loglevel=INFO --pool=solo --concurrency=1 --hostname=worker@%h
```

应看到 worker ready、registered tasks、Redis connected 等启动信息；启动横幅中的 transport/result 应指向原 Redis。Worker 必须保持运行，否则点击采集后只会等待队列。

Windows 原生使用 solo 单进程兼容方式，不直接照搬 Linux 的 prefork。Celery 官方不承诺 Windows 平台支持；solo 忙于长任务时可能暂时不回复 inspect ping，也可能延迟其他任务；不能假设 Linux 的软/硬超时机制均有效。因此保留项目自身的检查点、租约和安全停止机制。不自动扩大 Worker 数量或并发。

### 窗口 C：Celery Beat（定时调度与恢复巡检）

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
Set-Location backend
$env:DJANGO_SETTINGS_MODULE = 'config.settings.development'
uv run celery -A config beat --loglevel=INFO --scheduler django_celery_beat.schedulers:DatabaseScheduler
```

看到 beat: Starting 等信息后保持运行。配置中的 reconcile_collection_tasks 每 30 秒调度一次；Worker 启动也会提交一次巡检。若 Worker 正忙或消息队列不可用，实际巡检可能延迟。Beat 不是采集执行进程，不可替代 Worker。

### 窗口 D：Vue 前端（5173）

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
Set-Location frontend
$env:VITE_PUBLIC_BASE = '/'
$env:VITE_API_BASE_URL = '/api/v1'
$env:VITE_PROXY_TARGET = 'http://127.0.0.1:8000'
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

浏览器打开 http://127.0.0.1:5173/ 。保持窗口运行。--strictPort 防止 5173 被占用时悄悄改为 5174。只有需要公司局域网访问并经管理员批准时，才调整绑定地址、防火墙及允许来源；不要把开发服务直接暴露到互联网。

## 6. 启动完成验收（另开 PowerShell 检查窗口）

### 6.1 API 与数据库/Redis

```powershell
Invoke-RestMethod 'http://127.0.0.1:8000/api/v1/health/'
Invoke-RestMethod 'http://127.0.0.1:5173/api/v1/health/'
```

两条命令都应返回 service=phone-voice-insight-backend，status=ok，database=ok，redis=ok。HTTP 200 本身不代表数据库健康；必须查看返回字段。第二条验证前端代理是否指向正确后端。

### 6.2 Worker

```powershell
Set-Location 'D:\code_2026\phone-voice-insight\backend'
$env:DJANGO_SETTINGS_MODULE = 'config.settings.development'
uv run celery -A config inspect ping --timeout=10
```

空闲时应返回 pong；solo 正在执行任务时可能超时，结合 Worker 日志和任务心跳判断，不要仅凭一次超时强杀 Worker。Beat 日志应出现周期调度信息，且只有一个 Beat 进程。

### 6.3 功能检查

打开页面登录后，确认产品、历史帖子、任务 ID、原始数据数量与升级前一致；检查采集入口配置、原有 AI 配置、实时任务状态。不要为测试而新建完整全量任务。优先恢复已有任务或在授权范围内进行小规模测试。AI 测试使用已有模型配置并确认公司网络连接，可能产生模型费用。

## 7. 日常更新 main 代码（最常用流程）

1. 采集页面先暂停当前任务，等待状态变为 PAUSED 且 Worker 确认保存进度。若必须切换到更早的历史任务，停止当前任务并确认 CANCELLED。不要反复创建新全量任务。
2. 确认没有仍需运行的关键 AI 或其他后台任务。先 Ctrl+C 停 Beat（防止新调度），再正常关闭 Worker（等待当前任务退出），再停止 Django 和前端。不要全局结束 python.exe 或 node.exe。
3. 数据库与 Redis 保持运行；备份 .env 和数据库。检查代码工作区：

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
git status --short
git branch --show-current
git fetch origin
git log -1 --oneline origin/main
```

如果有本地未提交修改，先确认并妥善保存，不使用 git reset --hard 或 git clean -fd。工作区干净后：

```powershell
git switch main
git pull --ff-only origin main
git rev-parse --short HEAD
git log -1 --oneline
```

4. 按第 2 节同步依赖；按第 5 节启动 Django（含必要迁移）、Worker、Beat、前端。所有应用窗口均使用同一工作目录的新源码。
5. 按第 6 节做健康检查与历史数据检查，再恢复任务。

代码更新不会自动更新已运行的 Python 进程、Worker 或已编译的静态前端。只重启 Worker 或只刷新浏览器，不等于更新所有应用。若现场另有反向代理/静态站点，需确认真实流量指向新进程和新构建产物。

## 8. 常见故障：从哪里排查？

| 现象 | 优先检查 |
| --- | --- |
| 页面打不开 | 前端窗口、5173 监听、浏览器 URL |
| API 请求失败/502 | Django 窗口、8000 监听、Vite 代理 |
| database=error | PostgreSQL 服务、端口、密码、库名、杀毒软件事件日志 |
| redis=error | Redis 服务、认证、URL、队列 DB |
| 等待中/等待调度 | Worker 是否 ready、Beat 是否运行、是否存在同来源任务、Redis 是否一致 |
| 任务停止后长时间 STOPPING | Worker 日志、心跳和来源租约；确认旧执行确已终止，按页面恢复保护处理 |
| CANCELLED 不允许执行 | 实际 Django 可能仍是旧代码；查看第 9 节 |
| 扫描进度重新为 0 | 检查任务 ID、采集断点和是否误建全量任务；不要立刻重复创建 |
| BLOCKED_PERMISSION_PAGE | 单帖子权限错误应按新版逻辑跳过并记录链接；若入口/整站受限、403/429 或验证码则保留停止保护，不尝试绕过 |
| AI 调用失败 | Django/Worker 的实际 AI 配置、网络、授权的代理、超时、模型名；不能以浏览器可访问推断 Worker 也能访问 |

当任务等待调度时，先看等待原因及同一来源是否有另一个任务占用。重启导致的失联会通过租约、心跳与巡检恢复；当前源码的恢复宽限为 3 分钟，巡检间隔为 30 秒，但运行负载与消息队列可造成额外延迟。不要手工把数据库中的任务状态改成 RUNNING/PENDING，也不要清空 Redis。

## 9. 重点：排查“当前状态 CANCELLED 不允许执行”

此提示曾由旧版 Django run 接口直接返回，即使前端已经出现继续采集按钮，也不代表后端已更新。PR #37 已引入符合条件的历史任务恢复逻辑，但实际部署仍需验证。先执行：

```powershell
Set-Location 'D:\code_2026\phone-voice-insight'
git rev-parse --short HEAD
git log -1 --oneline
Select-String -Path .\backend\apps\collection\views.py -Pattern '该历史任务不具备安全续采条件','等待从历史检查点恢复'
```

应能找到新版相关逻辑。仅凭源码存在还不能证明正在运行的服务已使用它。再检查实际端口的 PID 和命令行：

```powershell
Get-NetTCPConnection -State Listen -LocalPort 8000,5173 |
    Select-Object LocalAddress,LocalPort,OwningProcess
$owners = Get-NetTCPConnection -State Listen -LocalPort 8000,5173 |
    Select-Object -ExpandProperty OwningProcess -Unique
Get-CimInstance Win32_Process |
    Where-Object { $_.ProcessId -in $owners } |
    Select-Object ProcessId,Name,ExecutablePath,CommandLine
```

确认真实监听者，不要盲目终止进程；正常关闭旧窗口，再使用第 5 节命令从同一目录启动。若需终止残留进程，先确认具体 PID 与项目归属。检查浏览器开发者工具 Network 中 run/ 请求地址、响应体与状态码，确认不是另一个旧后端实例。禁止在截图中暴露 Cookie、Token、Authorization 或 API Key。

新版的历史续采流程：

1. 停止新产生的重复扫描任务，确认 CANCELLED。
2. 打开同一采集入口的运行历史。
3. 选择真正已采集一半且保存了扫描记录的原任务。
4. 点击继续采集。符合续采条件时任务编号保持不变，恢复原 checkpoint 和未完成帖子；若仍处于 discovery 阶段，仅从其已保存的扫描位置继续。
5. 如果返回“该历史任务不具备安全续采条件”，检查入口是否有效、是否改过范围/URL、是否存在有效扫描清单、是否已有更新的成功任务。不要绕过限制或删除旧数据。

若仍然报错，记录任务编号、当前 Git 提交、Django 和 Worker 日志、HTTP 状态与脱敏响应体，供进一步定位。

## 10. 停止与长期运行说明

正常停机先在页面暂停采集并确认检查点，然后按 Beat → Worker → Django → 前端顺序关闭。数据库、Redis 可继续作为系统服务运行。只有需要关闭整个主机或维护基础设施时，才在确认应用停止后按现场运维规范停止 Redis、PostgreSQL。

日常需要四个终端保持运行；关闭终端或注销 Windows 可能结束应用进程。长期无人值守可另行制定 Windows 服务/任务计划、日志轮转、自动启动及健康监控方案，不要同时保留手工启动与服务启动的重复实例。

## 11. 启动命令速查

前提：在正确的项目目录中，根目录 .env 已配置，数据库及 Redis 已启动，依赖已安装并完成必要迁移。以下四行分别在对应目录的独立 PowerShell 窗口执行，后端三个窗口统一设置 DJANGO_SETTINGS_MODULE=config.settings.development。

| 窗口 | 工作目录 | 命令 |
| --- | --- | --- |
| A | backend | uv run python manage.py runserver 127.0.0.1:8000 --noreload |
| B | backend | uv run celery -A config worker --loglevel=INFO --pool=solo --concurrency=1 --hostname=worker@%h |
| C | backend | uv run celery -A config beat --loglevel=INFO --scheduler django_celery_beat.schedulers:DatabaseScheduler |
| D | frontend | npm run dev -- --host 127.0.0.1 --port 5173 --strictPort（先设置第 5 节三个 VITE 变量） |

浏览器：http://127.0.0.1:5173/  
健康检查：http://127.0.0.1:8000/api/v1/health/  

## 12. 依据和验证边界

本手册依据仓库 README、.env.example、scripts/backend.ps1、backend/config/settings/base.py、backend/config/celery.py、backend/config/urls.py、frontend/vite.config.ts、docker-compose.prod.yml 和现有采集恢复逻辑编写。Windows Celery 限制参考 [Celery FAQ](https://docs.celeryq.dev/en/stable/faq.html) 和 [Worker 指南](https://docs.celeryq.dev/en/latest/userguide/workers.html)。

本机服务名称、实际安装路径、数据库凭据、Redis 安装方式和公司 AI 网络未取得现场确认。本文提供经源码核对的启动流程，而不是已完成公司 Windows 实机验收的证明。PR #37 合并时应用 CI 尚未全部通过；本文只增加运维文档，不代表该代码问题已修复。部署应保留可回滚的备份和原有配置。
