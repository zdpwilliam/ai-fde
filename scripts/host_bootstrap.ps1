# 宿主机环境自检（在 Windows PowerShell 里以管理员身份运行）
#
# 目的：沙箱内无法访问 Docker npipe 与 WSL，因此这部分必须在宿主机做。
# 结果写入 deploy/host-report.txt，我（沙箱内）读该文件即可继续。
#
# 用法（PowerShell，管理员）：
#   cd "E:\Workspace\ai-项目工程化"
#   powershell -ExecutionPolicy Bypass -File scripts\host_bootstrap.ps1

$ErrorActionPreference = "Continue"
$report = Join-Path $PSScriptRoot "..\deploy\host-report.txt"
$lines = New-Object System.Collections.Generic.List[string]

function Add-Section($title) {
  $lines.Add("")
  $lines.Add("=== $title ===")
}
function Add-Line($text) { $lines.Add("$text") }

Add-Line "host-report @ $(Get-Date -Format o)"
Add-Line "workspace: $((Get-Location).Path)"

Add-Section "1. GPU"
try {
  $gpu = & nvidia-smi --query-gpu=name,memory.total,memory.used,driver_version,compute_cap --format=csv,noheader 2>&1
  Add-Line $gpu
} catch { Add-Line "nvidia-smi 不可用: $_" }

Add-Section "2. Docker 版本与 context"
try {
  Add-Line (& docker version --format 'client={{.Client.Version}} server={{.Server.Version}}' 2>&1)
} catch { Add-Line "docker version 失败: $_" }
try { Add-Line (& docker context ls 2>&1 | Out-String) } catch { Add-Line "docker context 失败" }
try {
  Add-Line (& docker info --format 'ServerVersion={{.ServerVersion}} Runtimes={{.Runtimes}} Isolation={{.Isolation}}' 2>&1)
} catch { Add-Line "docker info 失败: $($_.Exception.Message)" }

Add-Section "3. GPU 在容器内可见性（关键）"
try {
  $probe = & docker run --rm --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>&1
  Add-Line $probe
} catch { Add-Line "GPU 容器探测失败: $($_.Exception.Message)" }

Add-Section "4. WSL2"
try { Add-Line (& wsl.exe -l -v 2>&1 | Out-String) } catch { Add-Line "wsl 查询失败: $($_.Exception.Message)" }

Add-Section "5. 端口占用检查（8000/8001/9090/3000/5432/9400）"
foreach ($p in 8000,8001,9090,3000,5432,9400) {
  $inUse = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
  if ($inUse) {
    $proc = (Get-Process -Id $inUse[0].OwningProcess -ErrorAction SilentlyContinue).ProcessName
    Add-Line "port $p LISTEN by $proc (pid $($inUse[0].OwningProcess))"
  } else {
    Add-Line "port $p free"
  }
}

Add-Section "6. 磁盘与模型目录"
$modelDir = Join-Path $PSScriptRoot "..\deploy\models"
if (Test-Path $modelDir) {
  Add-Line "models 目录存在: $modelDir"
  Add-Line (& cmd /c "dir /b `"$modelDir`"" 2>&1 | Out-String)
} else {
  Add-Line "models 目录不存在（需先准备权重）"
}
$drive = (Get-Item $PSScriptRoot).PSDrive
Add-Line "free space on $($drive.Name): $([math]::Round($drive.Free / 1GB, 1)) GB"

Add-Section "7. 下一步建议"
Add-Line "若第 2 节 server 版本为空 → Docker Desktop 未真正运行，启动后重跑本脚本。"
Add-Line "若第 3 节报错 → 需安装/启用 nvidia-container-toolkit（Docker Desktop 设置里勾选 GPU 支持）。"
Add-Line "若第 5 节端口被占 → 先停掉占用进程，或改 deploy/docker-compose.yml 的宿主机端口。"
Add-Line "权重准备：7B 约 5.5GB，32B 约 19GB，放到 deploy/models/ 下对应目录。"

$lines | Set-Content -Path $report -Encoding UTF8
Write-Host ""
Write-Host "报告已写入：$report" -ForegroundColor Green
Write-Host "回到沙箱会话告诉我一声即可，我会读取该文件继续。" -ForegroundColor Green
