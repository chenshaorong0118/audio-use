#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail

is_checkout() {
    [[ -f "$1/pyproject.toml" && -f "$1/agent/cli.py" && -f "$1/gateway/server.py" && -f "$1/SKILL.md" ]]
}

find_uv() {
    if command -v uv >/dev/null 2>&1; then
        command -v uv
    elif [[ -x "$HOME/.local/bin/uv" ]]; then
        echo "$HOME/.local/bin/uv"
    elif [[ -x "$HOME/.cargo/bin/uv" ]]; then
        echo "$HOME/.cargo/bin/uv"
    fi
}

main() {
    local skip_agent=false skip_driver=false extra uv_bin bootstrap root
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --skip-agent) skip_agent=true ;;
            --skip-driver) skip_driver=true ;;
            -h|--help) echo 'Usage: bash install.sh [--skip-agent] [--skip-driver]'; return ;;
            *) echo "Unknown option: $1" >&2; return 2 ;;
        esac
        shift
    done
    case "$(uname -s)" in
        Darwin) extra=macos ;;
        Linux) extra=gateway,mcp ;;
        *) echo 'Use install.ps1 on Windows 11.' >&2; return 1 ;;
    esac

    root=$PWD
    if ! is_checkout "$root" && [[ -n ${BASH_SOURCE[0]:-} ]]; then
        root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
    fi
    if ! is_checkout "$root"; then
        root="$HOME/audio-use"
        if [[ -e "$root" || -L "$root" ]]; then
            local changes prefix
            if [[ -L "$root" ]] || ! is_checkout "$root" ||
                ! prefix=$(git -C "$root" rev-parse --show-prefix) || [[ -n "$prefix" ]]; then
                echo "Existing path is not an Audio Use checkout: $root" >&2
                return 1
            fi
            changes=$(git -C "$root" status --porcelain --untracked-files=no)
            if [[ -n "$changes" ]]; then
                echo "Existing checkout has local changes. Review them and run from $root." >&2
                return 1
            fi
            if [[ -e "$root/.codex/config.toml" || -e "$root/.mcp.json" || -e "$root/.cursor/mcp.json" ||
                  -e "$root/.agents/skills/audio-use/SKILL.md" || -e "$root/.claude/skills/audio-use/SKILL.md" ||
                  -e "$root/.cursor/skills/audio-use/SKILL.md" ]]; then
                echo "Keeping existing project registrations in $root. Run install-agent there to refresh them."
                skip_agent=true
            fi
        else
            git clone --depth 1 https://github.com/chenshaorong0118/audio-use.git "$root"
        fi
    fi
    cd -- "$root"
    if ! is_checkout "$PWD"; then
        echo 'The Audio Use checkout is incomplete.' >&2
        return 1
    fi

    uv_bin=$(find_uv)
    local python=.venv/bin/python
    if [[ -L .venv ]]; then
        echo 'Move the .venv symlink before installing.' >&2
        return 1
    elif [[ -e .venv ]]; then
        if [[ ! -f .venv/pyvenv.cfg ]] || ! "$python" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.prefix == sys.base_prefix)'; then
            echo 'Move the existing .venv and rerun to create a Python 3.12 environment.' >&2
            return 1
        fi
    elif [[ -n "$uv_bin" ]]; then
        "$uv_bin" venv --python 3.12 .venv
    else
        if ! command -v python3.12 >/dev/null 2>&1; then
            echo 'Install uv with curl -LsSf https://astral.sh/uv/install.sh | sh, or install Python 3.12, then rerun.' >&2
            return 1
        fi
        bootstrap=$(command -v python3.12)
        "$bootstrap" -m venv .venv
    fi
    if [[ -n "$uv_bin" ]]; then
        "$uv_bin" pip install --python "$python" -e ".[${extra}]"
    else
        if ! "$python" -m pip --version >/dev/null 2>&1; then
            "$python" -m ensurepip --upgrade
        fi
        "$python" -m pip install -e ".[${extra}]"
    fi

    if [[ "$extra" == macos && "$skip_driver" == false ]]; then
        if [[ -d /Library/Audio/Plug-Ins/HAL/AudioUseVirtualAudio.driver ]]; then
            echo 'AudioUseVirtualAudio.driver is already installed.'
        elif (xcode-select -p && xcrun --find clang) >/dev/null 2>&1; then
            echo 'Building AudioUseVirtualAudio.driver. Installation uses sudo and restarts CoreAudio.'
            if ! (cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh); then
                echo 'Driver installation failed. Retry from drivers/macos-virtual-mic when ready.' >&2
            fi
        else
            echo 'Install Xcode command line tools with xcode-select --install, then rerun for the virtual driver.' >&2
        fi
    fi

    if [[ "$skip_agent" == false ]]; then
        if ! .venv/bin/audio-use install-agent --client auto --scope project --command "$PWD/.venv/bin/audio-use-mcp"; then
            echo 'Agent setup needs attention. Resolve the installer message and rerun install-agent.' >&2
        fi
    fi
    if ! .venv/bin/audio-use doctor --json --no-token-file; then
        echo 'Doctor could not complete its installation check.' >&2
    fi
    printf '\n1. Run %q gateway (audio-use gateway).\n' "$PWD/.venv/bin/audio-use"
    echo '2. If you need a voice API Key, open http://127.0.0.1:8765 to configure OpenAI or Gemini and an optional custom server URL, then use Audio Use from your agent.'
}

main "$@"
