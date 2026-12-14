#!/bin/sh
set -eu

label=local.market-structure-eth-minute.keep-awake
project=market-structure-eth-minute
domain="gui/$(id -u)"
job="$domain/$label"
plist="$HOME/Library/LaunchAgents/$label.plist"

case "${1:-}" in
    watch)
        docker_cli=$2
        context=$3
        project=$4
        containers=$("$docker_cli" --context "$context" container ls --quiet \
            --filter "label=com.docker.compose.project=$project" \
            --filter 'label=com.docker.compose.service=collector' \
            --filter 'label=com.docker.compose.oneoff=False' \
            --filter 'status=running' 2>/dev/null) || exit 0
        [ -n "$containers" ] || exit 0
        # The macOS assertion lasts exactly as long as the host-side Docker wait.
        container=$(printf '%s\n' "$containers" | head -n 1)
        exec /usr/bin/caffeinate -i "$docker_cli" --context "$context" container wait "$container" >/dev/null
        ;;
    install)
        docker_cli=$(command -v docker)
        context=$("$docker_cli" context show)
        script="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
        mkdir -p "$(dirname "$plist")"
        staged=$(mktemp "${plist}.XXXXXX")
        trap 'rm -f "$staged"' EXIT
        /usr/bin/plutil -create xml1 "$staged"
        /usr/bin/plutil -insert Label -string "$label" "$staged"
        /usr/bin/plutil -insert RunAtLoad -bool YES "$staged"
        /usr/bin/plutil -insert StartInterval -integer 5 "$staged"
        /usr/bin/plutil -insert ThrottleInterval -integer 5 "$staged"
        /usr/bin/plutil -insert ProgramArguments -array "$staged"
        for arg in /bin/sh "$script" watch "$docker_cli" "$context" "$project"; do
            /usr/bin/plutil -insert ProgramArguments -string "$arg" -append "$staged"
        done
        /usr/bin/plutil -lint -s "$staged"
        if launchctl print "$job" >/dev/null 2>&1; then
            launchctl bootout "$job"
        fi
        mv -f "$staged" "$plist"
        launchctl enable "$job"
        launchctl bootstrap "$domain" "$plist"
        printf '已安装行情采集防空闲睡眠服务（Docker context: %s）\n' "$context"
        ;;
    status)
        launchctl print "$job"
        ;;
    uninstall)
        if launchctl print "$job" >/dev/null 2>&1; then
            launchctl bootout "$job"
        fi
        rm -f "$plist"
        ;;
    *)
        printf '用法：sh %s {install|status|uninstall}\n' "$0" >&2
        exit 2
        ;;
esac
