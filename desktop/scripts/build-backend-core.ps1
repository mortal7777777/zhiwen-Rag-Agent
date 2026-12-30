# 构建冻结核心后端 sidecar 的 Windows 包装脚本：解析 Python 解释器后调用
# scripts/build_backend_core.py。
# 解释器探测顺序：ZHIWEN_PYTHON > 仓库根 .zhiwen-python 首行 > D:\conda_envs\pytorch_env\python.exe > PATH python
$ErrorActionPreference = 'Stop'
$desktopDir = Split-Path -Parent $PSScriptRoot
$repoRoot = Split-Path -Parent $desktopDir

$candidates = @()
if ($env:ZHIWEN_PYTHON) { $candidates += $env:ZHIWEN_PYTHON.Trim() }
$pointer = Join-Path $repoRoot '.zhiwen-python'
if (Test-Path -LiteralPath $pointer) {
    $first = (Get-Content -LiteralPath $pointer -TotalCount 1 -ErrorAction SilentlyContinue)
    if ($first) { $candidates += $first.Trim().TrimStart([char]0xFEFF) }
}
$candidates += 'D:\conda_envs\pytorch_env\python.exe'
$candidates += 'python'

$python = $null
foreach ($candidate in $candidates) {
    if (-not $candidate) { continue }
    if ($candidate -eq 'python' -or (Test-Path -LiteralPath $candidate)) {
        $resolved = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($resolved) { $python = $candidate; break }
        if ($candidate -ne 'python' -and (Test-Path -LiteralPath $candidate)) {
            $python = $candidate; break
        }
    }
}
if (-not $python) {
    Write-Error '未找到 Python：请设置 ZHIWEN_PYTHON 或安装 D:\conda_envs\pytorch_env\python.exe'
    exit 1
}

$script = Join-Path $PSScriptRoot 'build_backend_core.py'
& $python $script @args
exit $LASTEXITCODE
