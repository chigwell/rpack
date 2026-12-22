#!/bin/sh
# Exercise rpack as a subprocess with deterministic Git responses.
set -eu
fixture=$(dirname "$0")
while [ "$1" = "-c" ]; do shift 2; done
printf '%s\n' "$1" >> "$fixture/log"
case "$1" in
    init) ;;
    remote) basename "$4" > origin ;;
    ls-remote)
        env | cut -d= -f1 > "$fixture/env-keys"
        printf '%s\n' "$GIT_ALLOW_PROTOCOL" "$GIT_CONFIG_GLOBAL" > "$fixture/env-values"
        cat "$fixture/$(basename "$3")/refs" ;;
    fetch)
        for arg in "$@"; do sha=$arg; done
        printf '%s/%s/%s\n' "$fixture" "$(cat origin)" "$sha" > repo ;;
    rev-parse) basename "$(cat repo)" ;;
    ls-tree) cat "$(cat repo)/tree" ;;
    cat-file)
        case "$2" in
            -s) wc -c < "$(cat repo)/$3" ;;
            blob) cat "$(cat repo)/$3" ;;
            *) exit 1 ;;
        esac ;;
    *) exit 1 ;;
esac
