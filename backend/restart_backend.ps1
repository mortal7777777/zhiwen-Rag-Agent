# 重启后端：杀掉 8000 端口进程，注入环境变量后以隐藏窗口启动 uvicorn。
# 2026-09-10 加固：Get-NetTCPConnection 找不到时回退 netstat 解析（曾静默漏杀，
# 新进程绑定 8000 报 10048 后退出、脚本却报成功）；启动后轮询 /api/health 验证。
$ErrorActionPreference = 'Stop'
# 项目根 = 本脚本的上一级（脚本位于 backend/），不写死个人目录
$root = Split-Path -Parent $PSScriptRoot

# 杀掉占用 8000 的进程（可能是热重载后的新 PID）
$targetPids = @()
try {
    $conn = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { $targetPids += [int]$conn.OwningProcess }
} catch { }
if ($targetPids.Count -eq 0) {
    $matches = netstat -ano | Select-String ':8000\s+\S+\s+LISTENING\s+(\d+)'
    foreach ($m in $matches) { $targetPids += [int]$m.Matches[0].Groups[1].Value }
}
foreach ($targetPid in ($targetPids | Select-Object -Unique)) {
    Write-Output ("killing old backend tree PID " + $targetPid)
    # /T 连子进程一起杀：MCP 的 npx/node/browser 是后端子进程，只杀父进程会留孤儿
    & taskkill.exe /F /T /PID $targetPid 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
    }
}
# 等端口释放（最多 5s），避免新进程绑定失败
for ($i = 0; $i -lt 10; $i++) {
    $still = $null
    try { $still = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue } catch { }
    if (-not $still) { break }
    Start-Sleep -Milliseconds 500
}

# 本机凭据从 backend/.env.local 读取（gitignored，同 run.py 的加载约定：
# 只补缺失的键，不覆盖已存在的环境变量）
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
if (-not $env:MYSQL_URL) {
    Write-Host '提示：未找到 MYSQL_URL（可在 backend\.env.local 配置），会话记忆/模板将不可用。'
}
# 只在当前进程缺失时回填 User 作用域：无条件赋值会把 .env.local / 当前 shell 里的值清空
foreach ($key in @('SENSENOVA_API_KEY', 'DEEPSEEK_API_KEY')) {
    if (-not (Test-Path "env:$key")) {
        $val = [Environment]::GetEnvironmentVariable($key, 'User')
        if ($val) { Set-Item -Path "env:$key" -Value $val }
    }
}

# 解释器探测顺序与 start_all.ps1 / pre-commit 一致：ZHIWEN_PYTHON > 仓库根 .zhiwen-python > 默认
$Python = if ($env:ZHIWEN_PYTHON) { $env:ZHIWEN_PYTHON }
    elseif (Test-Path (Join-Path $root '.zhiwen-python')) {
        (Get-Content (Join-Path $root '.zhiwen-python') -First 1 -Encoding UTF8).Trim()
    } else { 'D:\conda_envs\pytorch_env\python.exe' }
if (-not (Test-Path $Python)) {
    Write-Error ('Python 解释器不存在：' + $Python + '（设置 ZHIWEN_PYTHON 或编辑仓库根 .zhiwen-python）')
    exit 1
}

# 默认只绑本机：需要远程访问请用 Docker/Tailscale/Caddy，并设置 ZHIWEN_API_TOKEN；
# 不要把 8000 直接暴露到局域网/公网（Agent 带文件与命令工具）。
Start-Process $Python `
  -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000' `
  -WorkingDirectory (Join-Path $root 'backend') `
  -WindowStyle Hidden `
  -RedirectStandardOutput (Join-Path $root 'backend\uvicorn.out.log') `
  -RedirectStandardError (Join-Path $root 'backend\uvicorn.err.log')

# 验证启动成功（绑定失败会在数秒内退出，旧脚本此时仍报"restarted"）
for ($i = 0; $i -lt 12; $i++) {
    Start-Sleep -Milliseconds 1500
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 'http://127.0.0.1:8000/api/health'
        if ($r.StatusCode -eq 200) {
            Write-Output ('backend restarted and healthy: ' + $r.Content)
            exit 0
        }
    } catch { }
}
Write-Error 'backend 未在预期时间内就绪，请检查 backend\uvicorn.err.log'
exit 1
