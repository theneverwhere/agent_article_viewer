param(
    [int]$FetcherPort = 8001,
    [int]$AnalyzerPort = 8002,
    [int]$UiPort = 8501,
    [switch]$NoBrowser,
    [switch]$UseRealLlm
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Message)
    Write-Host "[demo] $Message"
}

function Test-Health {
    param([string]$Url)
    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
        return $response.StatusCode -ge 200 -and $response.StatusCode -lt 300
    } catch {
        return $false
    }
}

function Get-HealthData {
    param([string]$Url)
    try {
        return Invoke-RestMethod -Uri $Url -TimeoutSec 3
    } catch {
        return $null
    }
}

function Wait-Health {
    param(
        [string]$Url,
        [int]$TimeoutSeconds = 60
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Health -Url $Url) {
            return $true
        }
        Start-Sleep -Milliseconds 600
    }
    return $false
}

function Stop-ServiceByPort {
    param([int]$Port)
    # останавливаем процесс, который слушает нужный порт.
    $connection = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($connection) {
        $targetPid = $connection[0].OwningProcess
        Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 700
    }
}

function Start-BackgroundProcess {
    param(
        [string]$Command,
        [string]$WorkingDirectory
    )
    # запускаем через cmd /c, чтобы env-переменные и команда шли в одном процессе.
    return Start-Process -FilePath "cmd.exe" -ArgumentList "/c $Command" -WorkingDirectory $WorkingDirectory -PassThru
}

$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$fetcherHealth = "http://127.0.0.1:$FetcherPort/health"
$analyzerHealth = "http://127.0.0.1:$AnalyzerPort/health"
$uiUrl = "http://127.0.0.1:$UiPort"

$started = @()

try {
    Write-Step "проверяю fetcher-service"
    if (-not (Test-Health -Url $fetcherHealth)) {
        $fetcherCmd = "python -m uvicorn app:app --app-dir fetcher-service --host 0.0.0.0 --port $FetcherPort"
        $proc = Start-BackgroundProcess -Command $fetcherCmd -WorkingDirectory $root
        $started += [pscustomobject]@{ name = "fetcher-service"; pid = $proc.Id }
    }
    if (-not (Wait-Health -Url $fetcherHealth -TimeoutSeconds 45)) {
        throw "fetcher-service не поднялся на $fetcherHealth"
    }

    Write-Step "проверяю analyzer-service"
    $analyzerState = Get-HealthData -Url $analyzerHealth
    $needsAnalyzerStart = $false

    if ($null -eq $analyzerState) {
        $needsAnalyzerStart = $true
    } elseif (-not $UseRealLlm -and $analyzerState.llm_use_mock -ne $true) {
        # если demo должен идти в mock, но запущен real режим, перезапускаем analyzer.
        Stop-ServiceByPort -Port $AnalyzerPort
        $needsAnalyzerStart = $true
    }

    if ($needsAnalyzerStart) {
        # по умолчанию используем mock-режим, чтобы запуск был без внешнего ключа.
        if ($UseRealLlm) {
            $analyzerCmd = "python -m uvicorn app:app --app-dir analyzer-service --host 0.0.0.0 --port $AnalyzerPort"
        } else {
            $analyzerCmd = "set LLM_USE_MOCK=true&& python -m uvicorn app:app --app-dir analyzer-service --host 0.0.0.0 --port $AnalyzerPort"
        }
        $proc = Start-BackgroundProcess -Command $analyzerCmd -WorkingDirectory $root
        $started += [pscustomobject]@{ name = "analyzer-service"; pid = $proc.Id }
    }

    if (-not (Wait-Health -Url $analyzerHealth -TimeoutSeconds 60)) {
        throw "analyzer-service не поднялся на $analyzerHealth"
    }

    Write-Step "проверяю streamlit-ui"
    if (-not (Test-Health -Url $uiUrl)) {
        $uiCmd = "set FETCHER_URL=http://127.0.0.1:$FetcherPort&& set ANALYZER_URL=http://127.0.0.1:$AnalyzerPort&& python -m streamlit run streamlit-app/app.py --server.port $UiPort --server.address 0.0.0.0 --server.headless true"
        $proc = Start-BackgroundProcess -Command $uiCmd -WorkingDirectory $root
        $started += [pscustomobject]@{ name = "streamlit-ui"; pid = $proc.Id }
    }

    if (-not (Wait-Health -Url $uiUrl -TimeoutSeconds 75)) {
        throw "streamlit-ui не поднялся на $uiUrl"
    }

    $runDir = Join-Path $root ".run"
    if (-not (Test-Path $runDir)) {
        New-Item -ItemType Directory -Path $runDir | Out-Null
    }

    $pidFile = Join-Path $runDir "demo-pids.json"
    if ($started.Count -eq 0) {
        "[]" | Set-Content -Path $pidFile -Encoding UTF8
    } else {
        $started | ConvertTo-Json | Set-Content -Path $pidFile -Encoding UTF8
    }

    Write-Step "все сервисы готовы"
    Write-Step "ui: $uiUrl"
    if (-not $NoBrowser) {
        Start-Process $uiUrl | Out-Null
    }
} catch {
    Write-Error $_
    if ($started.Count -gt 0) {
        Write-Step "останавливаю процессы, которые стартовали в этой сессии"
        foreach ($item in $started) {
            try {
                Stop-Process -Id $item.pid -Force -ErrorAction SilentlyContinue
            } catch {
            }
        }
    }
    exit 1
}
