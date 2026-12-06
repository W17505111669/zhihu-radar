# 舆情雷达 SaaS · 一键启动（Windows PowerShell）
# 用法： 右键 run.ps1 → 使用 PowerShell 运行，或在终端执行 .\run.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "首次运行：创建虚拟环境…" -ForegroundColor Cyan
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --upgrade pip -q
    .\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt -q
}

# 生成强随机 JWT 密钥：python 优先，没有 python 时退化到 .NET 加密随机数。
# 两者都不可用则留空（开发态由 config.py 回落进程级随机密钥），绝不写入公开占位串——
# 随包分发的占位串可被任何人用来离线伪造任意用户/超管的登录令牌。
function New-JwtSecret {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $candidates = @()
        if (Test-Path ".\.venv\Scripts\python.exe") {
            $candidates += (Resolve-Path ".\.venv\Scripts\python.exe").Path
        }
        foreach ($name in @("python", "python3")) {
            $c = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
            if ($c) { $candidates += $c.Path }
        }
        foreach ($exe in $candidates) {
            try {
                $out = & $exe -c "import secrets;print(secrets.token_urlsafe(48))" 2>$null
                if ($LASTEXITCODE -eq 0 -and $out) {
                    $s = ([string]::Join("", $out)).Trim()
                    if ($s.Length -ge 32) { return $s }
                }
            } catch { }
        }
        try {
            $bytes = New-Object byte[] 48
            $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
            $rng.GetBytes($bytes)
            $rng.Dispose()
            return [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
        } catch { return $null }
    } finally {
        $ErrorActionPreference = $prev
    }
}

if (-not (Test-Path "backend\.env")) {
    $secret = New-JwtSecret
    $out = New-Object 'System.Collections.Generic.List[string]'
    $found = $false
    foreach ($line in @(Get-Content "backend\.env.example" -Encoding UTF8)) {
        if ($line -match '^\s*JWT_SECRET\s*=') {
            $out.Add("JWT_SECRET=$secret")
            $found = $true
        } else {
            $out.Add($line)
        }
    }
    if (-not $found) { $out.Add("JWT_SECRET=$secret") }
    # 显式 UTF-8 无 BOM 写回，保留中文注释；只改 JWT_SECRET 一行
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines((Join-Path $PSScriptRoot "backend\.env"), $out, $enc)
    if ($secret) {
        Write-Host "已生成 backend\.env（默认离线演示模式 + 随机 JWT_SECRET）。填入 LLM_API_KEY 可启用实时分析。" -ForegroundColor Yellow
    } else {
        Write-Host "已生成 backend\.env（默认离线演示模式）。" -ForegroundColor Yellow
        Write-Host "警告：未能生成随机 JWT_SECRET，已留空；开发态用进程级临时密钥，ENV=production 须手工填入强随机串。" -ForegroundColor Red
    }
}

Write-Host "启动服务： http://127.0.0.1:8000" -ForegroundColor Green
.\.venv\Scripts\python.exe -m uvicorn backend.saas.main:app --host 127.0.0.1 --port 8000