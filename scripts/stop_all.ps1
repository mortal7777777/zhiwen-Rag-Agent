# 停止 ZhiWen 本机服务：后端(8000) / OCR Worker(8090) / 前端(5173) / OpenSearch(9200)
# / SearXNG(Docker 可选) + 残留 MCP 子进程
# 用法：stop_all.bat  或  start_all.bat -Stop
# 注意：MySQL 是 Windows 服务，不在此脚本停止（Stop-Service MySQL93）
param(
    [switch]$KeepMCP
)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot   # 仓库根（本脚本位于 scripts/ 下）
$script:killedPids = @()

function Get-PortPids([int]$Port) {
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
    return ($found | Sort-Object -Unique)
}

function Stop-Tree([int]$ProcessId, [string]$Label) {
    if (-not $ProcessId) { return }
    Write-Host ("停止 " + $Label + " (PID " + $ProcessId + ") ...") -ForegroundColor Yellow
    & taskkill.exe /F /T /PID $ProcessId 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
    }
    $script:killedPids += [int]$ProcessId
}

function Get-ProcessCommandLine([int]$ProcId) {
    $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $ProcId) -ErrorAction SilentlyContinue
    if ($proc) { return [string]$proc.CommandLine }
    return ''
}

function Test-BackendProcess([int]$ProcId) {
    # 覆盖两种启动方式：uvicorn app.main:app（start_all/restart_backend）与 python run.py（reload）
    $cmd = Get-ProcessCommandLine $ProcId
    return [bool]($cmd -match 'app\.main:app' -or $cmd -match '(^|[\s"])run\.py([\s"]|$)')
}

function Test-FrontendProcess([int]$ProcId) {
    $cmd = Get-ProcessCommandLine $ProcId
    if (-not $cmd) { return $false }
    $frontendRoot = Join-Path $root 'frontend'
    return [bool]($cmd -match 'vite' -and $cmd.IndexOf($frontendRoot, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
}

function Test-OcrWorkerProcess([int]$ProcId) {
    return [bool]((Get-ProcessCommandLine $ProcId) -match 'paddle_ocr_worker\.py')
}

function Test-McpOwnedByKilled([int]$ProcId, [int[]]$KilledPids) {
    # 判定可清理：
    #   1) 直接父进程已不存在（真孤儿，如上次后端被杀后遗留）；
    #   2) 父链上出现本次刚停止的 PID（例如 backend → cmd → node，cmd 尚在但 backend 已杀）。
    # 注意：更高层祖先缺失是正常现象（explorer 重启后其父进程就没了），不能据此判孤儿，
    # 否则会把 Claude Code 等存活进程树里的 MCP 也误清掉。
    $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $ProcId) -ErrorAction SilentlyContinue
    if (-not $proc) { return $false }
    $parentId = [int]$proc.ParentProcessId
    $parent = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $parentId) -ErrorAction SilentlyContinue
    if (-not $parent) { return $true }
    $seen = @{}
    while ($parentId -gt 4 -and -not $seen.ContainsKey($parentId)) {
        if ($KilledPids -contains $parentId) { return $true }
        $seen[$parentId] = $true
        $parent = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $parentId) -ErrorAction SilentlyContinue
        if (-not $parent) { break }
        $parentId = [int]$parent.ParentProcessId
    }
    return $false
}

Write-Host ''
Write-Host '========== 知问 ZhiWen 停止服务 ==========' -ForegroundColor Cyan

# 后端：先杀进程树，MCP 的 npx/node/browser 子进程会跟着退出。
# 只杀命令行能确认属于本项目的进程（8000 被别的程序占用时不误杀）。
foreach ($procId in Get-PortPids 8000) {
    if (Test-BackendProcess $procId) {
        Stop-Tree $procId '后端 8000'
    } else {
        $cmd = Get-ProcessCommandLine $procId
        if ($cmd.Length -gt 120) { $cmd = $cmd.Substring(0, 120) + '...' }
        Write-Host ('8000 被非 ZhiWen 后端进程占用（PID ' + $procId + '），跳过：' + $cmd) -ForegroundColor DarkYellow
    }
}

# OCR Worker：PP-StructureV3 常驻服务（CPU 模型约 3-6GB 内存）
foreach ($procId in Get-PortPids 8090) {
    if (Test-OcrWorkerProcess $procId) {
        Stop-Tree $procId 'OCR Worker 8090'
    } else {
        Write-Host ('8090 被其他进程占用（PID ' + $procId + '），跳过') -ForegroundColor DarkYellow
    }
}

# 前端：先关掉 start_all 拉起的 "ZhiWen Frontend" 窗口（标题可确认），
# 再处理仍占用 5173 的进程（只杀命令行确认是本项目 frontend 的）
try {
    $frontendWindows = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq 'cmd.exe' -and $_.CommandLine -and $_.CommandLine -match 'ZhiWen Frontend'
    })
    foreach ($wnd in $frontendWindows) { Stop-Tree ([int]$wnd.ProcessId) '前端 cmd 窗口' }
} catch { }
foreach ($procId in Get-PortPids 5173) {
    if (Test-FrontendProcess $procId) {
        Stop-Tree $procId '前端 5173'
    } else {
        $cmd = Get-ProcessCommandLine $procId
        if ($cmd.Length -gt 120) { $cmd = $cmd.Substring(0, 120) + '...' }
        Write-Host ('5173 被非 ZhiWen 前端进程占用（PID ' + $procId + '），跳过：' + $cmd) -ForegroundColor DarkYellow
    }
}

# OpenSearch：9200 可能被别的 Java 占用，先核对命令行再杀
foreach ($procId in Get-PortPids 9200) {
    $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $procId) -ErrorAction SilentlyContinue
    if ($proc -and $proc.CommandLine -match 'opensearch') {
        Stop-Tree $procId 'OpenSearch 9200'
    } else {
        Write-Host ("9200 被非 OpenSearch 进程占用（PID " + $procId + "），跳过") -ForegroundColor DarkYellow
    }
}

# OpenSearch 的 cmd 启动器（Java 被停后可能还挂着）
try {
    $osLaunchers = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and $_.CommandLine -match 'opensearch\.bat'
    })
    foreach ($launcher in $osLaunchers) { Stop-Tree ([int]$launcher.ProcessId) 'OpenSearch 启动器' }
} catch { }

# SearXNG（可选，Docker 容器）：start_all 会 docker start 已有容器，这里对称停掉；
# 下次 start_all 会再拉起来。Docker 未运行时静默跳过。
if (Get-Command docker -ErrorAction SilentlyContinue) {
    try {
        $searxng = @(docker ps --format '{{.Names}} {{.Image}}' 2>$null | Select-String -Pattern 'searxng')
        foreach ($hit in $searxng) {
            $name = ($hit.ToString().Trim() -split '\s+')[0]
            if (-not $name) { continue }
            Write-Host ('停止 SearXNG 容器 ' + $name + ' ...') -ForegroundColor Yellow
            docker stop $name 2>$null | Out-Null
        }
    } catch { }
}

# 历史残留：上次后端被强杀后遗留的 MCP stdio 子进程。
# 只清理“无主”进程——父链断裂，或父链上出现本次刚停止的 PID；
# 父进程仍存活的（例如 Claude Code 自己的 @playwright/mcp）一律不动。
if (-not $KeepMCP) {
    $mcpPattern = '@playwright/mcp|@upstash/context7-mcp|mcp-mermaid|excalidraw-mcp|firecrawl-mcp|arxiv-mcp-server'
    try {
        $mcpProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and $_.CommandLine -match $mcpPattern
        })
        $cleaned = 0
        foreach ($proc in $mcpProcs) {
            $procId = [int]$proc.ProcessId
            if (Test-McpOwnedByKilled $procId $script:killedPids) {
                Stop-Tree $procId ("残留 MCP:" + $proc.Name)
                $cleaned++
            }
        }
        if ($cleaned -gt 0) {
            Write-Host ("已清理 " + $cleaned + " 个无主 MCP 进程") -ForegroundColor Green
        }
        $kept = $mcpProcs.Count - $cleaned
        if ($kept -gt 0) {
            Write-Host ("保留 " + $kept + " 个仍由存活父进程托管的 MCP 进程（如 Claude Code 自用）") -ForegroundColor DarkGray
        }
    } catch {
        Write-Host ('清理 MCP 残留失败：' + $_.Exception.Message) -ForegroundColor DarkYellow
    }
}

# 等端口真正释放：OpenSearch/Java 关闭需要几秒，避免紧接着 start_all 误判"已运行"
foreach ($port in @(8000, 8090, 5173, 9200)) {
    for ($i = 0; $i -lt 10; $i++) {
        if (-not (Get-PortPids $port)) { break }
        Start-Sleep -Milliseconds 500
    }
    $left = @(Get-PortPids $port)
    if ($left.Count -gt 0) {
        Write-Host ('端口 ' + $port + ' 仍被占用（PID ' + ($left -join ', ') + '），请稍后重试或手动处理') -ForegroundColor DarkYellow
    }
}

Write-Host 'MySQL 是 Windows 服务，未停止（如需停止：Stop-Service MySQL93）' -ForegroundColor DarkGray
Write-Host '==========================================' -ForegroundColor Cyan
