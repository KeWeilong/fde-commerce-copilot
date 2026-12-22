# 一键配置真模型 API Key 并执行真模型实测（Windows PowerShell）
# 用法：在项目根目录运行 .\scripts\run_live_eval.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "=== 闽商智服 FDE Copilot 真模型一键实测向导 ===" -ForegroundColor Cyan
Write-Host "推荐国内直连模型提供商："
Write-Host "  1) DeepSeek   -> https://api.deepseek.com/v1  (fast: deepseek-chat, strong: deepseek-reasoner)"
Write-Host "  2) 通义千问    -> https://dashscope.aliyuncs.com/compatible-mode/v1  (fast: qwen-plus, strong: qwen-max)"
Write-Host "  3) 自定义 OpenAI 兼容接口"

$choice = Read-Host "请选择 [1/2/3]（默认 1）"
if ([string]::IsNullOrWhiteSpace($choice)) { $choice = "1" }

if ($choice -eq "2") {
    $baseUrl = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    $fast = "qwen-plus"
    $strong = "qwen-max"
} elseif ($choice -eq "3") {
    $baseUrl = Read-Host "请输入 LLM_BASE_URL"
    $fast = Read-Host "请输入快模型名 LLM_FAST_MODEL"
    $strong = Read-Host "请输入强模型名 LLM_STRONG_MODEL"
} else {
    $baseUrl = "https://api.deepseek.com/v1"
    $fast = "deepseek-chat"
    $strong = "deepseek-reasoner"
}

$apiKey = Read-Host "请输入你的 API Key（仅写入本地 .env，已被 .gitignore 忽略，不会上传 Git）"
if ([string]::IsNullOrWhiteSpace($apiKey)) {
    Write-Host "未输入 API Key，已退出。" -ForegroundColor Yellow
    exit 1
}

if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }
$envText = Get-Content ".env" -Raw -Encoding UTF8
$replacements = @{
    "LLM_MODE" = "live"
    "LLM_BASE_URL" = $baseUrl
    "LLM_API_KEY" = $apiKey.Trim()
    "LLM_FAST_MODEL" = $fast
    "LLM_STRONG_MODEL" = $strong
    "LLM_FALLBACK_MODEL" = $fast
}
foreach ($k in $replacements.Keys) {
    $v = $replacements[$k]
    if ($envText -match "(?m)^$k=.*$") {
        $envText = [regex]::Replace($envText, "(?m)^$k=.*$", "$k=$v")
    } else {
        $envText += "`n$k=$v"
    }
}
Set-Content ".env" $envText -Encoding UTF8

Write-Host "`n[1/2] 正在执行 3 题真模型联通性检查..." -ForegroundColor Green
& ".\.venv\Scripts\python.exe" -m eval.run_live_check
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$runFull = Read-Host "`n联通成功！是否立刻跑完 45 题真模型评测并生成 docs/EVAL_REPORT_LIVE.md？[Y/n]"
if ($runFull -ne "n" -and $runFull -ne "N") {
    Write-Host "[2/2] 正在跑 45 题真模型评测..." -ForegroundColor Green
    & ".\.venv\Scripts\python.exe" -m eval.run_live_check --full
}
