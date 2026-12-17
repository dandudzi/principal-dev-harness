#!/bin/sh
set -eu

required_python='3.15'
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python_command=${PYTHON:-python3}

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

install_completion() (
    source_file=$1
    target=$2
    destination=${target%/*}
    marker='# Managed by the Principal Dev Harness installer.'
    if [ -L "$target" ] || { [ -e "$target" ] && {
        [ ! -f "$target" ] || ! head -n 2 "$target" | grep -Fxq "$marker"
    }; }; then
        printf 'Keeping existing shell completion at %s.\n' "$target" >&2
        return 0
    fi

    if mkdir -p "$destination" && temporary=$(mktemp "$destination/.harness-completion.XXXXXX"); then
        trap 'rm -f -- "$temporary"' EXIT
        if cp "$source_file" "$temporary" && mv -f "$temporary" "$target"; then
            printf 'Installed shell completion at %s.\n' "$target"
            return 0
        fi
    fi
    printf 'Could not install shell completion at %s.\n' "$target" >&2
    return 0
)

if ! command -v "$python_command" >/dev/null 2>&1; then
    fail "Python $required_python.x is required. Install it and set PYTHON if needed."
fi

python_version=$("$python_command" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
if [ "$python_version" != "$required_python" ]; then
    fail "Python $required_python.x is required; found $python_version."
fi

version=$("$python_command" -c 'import sys, tomllib; from pathlib import Path; print(tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["project"]["version"])' "$script_dir/pyproject.toml")
case "$version" in
    ''|*[!0-9A-Za-z._-]*) fail 'The package version is not safe for an install directory.' ;;
esac

local_root=${HOME:?HOME must be set}/.local
install_root=$local_root/share/principal-dev-harness
bin_dir=$local_root/bin
command_link=$bin_dir/harness

mkdir -p "$install_root/venvs" "$bin_dir"
# Keep the check and command switch together across concurrent installer runs.
exec 9<"$install_root"
"$python_command" -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'

if [ -L "$command_link" ]; then
    command_target=$(readlink "$command_link") || fail "Could not read $command_link; it was left unchanged."
    case "$command_target" in
        "$install_root"/venvs/*/bin/harness) ;;
        *) fail "$command_link does not point to a Principal Dev Harness install; it was left unchanged." ;;
    esac
    if [ -x "$command_link" ]; then
        installed_version=$("$command_link" --version) || fail 'Could not read the installed Harness version.'
        installed_python=${command_target%/harness}/python
        # The existing virtual environment already includes pip and its PEP 440 version parser.
        order=$("$installed_python" -I -c '
import sys
from pip._vendor.packaging.version import Version

installed, available = map(Version, sys.argv[1:])
print((installed > available) - (installed < available))
' "$installed_version" "$version") || fail 'Could not compare Harness versions.'
        case "$order" in
            1)
                printf 'A newer Harness version is already installed (%s). This installer provides %s.\n' "$installed_version" "$version"
                exit 0
                ;;
            0) prompt="Reinstall Harness $version?" ;;
            -1) prompt="Upgrade Harness from $installed_version to $version?" ;;
            *) fail 'Could not compare Harness versions.' ;;
        esac
        printf '%s [y/N] ' "$prompt"
        read -r answer || answer=
        case "$answer" in
            [yY]|[yY][eE][sS]) ;;
            *)
                printf 'Keeping Harness %s.\n' "$installed_version"
                exit 0
                ;;
        esac
    fi
elif [ -e "$command_link" ]; then
    fail "$command_link exists and is not a link; it was left unchanged."
fi

environment=$(mktemp -d "$install_root/venvs/$version.XXXXXX")
candidate_link=$bin_dir/.harness-${environment##*/}
activated=false
cleanup() {
    rm -f "$candidate_link"
    if [ "$activated" = false ] && [ "$(readlink "$command_link" 2>/dev/null || true)" != "$environment/bin/harness" ]; then
        rm -rf "$environment"
    fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

"$python_command" -m venv "$environment"
if ! "$environment/bin/python" -m pip install "$script_dir"; then
    fail "Installation failed. The existing harness command was left unchanged."
fi

if ! installed_version=$("$environment/bin/harness" --version) || [ "$installed_version" != "$version" ]; then
    fail "Installed harness version verification failed. The existing harness command was left unchanged."
fi

ln -s "$environment/bin/harness" "$candidate_link"
mv -f "$candidate_link" "$command_link"
activated=true

bash_user_dir=${BASH_COMPLETION_USER_DIR-}
while [ "${bash_user_dir#:}" != "$bash_user_dir" ]; do
    bash_user_dir=${bash_user_dir#:}
done
bash_user_dir=${bash_user_dir%%:*}
bash_user_dir=${bash_user_dir:-${XDG_DATA_HOME:-$local_root/share}/bash-completion}
zsh_completion="$script_dir/completions/zsh/_harness"
install_completion "$zsh_completion" "$local_root/share/zsh/site-functions/_harness"
# Oh My Zsh adds its custom completion directory to fpath before compinit.
oh_my_zsh=${ZSH:-$HOME/.oh-my-zsh}
if [ -f "$oh_my_zsh/oh-my-zsh.sh" ]; then
    zsh_custom=${ZSH_CUSTOM:-$oh_my_zsh/custom}
    install_completion "$zsh_completion" "$zsh_custom/completions/_harness"
fi
install_completion "$script_dir/completions/bash/harness.bash" "$bash_user_dir/completions/harness.bash"
printf 'For shell completion setup, see the Install section in AGENTS.md.\n'

case ":${PATH-}:" in
    *":$bin_dir:"*) ;;
    *) printf 'Add %s to PATH to run harness from any directory.\n' "$bin_dir" ;;
esac
printf 'Installed Principal Dev Harness %s.\n' "$version"
