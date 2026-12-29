# Source manually in a Bash workspace with --hooks enabled.
# Compare history entry numbers so ignored commands never reuse an earlier record.
_rcli_last=
_rcli_prompt() {
    local rc=$? entry cmd number
    local pattern='^[[:space:]]*([0-9]+)[[:space:]][[:space:]](.*)$'
    entry=$(HISTTIMEFORMAT= builtin history 1) || return 0
    [[ $entry =~ $pattern ]] || return 0
    number=${BASH_REMATCH[1]}
    cmd=${BASH_REMATCH[2]}
    [[ $number != "$_rcli_last" ]] || return 0
    _rcli_last=$number
    [[ -n $cmd && $cmd != *'__REMOTE_CLI_'* && $cmd != ' '* ]] || return 0
    printf '\033]777;rcli;%d;%s\007' "$rc" "$(printf '%s' "$cmd" | base64 | tr -d '\n')"
    return 0
}
if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then
    PROMPT_COMMAND=(_rcli_prompt "${PROMPT_COMMAND[@]}")
else
    PROMPT_COMMAND="_rcli_prompt${PROMPT_COMMAND:+; $PROMPT_COMMAND}"
fi
