[CmdletBinding()]
param(
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Invoke-Checked {
    param(
        [Parameter(Mandatory)]
        [string]$Name,
        [Parameter(Mandatory)]
        [scriptblock]$Command
    )

    Write-Host "`n==> $Name"
    & $Command
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "$Name failed with exit code $exitCode."
    }
}

function Read-WorkerVariable {
    param(
        [Parameter(Mandatory)]
        [string]$Name
    )

    $pattern = "(?m)^[ \t]*$([regex]::Escape($Name))[ \t]*=[ \t]*""([^""]*)""[ \t]*(?=\r?$)"
    $match = [regex]::Match($script:ConfigText, $pattern)
    if (-not $match.Success) {
        throw "Could not read $Name from wrangler.toml."
    }

    $value = Read-Host "$Name [$($match.Groups[1].Value)]"
    if ([string]::IsNullOrWhiteSpace($value)) {
        $value = $match.Groups[1].Value
    }
    return $value
}

function Set-WorkerVariable {
    param(
        [Parameter(Mandatory)]
        [string]$Name,
        [Parameter(Mandatory)]
        [string]$Value
    )

    switch ($Name) {
        "MIN_COMMENT_CHARS" {
            $number = 0
            if (-not [int]::TryParse($Value, [ref]$number) -or $number -lt 1) {
                throw "MIN_COMMENT_CHARS must be a positive integer."
            }
        }
        "SENTIMENT_THRESHOLD" {
            $number = 0.0
            $parsed = [double]::TryParse(
                $Value,
                [System.Globalization.NumberStyles]::Float,
                [System.Globalization.CultureInfo]::InvariantCulture,
                [ref]$number
            )
            if (-not $parsed -or $number -lt -1.0 -or $number -gt 1.0) {
                throw "SENTIMENT_THRESHOLD must be a number between -1 and 1."
            }
        }
        "DAILY_DIGEST_HOUR_UTC" {
            $number = -1
            if (-not [int]::TryParse($Value, [ref]$number) -or $number -lt 0 -or $number -gt 23) {
                throw "DAILY_DIGEST_HOUR_UTC must be an integer from 0 to 23."
            }
        }
        "DONE_STATUSES" {
            if (-not ($Value.Split(",") | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })) {
                throw "DONE_STATUSES must contain at least one status."
            }
        }
        default {
            if ([string]::IsNullOrWhiteSpace($Value)) {
                throw "$Name cannot be empty."
            }
        }
    }

    $pattern = "(?m)^[ \t]*$([regex]::Escape($Name))[ \t]*=[ \t]*""[^""]*""[ \t]*(?=\r?$)"
    $match = [regex]::Match($script:ConfigText, $pattern)
    if (-not $match.Success) {
        throw "Could not update $Name in wrangler.toml."
    }

    $escapedValue = $Value.Replace("\", "\\").Replace('"', '\"')
    $replacement = "$Name = `"$escapedValue`""
    $script:ConfigText = $script:ConfigText.Remove(
        $match.Index, $match.Length
    ).Insert($match.Index, $replacement)
}

$script:ConfigPath = Join-Path $PSScriptRoot "wrangler.toml"
$script:ConfigText = [System.IO.File]::ReadAllText($script:ConfigPath)

$requiredTools = @("uv", "node")
$missingTools = @(
    $requiredTools | Where-Object {
        -not (Get-Command $_ -ErrorAction SilentlyContinue)
    }
)
if ($missingTools.Count -gt 0) {
    throw "Required tools are not on PATH: $($missingTools -join ', '). Install them, then rerun deploy.ps1."
}

Push-Location $PSScriptRoot
try {
    Invoke-Checked "Check uv" { uv --version }
    Invoke-Checked "Check Node.js" { node --version }
    Invoke-Checked "Sync locked dependencies" { uv sync --locked --group dev }

    foreach ($variableName in @(
        "OWNER_PROPERTY",
        "STATUS_PROPERTY",
        "SPRINT_RELATION_PROPERTY",
        "DONE_STATUSES",
        "MIN_COMMENT_CHARS",
        "SPRINT_DATE_PROPERTY",
        "SENTIMENT_THRESHOLD",
        "DAILY_DIGEST_HOUR_UTC"
    )) {
        $variableValue = Read-WorkerVariable $variableName
        Set-WorkerVariable $variableName $variableValue
    }
    [System.IO.File]::WriteAllText(
        $script:ConfigPath,
        $script:ConfigText,
        [System.Text.UTF8Encoding]::new($false)
    )

    Invoke-Checked "Check lockfile" { uv lock --check }
    Invoke-Checked "Run tests" {
        uv run --group dev python -m unittest discover -s tests -v
    }
    Invoke-Checked "Validate Wrangler config" {
        uv run --group dev python -c "import tomllib; from pathlib import Path; c=tomllib.loads(Path('wrangler.toml').read_text(encoding='utf-8')); assert any(kv.get('binding') == 'WATCHDOG_STATE' for kv in c.get('kv_namespaces', [])); assert c.get('triggers', {}).get('crons') == ['0 * * * *']; print('Wrangler config is valid')"
    }
    Invoke-Checked "Wrangler deployment dry run" {
        uv run pywrangler deploy --dry-run
    }

    if ($DryRun) {
        Write-Host "`nDry run completed; deployment skipped."
        return
    }

    $cronPattern = "(?m)^[ \t]*crons[ \t]*=[ \t]*\[[^\r\n]*\][ \t]*(?=\r?$)"
    $productionCron = [regex]::Match($script:ConfigText, $cronPattern)
    if (-not $productionCron.Success) {
        throw "Could not locate the configured cron trigger in wrangler.toml."
    }
    $productionCronLine = $productionCron.Value
    $configWithoutCron = [regex]::Replace(
        $script:ConfigText, $cronPattern, "crons = []", 1
    )

    try {
        [System.IO.File]::WriteAllText(
            $script:ConfigPath,
            $configWithoutCron,
            [System.Text.UTF8Encoding]::new($false)
        )
        Invoke-Checked "Deploy temporarily without the scheduled trigger" {
            uv run pywrangler deploy
        }

        Write-Host "`nEnter each secret when Wrangler prompts. Secret values are not written to wrangler.toml."
        foreach ($secretName in @(
            "NOTION_TOKEN",
            "NOTION_DATABASE_ID",
            "SPRINTS_DATABASE_ID",
            "RESEND_API_KEY",
            "MY_NOTION_USER_ID",
            "MY_EMAIL",
            "FROM_EMAIL",
            "NOTION_WEBHOOK_VERIFICATION_TOKEN"
        )) {
            Invoke-Checked "Set Worker secret $secretName" {
                uv run pywrangler secret put $secretName
            }
        }
    }
    finally {
        $updatedConfigText = [System.IO.File]::ReadAllText($script:ConfigPath)
        $disabledCronPattern = "(?m)^[ \t]*crons[ \t]*=[ \t]*\[[ \t]*\][ \t]*(?=\r?$)"
        if (-not [regex]::IsMatch($updatedConfigText, $disabledCronPattern)) {
            throw "Could not restore the cron setting in wrangler.toml; restore it before deploying."
        }
        $restoredConfigText = [regex]::Replace(
            $updatedConfigText,
            $disabledCronPattern,
            $productionCronLine,
            1
        )
        [System.IO.File]::WriteAllText(
            $script:ConfigPath,
            $restoredConfigText,
            [System.Text.UTF8Encoding]::new($false)
        )
    }

    Invoke-Checked "Deploy Worker with its scheduled trigger" {
        uv run pywrangler deploy
    }
}
finally {
    Pop-Location
}
