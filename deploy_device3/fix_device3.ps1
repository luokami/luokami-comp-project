# 设备三一次性修复：填入密钥 → 写 data/config.json → 设置环境变量 → 重启服务
# 用法（在项目根目录）：
#   powershell -ExecutionPolicy Bypass -File .\deploy_device3\fix_device3.ps1
# 如果 data/config.json 里还是 REPLACE_WITH_*，脚本会要求提供真实 config.json 路径。

$ErrorActionPreference = 'Stop'
$proj = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$cfgPath = Join-Path $proj 'data\config.json'

if (-not (Test-Path $cfgPath)) {
    Write-Output "[ERROR] 找不到 $cfgPath"
    exit 1
}

$raw = (Get-Content $cfgPath -Raw -Encoding UTF8) -replace 'http://127\.0\.0\.1:REPLACE_WITH_PROXY_PORT', ''
if ($raw -match 'REPLACE_WITH_') {
    $src = Read-Host '请输入真实 config.json 的完整路径（含 Smarty/DeepSeek 密钥）'
    if (-not (Test-Path $src)) {
        Write-Output "[ERROR] 文件不存在: $src"
        exit 1
    }
    Copy-Item $src $cfgPath -Force
    $raw = Get-Content $cfgPath -Raw -Encoding UTF8
}

$cfg = $raw | ConvertFrom-Json
if ($cfg.deepseek_base_url -match 'REPLACE_WITH_' -or $cfg.deepseek_api_key -match 'REPLACE_WITH_') {
    throw 'DeepSeek 配置仍含占位符，请先填写本地配置。'
}
if ($cfg.proxy_url -match 'REPLACE_WITH_PROXY_PORT') {
    $cfg.proxy_url = ''
}

# 写回无 BOM UTF-8：Python 的 json.load(encoding='utf-8') 读不了 BOM
$json = $cfg | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Output "[OK] $cfgPath 已更新"

$envMap = @{
    SMARTY_AUTH_ID        = [string]$cfg.smarty_auth_id
    SMARTY_AUTH_TOKEN     = [string]$cfg.smarty_auth_token
    SMARTY_DAILY_LIMIT    = '1000000'
    SMARTY_DEMO_KEY       = [string]$cfg.smarty_demo_key
    SMARTY_DEMO_MINE      = '1'
    DEEPSEEK_API_KEY      = [string]$cfg.deepseek_api_key
    DEEPSEEK_BASE_URL     = [string]$cfg.deepseek_base_url
    DEEPSEEK_VISION_MODEL = [string]$cfg.deepseek_model
    OPENCORPORATES_LIMIT  = '5'
    OC_MIN_GAP            = '3'
    OC_READ_TIMEOUT       = '60'
    OC_BREAKER_FAILS      = '8'
    OC_BREAKER_COOLDOWN   = '900'
    HUNTER_API_KEY        = [string]$cfg.hunter_api_key
    APOLLO_API_KEY        = [string]$cfg.apollo_api_key
    SERPER_API_KEY        = [string]$cfg.serper_api_key
    EMAIL_ENRICH_ENABLED  = '1'
    EMAIL_ENRICH_MIN_CONF = '50'
}
foreach ($k in $envMap.Keys) {
    if ($k -in @('SMARTY_DEMO_KEY','HUNTER_API_KEY','APOLLO_API_KEY','SERPER_API_KEY') -and -not $envMap[$k]) { continue }
    [Environment]::SetEnvironmentVariable($k, $envMap[$k], 'User')
    Set-Item -Path "Env:$k" -Value $envMap[$k] -ErrorAction SilentlyContinue
}
Write-Output '[OK] 用户级环境变量已写入（重开 PowerShell 后仍生效）'

$restart = Join-Path $proj '_restart_server.ps1'
if (Test-Path $restart) {
    & $restart
} else {
    Write-Output "[WARN] 找不到 $restart，请手动重启服务"
}
