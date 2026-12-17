# Managed by the Principal Dev Harness installer.

_principal_dev_harness_complete() {
    local choices current_token before_cursor
    local run_options='-h --help --version --set'
    COMPREPLY=()

    before_cursor=${COMP_LINE:0:COMP_POINT}
    current_token=${before_cursor##*[[:space:]]}
    # Readline can split an assignment at the equals sign.
    [[ $current_token == *=* || $3 == --set ]] && return 0

    if (( COMP_CWORD == 1 )); then
        choices="run init history list resume $run_options"
    else
        case ${COMP_WORDS[1]} in
            run|-*) choices=$run_options ;;
            list)
                choices='-h --help'
                if (( COMP_CWORD == 2 )); then
                    choices="$choices session"
                fi
                ;;
            init|history|resume) choices='-h --help' ;;
            *) return 0 ;;
        esac
    fi

    COMPREPLY=( $(compgen -W "$choices" -- "$2") ) || return 0
}

complete -F _principal_dev_harness_complete harness
