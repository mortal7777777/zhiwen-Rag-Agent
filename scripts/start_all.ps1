# 知问 ZhiWen 一键启动：检查/启动 核心依赖（MySQL）+ 后端 + 前端，就绪后打开浏览器
# 扩展服务（OpenSearch / OCR Worker）由后端启动后按「设置 → 扩展」开关自行拉起。
# 用法：双击根目录 start_all.bat；或 powershell -ExecutionPolicy Bypass -File scripts\start_all.ps1 [-NoBrowser] [-WithSearch]
# SearXNG 默认不拉起（可选组件）：需要自托管联网搜索时加 -WithSearch，
# 会尝试启动 Docker Desktop 并启动/创建本地 searxng 容器。
param(
    [switch]$NoBrowser,
    [switch]$Stop,
    [switch]$KeepMCP,
    [switch]$WithSearch
)
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot   # 仓库根（本脚本位于 scripts/ 下）

if ($Stop) {
    # 显式转发 -KeepMCP：非 advanced 脚本会把未声明的命名参数静默吞进 $args，
    # 不声明就会出现“想保留 MCP 却被清理”。
    & (Join-Path $PSScriptRoot 'stop_all.ps1') -KeepMCP:$KeepMCP
    exit 0
}

# OpenSearch / OCR Worker 不再由本脚本无条件启动：后端启动后由 extension_supervisor
# 按「设置 → 扩展」的能力开关自行拉起（关闭知识库不主动拉起/停止 OpenSearch）。

function Test-Port([int]$Port) {
    # 优先用 Get-NetTCPConnection（同时覆盖 IPv4/IPv6；vite dev 只监听 ::1 的坑）
    try {
        $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($conn) { return $true }
    } catch { }
    # 回退：直接 TCP 连接（127.0.0.1 与 ::1 都试）
    foreach ($addr in @('127.0.0.1', '::1')) {
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $client.Connect($addr, $Port)
            $client.Close()
            return $true
        } catch { }
    }
    return $false
}

function Wait-Port([int]$Port, [int]$Seconds) {
    for ($i = 0; $i -lt $Seconds; $i++) {
        if (Test-Port $Port) { return $true }
        Start-Sleep -Seconds 1
    }
    return (Test-Port $Port)
}

function Wait-Health([string]$Url, [int]$Seconds, $Proc = $null) {
    for ($i = 0; $i -lt $Seconds; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            if ($resp.StatusCode -eq 200) { return $true }
        } catch { }
        # 进程已退出就别再干等：绑定失败/导入错误会在数秒内结束
        if ($Proc -and $Proc.HasExited) { return $false }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Get-PortPids([int]$Port) {
    # 与 stop_all.ps1 同口径：Get-NetTCPConnection 优先，netstat 兜底
    $found = @()
    try {
        $found += Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess
    } catch { }
    if (-not $found) {
        try {
            $lines = netstat -ano | Select-String (":$Port\s+\S+\s+LISTENING\s+(\d+)")
            foreach ($m in $lines) { $found += [int]$m.Matches[0].Groups[1].Value }
        } catch { }
    }
    return @($found | Sort-Object -Unique)
}

function Get-ProcessCommandLine([int]$ProcId) {
    $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $ProcId) -ErrorAction SilentlyContinue
    if ($proc) { return [string]$proc.CommandLine }
    return ''
}

function Test-BackendProcess([int]$ProcId) {
    # 覆盖两种启动方式：uvicorn app.main:app（本脚本/restart_backend）与 python run.py（reload）
    $cmd = Get-ProcessCommandLine $ProcId
    return [bool]($cmd -match 'app\.main:app' -or $cmd -match '(^|[\s"])run\.py([\s"]|$)')
}

function Test-FrontendProcess([int]$ProcId) {
    $cmd = Get-ProcessCommandLine $ProcId
    if (-not $cmd) { return $false }
    $frontendRoot = Join-Path $root 'frontend'
    return [bool]($cmd -match 'vite' -and $cmd.IndexOf($frontendRoot, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
}

function Test-ZhiwenBackendPort([int[]]$Pids) {
    foreach ($procId in $Pids) { if (Test-BackendProcess $procId) { return $true } }
    # 命令行拿不到时退回 /api/health 指纹（本项目的 health 必带 instance_lock）
    try {
        $resp = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/api/health' -UseBasicParsing -TimeoutSec 3
        $data = $resp.Content | ConvertFrom-Json
        if ($data.PSObject.Properties.Match('instance_lock').Count -gt 0) { return $true }
    } catch { }
    return $false
}

function Test-SearxngHealth([string]$BaseUrl) {
    # 绕过系统代理（Clash 运行时会把 localhost 也接管）：WebRequest 的 Proxy 置空
    try {
        $req = [System.Net.HttpWebRequest]::Create($BaseUrl.TrimEnd('/') + '/healthz')
        $req.Proxy = $null
        $req.Timeout = 3000
        $resp = $req.GetResponse()
        $ok = ([int]$resp.StatusCode -eq 200)
        $resp.Close()
        return $ok
    } catch { return $false }
}

function Test-DockerEngine {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { return $false }
    docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Get-SearxngContainer {
    # 只认名称/镜像含 searxng 的容器（与设置页「启动容器」同一白名单口径）
    $lines = @(docker ps -a --format '{{.Names}}|{{.Image}}|{{.Status}}' 2>$null)
    foreach ($line in $lines) {
        $parts = $line -split '\|'
        if ($parts.Count -lt 3) { continue }
        $name = $parts[0].Trim()
        $image = $parts[1].Trim()
        if (-not ($name -match '(?i)searxng' -or $image -match '(?i)searxng')) { continue }
        $status = $parts[2].Trim()
        return [pscustomobject]@{
            Name = $name
            Image = $image
            Status = $status
            Running = $status.StartsWith('Up', [System.StringComparison]::OrdinalIgnoreCase)
        }
    }
    return $null
}

Write-Host ''
Write-Host '========== 知问 ZhiWen 一键启动 ==========' -ForegroundColor Cyan

# ---------- 0/5 环境预检（缺什么先说清楚，避免后面的超时提示误导排查）----------
# 解释器探测顺序同 pre-commit 钩子：ZHIWEN_PYTHON > 仓库根 .zhiwen-python > 默认路径
$Python = if ($env:ZHIWEN_PYTHON) { $env:ZHIWEN_PYTHON }
    elseif (Test-Path (Join-Path $root '.zhiwen-python')) {
        # -Encoding UTF8：PS 5.1 默认按 ANSI 读，含中文的解释器路径会乱码
        (Get-Content (Join-Path $root '.zhiwen-python') -First 1 -Encoding UTF8).Trim()
    } else { 'D:\conda_envs\pytorch_env\python.exe' }
$backendOk = $true
$frontendOk = $true
if (-not (Test-Path $Python)) {
    $backendOk = $false
    Write-Host ('[0/4] 后端环境     : Python 解释器不存在：' + $Python) -ForegroundColor Red
    Write-Host '      处理：设置环境变量 ZHIWEN_PYTHON，或编辑仓库根 .zhiwen-python 指向本机 python.exe' -ForegroundColor DarkGray
} else {
    & $Python -c 'import fastapi, uvicorn' 2>$null
    if ($LASTEXITCODE -ne 0) {
        $backendOk = $false
        Write-Host '[0/4] 后端环境     : 依赖未安装（缺 fastapi / uvicorn）' -ForegroundColor Red
        Write-Host ('      处理：' + $Python + ' -m pip install -r ' + (Join-Path $root 'backend\requirements.txt')) -ForegroundColor DarkGray
    } else {
        Write-Host '[0/4] 后端环境     : 就绪（Python + 依赖）' -ForegroundColor Green
    }
}
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    $frontendOk = $false
    Write-Host '[0/4] 前端环境     : 未找到 node（前端需要 Node.js 18+）' -ForegroundColor Red
} elseif (-not (Test-Path (Join-Path $root 'frontend\node_modules'))) {
    $frontendOk = $false
    Write-Host '[0/4] 前端环境     : 依赖未安装（frontend\node_modules 不存在）' -ForegroundColor Red
    Write-Host '      处理：cd frontend 后运行 npm install' -ForegroundColor DarkGray
} else {
    Write-Host '[0/4] 前端环境     : 就绪（node + 依赖）' -ForegroundColor Green
}

# ---------- 1/5 MySQL（3306）----------
if (Test-Port 3306) {
    Write-Host '[1/4] MySQL        : 已运行 (3306)' -ForegroundColor Green
} else {
    # 服务名按机器不同（MySQL93 / MySQL80 / MySQL），自动探测第一个 MySQL* 服务
    $mysqlService = Get-Service -Name 'MySQL*' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($mysqlService) {
        Write-Host ('[1/4] MySQL        : 未运行，尝试启动服务 ' + $mysqlService.Name + ' ...') -ForegroundColor Yellow
        try {
            Start-Service -Name $mysqlService.Name -ErrorAction Stop
        } catch {
            Write-Host ('      启动失败（可能需要管理员权限）：' + $_.Exception.Message) -ForegroundColor Red
        }
        if (Wait-Port 3306 30) { Write-Host '      MySQL 已就绪' -ForegroundColor Green }
        else { Write-Host ('      MySQL 未就绪：请手动启动（services.msc -> ' + $mysqlService.Name + '）') -ForegroundColor Red }
    } else {
        Write-Host '[1/4] MySQL        : 未运行，且未找到 MySQL* 服务；请手动启动（services.msc）' -ForegroundColor Red
    }
}

# ---------- 2/4 SearXNG（8888，可选；默认不拉起）----------
# 默认只报告状态：SearXNG 需要 Docker Desktop（Windows 只能容器/WSL 跑），
# 为日常开发平白拉起一个虚拟机不划算。需要时加 -WithSearch，或走设置页
# 「联网搜索 → 启动容器」按需启动。
# 若环境变量显式配置 WEB_SEARCH_PROVIDER=searxng，则自动按 -WithSearch 处理
# （设置页 DB 里的 provider 无法在启动前廉价读取；运行时另有降级链兜底）。
if (-not $WithSearch -and ($env:WEB_SEARCH_PROVIDER -eq 'searxng')) {
    Write-Host '[2/4] SearXNG      : 检测到 WEB_SEARCH_PROVIDER=searxng，自动启用 -WithSearch' -ForegroundColor DarkYellow
    $WithSearch = $true
}
if (Test-Port 8888) {
    if (Test-SearxngHealth 'http://127.0.0.1:8888') {
        Write-Host '[2/4] SearXNG      : 已运行 (8888)' -ForegroundColor Green
    } else {
        Write-Host '[2/4] SearXNG      : 8888 已监听但 /healthz 不可达（可能不是 SearXNG 或地址不同）' -ForegroundColor DarkYellow
    }
} elseif (-not $WithSearch) {
    Write-Host '[2/4] SearXNG      : 未启动（可选组件；需要时用 -WithSearch 或设置页「启动容器」）' -ForegroundColor DarkGray
} elseif (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host '[2/4] SearXNG      : 跳过 - 未安装 Docker Desktop（官方仅支持 Docker/Linux 原生；可改用 DuckDuckGo）' -ForegroundColor DarkYellow
} else {
    Write-Host '[2/4] SearXNG      : -WithSearch，检查 Docker 引擎 ...' -ForegroundColor Yellow
    if (-not (Test-DockerEngine)) {
        Write-Host '      引擎未运行，尝试启动 Docker Desktop（最长约 120 秒）...' -ForegroundColor Yellow
        docker desktop start --timeout 120 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            # 旧版 CLI 没有 desktop 子命令：直接拉起 Desktop 进程，再轮询引擎
            $desktopExe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
            if (Test-Path $desktopExe) { Start-Process -FilePath $desktopExe }
        }
        for ($i = 0; $i -lt 120; $i++) {
            if (Test-DockerEngine) { break }
            Start-Sleep -Seconds 1
        }
    }
    if (-not (Test-DockerEngine)) {
        Write-Host '      Docker 引擎未就绪：请手动启动 Docker Desktop 后重试（或改用 DuckDuckGo）' -ForegroundColor Red
    } else {
        $container = Get-SearxngContainer
        if ($container -and $container.Running) {
            Write-Host ('      SearXNG 容器 ' + $container.Name + ' 已在运行，等待实例就绪 ...') -ForegroundColor Yellow
        } elseif ($container) {
            Write-Host ('      启动 SearXNG 容器 ' + $container.Name + ' ...') -ForegroundColor Yellow
            docker start $container.Name 2>$null | Out-Null
        } else {
            Write-Host '      未找到 searxng 容器，按固定模板创建（首次需拉取镜像，可能较慢）...' -ForegroundColor Yellow
            $runArgs = @(
                'run', '-d', '--name', 'zhiwen-searxng',
                '-p', '8888:8888',
                '-e', 'SEARXNG_PORT=8888',
                '-e', 'SEARXNG_BIND_ADDRESS=0.0.0.0:8888',
                '-e', 'SEARXNG_LIMITER=false'
            )
            # 仓库内 settings.yml 预置了 JSON 格式与 limiter: false（官方镜像默认会 403）
            $settingsPath = Join-Path $root 'searxng\settings.yml'
            if (Test-Path $settingsPath) {
                $runArgs += @('-v', ($settingsPath + ':/etc/searxng/settings.yml:ro'))
            }
            $image = if ($env:ZHIWEN_SEARXNG_IMAGE) { $env:ZHIWEN_SEARXNG_IMAGE } else { 'searxng/searxng:latest' }
            $runArgs += $image
            & docker @runArgs 2>$null | Out-Null
        }
        $ready = $false
        for ($i = 0; $i -lt 60; $i++) {
            if ((Test-Port 8888) -and (Test-SearxngHealth 'http://127.0.0.1:8888')) { $ready = $true; break }
            Start-Sleep -Seconds 1
        }
        if ($ready) {
            Write-Host '      SearXNG 已就绪（http://localhost:8888）' -ForegroundColor Green
        } else {
            Write-Host '      SearXNG 未在 60 秒内就绪：docker logs zhiwen-searxng 查看原因，或改用 DuckDuckGo' -ForegroundColor Red
        }
    }
}

# ---------- 4/5 后端（8000）----------
if (-not $backendOk) {
    Write-Host '[3/4] 后端 FastAPI : 跳过（环境预检未通过，见 [0/4]）' -ForegroundColor Red
} elseif (Test-Port 8000) {
    $portPids = Get-PortPids 8000
    if (Test-ZhiwenBackendPort $portPids) {
        Write-Host '[3/4] 后端 FastAPI : 已运行 (8000)' -ForegroundColor Green
        Write-Host '      提示：改过后端代码请执行 backend\restart_backend.ps1 重启' -ForegroundColor DarkGray
    } else {
        Write-Host ('[3/4] 后端 FastAPI : 8000 被其他程序占用（PID ' + ($portPids -join ', ') + '），未启动') -ForegroundColor Red
        Write-Host '      处理：先释放 8000（或换端口）后再运行本脚本' -ForegroundColor DarkGray
    }
} else {
    Write-Host '[3/4] 后端 FastAPI : 启动中（127.0.0.1:8000）...' -ForegroundColor Yellow
    # 读取 backend\.env.local（与 run.py / restart_backend.ps1 约定一致：只补缺失键）
    $envFile = Join-Path $root 'backend\.env.local'
    if (Test-Path $envFile) {
        foreach ($line in Get-Content $envFile -Encoding UTF8) {
            $t = $line.Trim()
            if (-not $t -or $t.StartsWith('#') -or -not $t.Contains('=')) { continue }
            $k, $v = $t.Split('=', 2)
            $k = $k.Trim()
            $v = $v.Trim().Trim('"').Trim("'")
            if ($k -and -not (Test-Path "env:$k")) { Set-Item -Path "env:$k" -Value $v }
        }
    }
    foreach ($key in @('DEEPSEEK_API_KEY', 'SENSENOVA_API_KEY')) {
        if (-not (Test-Path "env:$key")) {
            $val = [Environment]::GetEnvironmentVariable($key, 'User')
            if ($val) { Set-Item -Path "env:$key" -Value $val }
        }
    }
    # 默认只绑本机：个人服务器对外访问请走 Docker/Tailscale/Caddy，
    # 不要把 8000 直接暴露到局域网/公网（Agent 带文件与命令工具）。
    try {
        $backendProc = Start-Process -FilePath $Python `
            -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000' `
            -WorkingDirectory (Join-Path $root 'backend') -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $root 'backend\uvicorn.out.log') `
            -RedirectStandardError (Join-Path $root 'backend\uvicorn.err.log') `
            -PassThru -ErrorAction Stop
    } catch {
        $backendProc = $null
        Write-Host ('      启动失败：' + $_.Exception.Message) -ForegroundColor Red
    }
    if ($backendProc) {
        if (Wait-Health 'http://127.0.0.1:8000/api/health' 90 $backendProc) {
            Write-Host '      后端已就绪（扩展服务由后端按开关自行拉起；RAG 模型在后台预热）' -ForegroundColor Green
        } elseif ($backendProc.HasExited) {
            Write-Host ('      后端进程已退出（exit code ' + $backendProc.ExitCode + '），错误见 backend\uvicorn.err.log') -ForegroundColor Red
        } else {
            Write-Host '      后端启动超时，请查看 backend\uvicorn.err.log' -ForegroundColor Red
        }
    }
}

# ---------- 4/4 前端（5173）----------
if (-not $frontendOk) {
    Write-Host '[4/4] 前端 Vite    : 跳过（环境预检未通过，见 [0/4]）' -ForegroundColor Red
} elseif (Test-Port 5173) {
    $portPids = Get-PortPids 5173
    $isOurs = $false
    foreach ($procId in $portPids) { if (Test-FrontendProcess $procId) { $isOurs = $true; break } }
    if ($isOurs) {
        Write-Host '[4/4] 前端 Vite    : 已运行 (5173)' -ForegroundColor Green
    } else {
        Write-Host ('[4/4] 前端 Vite    : 5173 被其他程序占用（PID ' + ($portPids -join ', ') + '），未启动') -ForegroundColor Red
        Write-Host '      处理：先释放 5173（或换端口）后再运行本脚本' -ForegroundColor DarkGray
    }
} else {
    Write-Host '[4/4] 前端 Vite    : 启动中（新窗口；关闭该窗口即停止前端）...' -ForegroundColor Yellow
    Start-Process -FilePath 'cmd.exe' -ArgumentList '/k', 'title ZhiWen Frontend && npm run dev' `
        -WorkingDirectory (Join-Path $root 'frontend')
    if (Wait-Port 5173 45) { Write-Host '      前端已就绪' -ForegroundColor Green }
    else { Write-Host '      前端启动超时，请看新打开的窗口输出' -ForegroundColor Red }
}

# OpenSearch / OCR Worker：由后端 extension_supervisor 按能力开关在后台拉起，
# 本脚本不再无条件启动（核心模式不会拉起任何扩展服务）。

# 历史残留检测：只统计“无主”MCP 进程（父进程已消失）。
# Claude Code 等外部工具自己的 MCP 进程父进程健在，不能算残留，更不能提示去清理。
try {
    $mcpPattern = '@playwright/mcp|@upstash/context7-mcp|mcp-mermaid|excalidraw-mcp|firecrawl-mcp|arxiv-mcp-server'
    $mcpOrphans = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        if (-not ($_.CommandLine -and $_.CommandLine -match $mcpPattern)) { return $false }
        $parentId = [int]$_.ParentProcessId
        if ($parentId -le 0) { return $false }
        -not (Get-CimInstance Win32_Process -Filter ("ProcessId=" + $parentId) -ErrorAction SilentlyContinue)
    })
    if ($mcpOrphans.Count -gt 0) {
        Write-Host ('[提示] 检测到 ' + $mcpOrphans.Count + ' 个无主 MCP 进程（上次后端强杀残留）；清理：stop_all.bat') -ForegroundColor DarkYellow
    }
} catch { }

Write-Host '==========================================' -ForegroundColor Cyan
if ($NoBrowser) {
    Write-Host '（已跳过打开浏览器）' -ForegroundColor DarkGray
} elseif (Test-Port 5173) {
    Start-Process 'http://localhost:5173'
    Write-Host '已在浏览器打开 http://localhost:5173' -ForegroundColor Cyan
} else {
    Write-Host '（前端未就绪，未打开浏览器；请看前端窗口输出）' -ForegroundColor DarkYellow
}
Write-Host '完成：本窗口可关闭。' -ForegroundColor Cyan
Write-Host '注意：关闭本窗口不会停止后端（扩展服务由后端按其开关管理；前端在独立窗口）。' -ForegroundColor DarkYellow
Write-Host '停止全部服务：start_all.bat -Stop  或  stop_all.bat' -ForegroundColor DarkGray
