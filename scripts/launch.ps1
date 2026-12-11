param([Parameter(ValueFromRemainingArguments = $true)][string[]]$LauncherArgs)
# Process-scoped execution policy is selected by start.bat; no global setting changes.
Set-StrictMode -Version Latest
Set-PSDebug -Off
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
Set-Location -LiteralPath $root
$compose = @('compose', '--project-directory', $root, '--env-file', (Join-Path $root 'docker/launcher.env'), '-f', (Join-Path $root 'compose.launch.yaml'))
$offline = $false; $check = $false; $noBuild = $false; $stop = $false
$sessionId = [Guid]::NewGuid().ToString('N')
$ownsBot = $false
$script:managedOllama = $false
$script:pullNetworkOpen = $false
$script:networkRestoreFailed = $false
$ollamaImage = 'ollama/ollama:0.40.11@sha256:dea72d1e22270fe095b68fdf756d2b489d615643c5a2eaebbc5f569181e322d8'
$result = 1

function Say([string]$Text) { [Console]::WriteLine($Text) }
function Ask([string]$Text) { Read-Host $Text }
function Read-Secret([string]$Prompt) {
    $secure = Read-Host $Prompt -AsSecureString
    $pointer = [IntPtr]::Zero
    try {
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        $value = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        if ([string]::IsNullOrWhiteSpace($value) -or $value.Length -gt 4096 -or $value.IndexOfAny([char[]]"`r`n`0") -ge 0) {
            throw 'Empty or invalid secret; enter the value again.'
        }
        return $value
    } finally {
        if ($pointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
        $secure.Dispose()
    }
}
function Invoke-Docker([string[]]$DockerArgs) {
    & docker @DockerArgs | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'Docker command failed. Check the message above and retry.' }
}
function Test-Engine {
    # A stuck Docker named pipe must not turn a 90-second readiness wait into
    # an unbounded hang. Never terminate the engine, only this CLI probe.
    $probe = New-Object Diagnostics.Process
    try {
        $probe.StartInfo.FileName = (Get-Command docker).Source
        $probe.StartInfo.Arguments = 'info'
        $probe.StartInfo.UseShellExecute = $false
        $probe.StartInfo.CreateNoWindow = $true
        $probe.StartInfo.RedirectStandardOutput = $true
        $probe.StartInfo.RedirectStandardError = $true
        [void]$probe.Start()
        $outputRead = $probe.StandardOutput.ReadToEndAsync()
        $errorRead = $probe.StandardError.ReadToEndAsync()
        if (-not $probe.WaitForExit(5000)) { $probe.Kill(); return $false }
        return $probe.ExitCode -eq 0
    } catch { return $false }
    finally { $probe.Dispose() }
}
function Start-Desktop {
    $candidates = @()
    $dockerCommand = Get-Command docker -ErrorAction SilentlyContinue
    if ($dockerCommand) {
        $cliDirectory = Split-Path -Parent $dockerCommand.Source
        $candidates += Join-Path $cliDirectory '../../Docker Desktop.exe'
        $candidates += Join-Path $cliDirectory '../Docker Desktop.exe'
    }
    foreach ($registryPath in @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop',
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop'
    )) {
        $installed = Get-ItemProperty -LiteralPath $registryPath -ErrorAction SilentlyContinue
        if ($installed -and $installed.PSObject.Properties['InstallLocation']) {
            $candidates += Join-Path $installed.InstallLocation 'Docker Desktop.exe'
        }
        if ($installed -and $installed.PSObject.Properties['DisplayIcon']) {
            $candidates += ($installed.DisplayIcon -replace ',\d+$', '').Trim('"')
        }
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            Start-Process -FilePath ([IO.Path]::GetFullPath($candidate)) -WindowStyle Hidden
            return
        }
    }
    Say 'Docker Desktop was not located automatically. Open it from the Start menu.'
}
function Choose-Provider {
    switch (Ask '[1] DeepSeek [2] OpenAI [3] Claude [4] Grok [5] Compatible HTTPS [6] No AI [7] Локальная нейросеть (Ollama) [8] Local compatible') {
        '1' { return 'deepseek' }
        '2' { return 'openai' }
        '3' { return 'anthropic' }
        '4' { return 'xai' }
        '5' { return 'compatible' }
        '6' { return 'off' }
        '7' { return 'ollama' }
        '8' { return 'local_compatible' }
        '' { return 'off' }
        default { throw 'Select a number from 1 to 8.' }
    }
}
function Invoke-LocalCommand([string]$Command, [hashtable]$Configuration, [string[]]$ExtraArgs = @()) {
    $request = @{ version = 1; telegram = @{ bot_token = $token }; llm = @{
        active_provider = 'ollama'; providers = @($Configuration); fallback_enabled = $false
    }; live_smoke = $false }
    $requestJson = ConvertTo-Json -InputObject $request -Depth 8 -Compress
    try {
        $OutputEncoding = New-Object Text.UTF8Encoding $false
        $requestJson | & docker @compose run --rm -T --no-deps bot python -m pcintel $Command @ExtraArgs
        if ($LASTEXITCODE -ne 0) { throw 'Local Ollama operation failed.' }
    } finally { $request = $null; $requestJson = $null }
}
function Prepare-LocalModel([hashtable]$Configuration, [string[]]$Catalog) {
    $installedModels = @(Invoke-LocalCommand 'launcher-models' $Configuration)
    if ($Configuration.model -in $installedModels) { return }
    $selected = $null
    foreach ($line in $Catalog) {
        $parts = $line -split '\|'
        if ($parts.Count -ge 5 -and $parts[0] -eq 'MODEL' -and $parts[1] -eq $Configuration.model) { $selected = $parts; break }
    }
    if (-not $selected) {
        Say 'This manual model is not installed. Install it explicitly in Ollama or choose a catalog model for a bounded download.'
        throw 'Local model is not installed.'
    }
    Say "Model $($selected[1]) is not installed. Approximate download up to $($selected[2]) bytes; suggested RAM $($selected[3]) GiB; license $($selected[4])."
    Say 'This downloads model weights from Ollama; contact data is not sent. Managed Ollama temporarily gets registry network access, then returns to the internal network.'
    if ((Ask 'Download this model now? [y/N]') -notmatch '^[yY]$') { throw 'Model download was not confirmed.' }
    try {
        if ($script:managedOllama) {
            $script:pullNetworkOpen = $true
            Invoke-Docker ($compose + @('-f', (Join-Path $root 'compose.ollama-pull.yaml'), '--profile', 'local-ai', 'up', '-d', '--wait', '--wait-timeout', '180', 'ollama'))
        }
        Invoke-LocalCommand 'launcher-pull' $Configuration @('--confirm-download') | Out-Host
    } finally {
        if ($script:pullNetworkOpen) {
            try {
                Invoke-Docker ($compose + @('--profile', 'local-ai', 'up', '-d', '--wait', '--wait-timeout', '180', 'ollama'))
                $script:pullNetworkOpen = $false
            } catch {
                $script:networkRestoreFailed = $true
                Say 'Could not restore the internal Ollama network. Startup stopped; check Docker and stop the project Ollama container.'
                throw 'Ollama network restoration failed.'
            }
        }
    }
}
function Choose-Model([string]$Provider, [hashtable]$Configuration, [string]$Recommended) {
    $compatible = $Provider -in @('compatible', 'local_compatible')
    while ($true) {
        $menu = if ($compatible) { 'Model: [1] Detect from API [2] Available from API [3] Manual ID [4] Choose provider' }
                else { 'Model: [1] Recommended [2] Available from API [3] Manual ID [4] Choose provider' }
        $choice = Ask $menu
        if ($choice -eq '4') { return $null }
        if ($choice -eq '3') {
            $manual = Ask 'Model ID'
            if ([string]::IsNullOrWhiteSpace($manual)) { Say 'Model ID is required. Choose an available model or enter its ID.'; continue }
            return $manual.Trim()
        }
        if ($choice -in @('1', '') -and $Provider -eq 'ollama') { return $Recommended }
        if ($choice -notin @('1', '2', '')) { Say 'Select model option 1, 2, 3 or 4.'; continue }
        $recommendFromApi = $choice -in @('1', '') -and -not $compatible -and $Provider -ne 'ollama'
        Say 'Requesting model IDs from this provider (no generation charge).'
        $modelRequest = @{ version = 1; telegram = @{ bot_token = $token }; llm = @{
            active_provider = $Provider; providers = @($Configuration); fallback_enabled = $false
        }; live_smoke = $false }
        $modelJson = ConvertTo-Json -InputObject $modelRequest -Depth 8 -Compress
        try {
            $OutputEncoding = New-Object Text.UTF8Encoding $false
            $modelArguments = @('launcher-models')
            if ($recommendFromApi) { $modelArguments += '--recommended' }
            $modelIds = @($modelJson | & docker @compose run --rm -T --no-deps bot python -m pcintel @modelArguments)
            if ($LASTEXITCODE -ne 0) { throw 'Model discovery failed.' }
        } catch {
            Say 'Model discovery failed. Check the endpoint/key and server, then retry, enter an ID, or choose another provider.'
            continue
        } finally { $modelRequest = $null; $modelJson = $null }
        if ($modelIds.Count -eq 0) {
            Say 'No available models were returned. Load a model in the local server, then retry; or enter a model ID manually.'
            continue
        }
        if (($recommendFromApi -or ($compatible -and $choice -in @('1', ''))) -and $modelIds.Count -eq 1) {
            Say "Selected available model: $($modelIds[0])"
            return $modelIds[0]
        }
        for ($index = 0; $index -lt $modelIds.Count; $index++) { Say "[$($index + 1)] $($modelIds[$index])" }
        $selection = Ask 'Model number (or 0 to return to model options)'
        $number = 0
        if ([int]::TryParse($selection, [ref]$number) -and $number -ge 1 -and $number -le $modelIds.Count) {
            return $modelIds[$number - 1]
        }
    }
}
function Collect-Provider([string]$Provider) {
    $configuration = @{ provider = $Provider; model = ''; api_key = ''; base_url = '' }
    if ($Provider -eq 'off') { return $configuration }
    if ($Provider -notin @('ollama', 'local_compatible')) { $configuration.api_key = Read-Secret "API key for $Provider (hidden)" }
    if ($Provider -eq 'ollama') {
        Say 'Ollama stays local; no API key or cloud fallback. Model downloads require a separate confirmation.'
        switch (Ask 'Ollama endpoint: [1] Managed Docker service (recommended) [2] Already on this host [3] Custom local URL') {
            { $_ -eq '1' -or $_ -eq '' } {
                $configuration.base_url = 'http://ollama:11434/api'
                $availableImage = @(& docker image ls -q $ollamaImage)
                if ($availableImage.Count -eq 0) {
                    Say 'Managed Ollama requires an image download of about 3.4 GB (amd64; arm64 about 2.8 GB), plus model storage.'
                    if ((Ask 'Download the pinned Ollama image now? [y/N]') -notmatch '^[yY]$') { throw 'Ollama image download was not confirmed.' }
                }
                Invoke-Docker ($compose + @('--profile', 'local-ai', 'up', '-d', '--wait', '--wait-timeout', '180', 'ollama'))
                $script:managedOllama = $true
            }
            '2' { $configuration.base_url = 'http://host.docker.internal:11434/api'; $script:managedOllama = $false; Say 'Host Ollama must be reachable from Docker; localhost-only listeners cannot be reached.' }
            '3' { $configuration.base_url = Ask 'Local Ollama API URL'; $script:managedOllama = $false }
            default { throw 'Select endpoint option 1, 2 or 3.' }
        }
    }
    if ($Provider -eq 'local_compatible') {
        Say 'Local LM Studio/llama.cpp/vLLM: use an endpoint reachable from the app container.'
        $configuration.base_url = Ask 'Local compatible base URL [http://host.docker.internal:1234/v1]'
        if (-not $configuration.base_url) { $configuration.base_url = 'http://host.docker.internal:1234/v1' }
    }
    if ($Provider -eq 'compatible') {
        $configuration.base_url = Ask 'Official compatible HTTPS base URL (no credentials/query)'
    }
    $localCatalog = @()
    $recommendedLocalModel = ''
    if ($Provider -eq 'ollama') {
        $localCatalog = @(Invoke-LocalCommand 'launcher-local-info' $configuration)
        foreach ($line in $localCatalog) {
            $parts = $line -split '\|'
            if ($parts.Count -ge 5 -and $parts[0] -eq 'MODEL') {
                if (-not $recommendedLocalModel) { $recommendedLocalModel = $parts[1] }
                Say "Local model: $($parts[1]); approximate download up to $($parts[2]) bytes; suggested RAM $($parts[3]) GiB; license $($parts[4])."
            } elseif ($parts.Count -ge 4 -and $parts[0] -eq 'MEMORY') {
                Say "App-container memory: total $($parts[1]) bytes, available $($parts[2]) bytes; CPUs $($parts[3]). No VRAM capacity is assumed."
            }
        }
        Say 'The smallest catalog model is recommended for CPU latency. Low RAM can cause swapping or failure.'
    }
    $selectedModel = Choose-Model $Provider $configuration $recommendedLocalModel
    if ($null -eq $selectedModel) { return $null }
    $configuration.model = $selectedModel
    if ($Provider -in @('compatible', 'local_compatible') -and -not $configuration.model) { throw 'A compatible endpoint requires an explicit model ID.' }
    if ($Provider -eq 'ollama') { Prepare-LocalModel $configuration $localCatalog }
    return $configuration
}

try {
    foreach ($option in $LauncherArgs) {
        switch ($option) {
            '--offline' { $offline = $true }
            '--check' { $check = $true }
            '--no-build' { $noBuild = $true }
            '--stop' { $stop = $true }
            '--help' { Say 'Parley: start.bat [--check] [--offline] [--no-build]. stop.bat preserves the database.'; exit 0 }
            '-h' { Say 'Parley: start.bat [--check] [--offline] [--no-build]. stop.bat preserves the database.'; exit 0 }
            default { throw 'Unknown launcher option. Use --help.' }
        }
    }
    while (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Say 'Docker not found. Install Docker Desktop with Compose v2.'
        switch (Ask '[1] Installation guide [2] Retry [3] Exit') {
            '1' { Start-Process 'https://docs.docker.com/get-started/get-docker/'; continue }
            '2' { continue }
            default { exit 1 }
        }
    }
    if (-not (Test-Engine)) {
        Say 'Trying to start Docker Desktop...'
        Start-Desktop
        $ready = $false
        $deadline = [DateTime]::UtcNow.AddSeconds(90)
        while ([DateTime]::UtcNow -lt $deadline) {
            if (Test-Engine) { $ready = $true; break }
            Start-Sleep -Seconds 2
        }
        if (-not $ready) { throw 'Docker did not become ready. Open Docker Desktop, then retry.' }
    }
    if ($stop) {
        $ids = @(& docker ps -q --filter 'label=com.docker.compose.project=personal-contact-intelligence' --filter 'label=com.docker.compose.service=bot')
        foreach ($containerId in $ids) { if ($containerId) { Invoke-Docker @('stop', '--time', '20', $containerId) } }
        Say 'Project bots stopped. Database and volumes preserved.'
        exit 0
    }
    Say 'PARLEY / Personal Contact Intelligence'
    Say '[1/5] Checking Docker, Compose and project files'
    Invoke-Docker @('compose', 'version', '--short')
    foreach ($required in @('compose.launch.yaml', 'docker/launcher.env', 'Dockerfile')) {
        if (-not (Test-Path -LiteralPath (Join-Path $root $required) -PathType Leaf)) { throw "Missing project file: $required" }
    }
    Invoke-Docker ($compose + @('config', '--quiet'))
    $drive = New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($root))
    if ($drive.AvailableFreeSpace -lt 1GB) { throw 'Less than 1 GiB free on the project drive; free space before building.' }
    Say 'No host TCP ports are required; PostgreSQL uses a private Unix socket.'
    Invoke-Docker @('system', 'df')
    Invoke-Docker ($compose + @('ps', '--all'))
    if ($check) { Say 'Environment check passed. No credentials requested or API calls made.'; exit 0 }
    $running = @(& docker ps -q --filter 'label=com.docker.compose.project=personal-contact-intelligence' --filter 'label=com.docker.compose.service=bot')
    if ($running.Count -gt 0) { throw 'A project bot is already running. Use stop.bat before starting another copy.' }
    $existing = @(& docker ps -aq --filter 'name=^/parley-bot$')
    if ($existing.Count -gt 0) {
        $label = & docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' parley-bot
        if ($label -ne 'personal-contact-intelligence') { throw 'Container name parley-bot belongs to another project; nothing was stopped.' }
        Invoke-Docker @('rm', 'parley-bot')
    }
    if (-not $noBuild) { Invoke-Docker ($compose + @('build')) }
    Invoke-Docker ($compose + @('up', '-d', '--wait', '--wait-timeout', '120', 'db'))
    while ($true) {
        $token = $null; $providerConfig = $null; $backupConfig = $null; $payload = $null; $json = $null
        $changeSettings = $false
        try {
            Say '[2/5] Telegram token from @BotFather (Bot Token, not API ID/hash)'
            $token = Read-Secret 'Telegram Bot Token (hidden)'
            if ($token -notmatch '^\d{5,20}:[A-Za-z0-9_-]{20,}$') { throw 'Token format is invalid; copy the Bot Token from @BotFather.' }
            Say '[3/5] Optional AI provider (per-user consent is still required in Telegram)'
            while ($true) {
                $provider = 'off'
                if (-not $offline) { $provider = Choose-Provider }
                try { $providerConfig = Collect-Provider $provider }
                catch { Say 'Provider setup failed. Choose it again, check its settings, or select No AI.'; continue }
                if ($null -ne $providerConfig) { break }
            }
            $providers = @()
            $fallbackEnabled = $false
            $liveSmoke = $false
            if ($provider -ne 'off') { $providers += $providerConfig }
            if ($provider -notin @('off', 'ollama', 'local_compatible')) {
                if ((Ask 'Add a fallback provider and allow one alternate attempt on provider failure? [y/N]') -match '^[yY]$') {
                    $backup = Choose-Provider
                    if ($backup -eq $provider) { throw 'Fallback must be a different provider.' }
                    if ($backup -ne 'off') {
                        $backupConfig = Collect-Provider $backup
                        if ($null -ne $backupConfig) { $providers += $backupConfig; $fallbackEnabled = $true }
                    }
                }
                Say 'Optional LIVE check sends short fictional search/extraction tasks and can incur API charges.'
                $liveSmoke = (Ask 'Run those provider checks now? [y/N]') -match '^[yY]$'
            }
            $payload = @{ version = 1; telegram = @{ bot_token = $token }; llm = @{
                active_provider = $provider; providers = @($providers); fallback_enabled = $fallbackEnabled
            }; live_smoke = $liveSmoke }
            $json = ConvertTo-Json -InputObject $payload -Depth 8 -Compress
            if ([Text.Encoding]::UTF8.GetByteCount($json) -gt 16383) { throw 'Configuration is too large.' }
            while ($true) {
                Say '[4/5] Telegram getMe, runtime configuration and optional provider validation'
                Say '[5/5] Starting application; wait for its readiness message. Ctrl+C stops this bot.'
                $OutputEncoding = New-Object Text.UTF8Encoding $false
                $ownsBot = $true
                # Preserve the native exit code even when Windows PowerShell treats
                # sanitized Docker stderr as a nonterminating error record.
                $previousErrorAction = $ErrorActionPreference
                try {
                    $ErrorActionPreference = 'Continue'
                    $json | & docker @compose run --rm -T --no-deps --name parley-bot --label "parley.launch.session=$sessionId" bot python -m pcintel launch
                    $result = $LASTEXITCODE
                } finally { $ErrorActionPreference = $previousErrorAction }
                if ($result -notin @(2, 3)) { break }
                if ($result -eq 3) {
                    Say 'Telegram network check failed; credentials retained in memory. Check the network, then retry without re-entering keys.'
                } else {
                    Say 'Startup failed; credentials retained in memory. Read the stage/code above before choosing the next step.'
                    if ($liveSmoke) { Say 'Retrying also repeats optional LIVE provider checks and may incur API charges.' }
                }
                do { $nextStep = Ask '[1] Retry same configuration [2] Change settings [3] Exit' }
                while ($nextStep -notin @('1', '2', '3', ''))
                if ($nextStep -eq '2') { $changeSettings = $true }
                if ($nextStep -ne '1') { break }
            }
        } catch {
            # Only launcher-authored exceptions reach here; never echo arbitrary HTTP/process exceptions.
            Say 'Setup failed. Check the preceding Docker status and configuration.'
            if ($script:networkRestoreFailed) { $result = 1 } else { $result = 2 }
            if ($result -eq 2) { $changeSettings = (Ask '[2] Change settings [3] Exit') -eq '2' }
        } finally {
            $token = $null; $providerConfig = $null; $backupConfig = $null; $providers = $null; $payload = $null; $json = $null
        }
        if ($changeSettings) { continue }
        break
    }
} catch {
    Say 'Parley could not start. Check Docker Desktop, Compose v2, project files and free disk space.'
    $result = 1
} finally {
    if ($script:pullNetworkOpen) {
        $ErrorActionPreference = 'Continue'
        & docker @compose --profile local-ai up -d --wait --wait-timeout 180 ollama | Out-Host
    }
    if ($ownsBot) {
        $ErrorActionPreference = 'Continue'
        $actualSession = & docker inspect --format '{{index .Config.Labels "parley.launch.session"}}' parley-bot 2>$null
        if ($LASTEXITCODE -eq 0 -and $actualSession -eq $sessionId) { & docker stop --time 20 parley-bot *> $null }
    }
}
exit $result
