# Source manually inside a Bash workspace with --hooks enabled.
# Uses history only if the history index changed. Does not inspect raw input.
_rcli_last=$HISTCMD
_rcli_prompt() {
    local rc=$? cmd
    if [[ $HISTCMD != "$_rcli_last" ]]; then
        _rcli_last=$HISTCMD
        cmd=$(HISTTIMEFORMAT= builtin history 1) || return 0
        [[ $cmd =~ ^[[:space:]]*[0-9]+[[:space:]]{2}(.*)$ ]] || return 0
        cmd=${BASH_REMATCH[1]}
        [[ -n $cmd && $cmd != *'__REMOTE_CLI_'* && $cmd != ' '* ]] || return 0
        printf '\033]777;rcli;%d;%s\007' "$rc" "$(printf '%s' "$cmd" | base64 | tr -d '\n')"
    fi
    return 0
}
PROMPT_COMMAND=(_rcli_prompt "${PROMPT_COMMAND[@]}")
