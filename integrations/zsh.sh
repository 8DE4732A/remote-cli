# Source manually inside a Zsh workspace with --hooks enabled.
autoload -Uz add-zsh-hook
_rcli_start() { _rcli_submitted=$1 }
_rcli_done() {
    local rc=$? cmd=$_rcli_submitted
    unset _rcli_submitted
    [[ -n $cmd && $cmd != *'__REMOTE_CLI_'* && $cmd != ' '* ]] || return 0
    printf '\033]777;rcli;%d;%s\007' "$rc" "$(printf '%s' "$cmd" | base64 | tr -d '\n')"
}
add-zsh-hook preexec _rcli_start
add-zsh-hook precmd _rcli_done
