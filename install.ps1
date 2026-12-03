# SPDX-License-Identifier: MIT
param(
    [switch]$SkipAgent
)

# Scope preferences and helper functions to this script, including when invoked with iex.
& {
    param($SkipAgent, $ScriptDirectory)
    $ErrorActionPreference = 'Stop'
    $PSNativeCommandUseErrorActionPreference = $false

    function Test-AudioUseCheckout($Directory) {
        foreach ($File in 'pyproject.toml', 'agent/cli.py', 'gateway/server.py', 'SKILL.md') {
            if (-not (Test-Path -LiteralPath (Join-Path $Directory $File) -PathType Leaf)) { return $false }
        }
        return $true
    }

    function Invoke-InstallCommand($Executable, [string[]]$Arguments) {
        & $Executable @Arguments
        if ($LASTEXITCODE -ne 0) { throw "$Executable failed with exit code $LASTEXITCODE." }
    }

    $Root = (Get-Location).Path
    if (-not (Test-AudioUseCheckout $Root) -and $ScriptDirectory) { $Root = $ScriptDirectory }
    if (-not (Test-AudioUseCheckout $Root)) {
        $Root = Join-Path $HOME 'audio-use'
        if (Test-Path -LiteralPath $Root) {
            $Existing = Get-Item -LiteralPath $Root -Force
            if (($Existing.Attributes -band [IO.FileAttributes]::ReparsePoint) -or -not (Test-AudioUseCheckout $Root)) {
                throw "Existing path is not an Audio Use checkout: $Root"
            }
            $Prefix = git -C $Root rev-parse --show-prefix
            if ($LASTEXITCODE -ne 0 -or $Prefix) { throw "Expected a Git checkout at $Root." }
            $Changes = git -C $Root status --porcelain --untracked-files=no
            if ($LASTEXITCODE -ne 0) { throw "Could not check the state of $Root." }
            if ($Changes) { throw "Existing checkout has local changes. Review them and run from $Root." }
            $Integrations = '.codex/config.toml', '.mcp.json', '.cursor/mcp.json', '.agents/skills/audio-use/SKILL.md',
                '.claude/skills/audio-use/SKILL.md', '.cursor/skills/audio-use/SKILL.md'
            foreach ($File in $Integrations) {
                if (Test-Path -LiteralPath (Join-Path $Root $File)) {
                    Write-Host "Keeping existing project registrations in $Root. Run install-agent there to refresh them."
                    $SkipAgent = $true
                    break
                }
            }
        } else {
            Invoke-InstallCommand git @('clone', '--depth', '1', 'https://github.com/chenshaorong0118/audio-use.git', $Root)
        }
    }
    if (-not (Test-AudioUseCheckout $Root)) { throw 'The Audio Use checkout is incomplete.' }

    Push-Location -LiteralPath $Root
    try {
        $Uv = (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if (-not $Uv) {
            foreach ($Directory in '.local/bin', '.cargo/bin') {
                $Candidate = Join-Path $HOME "$Directory/uv.exe"
                if (Test-Path -LiteralPath $Candidate -PathType Leaf) { $Uv = $Candidate; break }
            }
        }
        $Python = Join-Path $Root '.venv/Scripts/python.exe'
        if (Test-Path -LiteralPath '.venv') {
            if ((Get-Item -LiteralPath '.venv' -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Move the .venv junction or symlink before installing.'
            }
            if (-not (Test-Path -LiteralPath '.venv/pyvenv.cfg' -PathType Leaf) -or -not (Test-Path -LiteralPath $Python -PathType Leaf)) {
                throw 'Move the existing .venv and rerun to create a Python 3.12 environment.'
            }
            & $Python -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.prefix == sys.base_prefix)'
            if ($LASTEXITCODE -ne 0) { throw 'Move the existing .venv and rerun to create a Python 3.12 environment.' }
        } elseif ($Uv) {
            Invoke-InstallCommand $Uv @('venv', '--python', '3.12', '.venv')
        } else {
            $Launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($Launcher) {
                & $Launcher.Source '-3.12' --version
                if ($LASTEXITCODE -ne 0) { $Launcher = $null }
            }
            if (-not $Launcher) {
                throw 'Install uv with winget install --id astral-sh.uv -e, or install Python 3.12 with its py launcher, then rerun.'
            }
            Invoke-InstallCommand $Launcher.Source @('-3.12', '-m', 'venv', '.venv')
        }
        if ($Uv) {
            Invoke-InstallCommand $Uv @('pip', 'install', '--python', $Python, '-e', '.[windows]')
        } else {
            if ((& $Python -c "import importlib.util; print(bool(importlib.util.find_spec('pip')))") -ne 'True') {
                Invoke-InstallCommand $Python @('-m', 'ensurepip', '--upgrade')
            }
            Invoke-InstallCommand $Python @('-m', 'pip', 'install', '-e', '.[windows]')
        }

        $AudioUse = Join-Path $Root '.venv/Scripts/audio-use.exe'
        if (-not $SkipAgent) {
            $Mcp = Join-Path $Root '.venv/Scripts/audio-use-mcp.exe'
            & $AudioUse install-agent --client auto --scope project --command $Mcp
            if ($LASTEXITCODE -ne 0) { Write-Warning 'Agent setup needs attention. Resolve the installer message and rerun install-agent.' }
        }
        & $AudioUse doctor --json --no-token-file
        if ($LASTEXITCODE -ne 0) { Write-Warning 'Doctor could not complete its installation check.' }
        $Quoted = $AudioUse.Replace("'", "''")
        Write-Host "`n1. Run & '$Quoted' gateway (audio-use gateway)."
        Write-Host '2. If you need a voice API Key, open http://127.0.0.1:8765 to configure OpenAI or Gemini and an optional custom server URL, then use Audio Use from your agent.'
    } finally {
        Pop-Location
    }
} ($SkipAgent -or ($args -contains '--skip-agent')) $PSScriptRoot
