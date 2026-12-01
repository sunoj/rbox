# Shared toolchain PATH for job environments and managed login profiles.
# Exports PATH/profile helpers and provider-aware bootstrap_bytes; uses stdlib shell quoting.
import re
import shlex

TOOLCHAIN = "$HOME/.cargo/bin:$HOME/.foundry/bin:$HOME/.rbox/tools/node/bin"


def job_path() -> str:
    return TOOLCHAIN + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def proxy_env() -> str:
    """Preserve only set proxy variables, expanded by the remote Bash shell."""
    names = ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
    return " ".join('${' + name + '+"' + name + '=$' + name + '"}' for name in names)


def profile_script(user: str, installer: bytes) -> bytes:
    command = (f'\nrunuser -u {shlex.quote(user)} -- env -i HOME="$HOME" '
               f'USER={shlex.quote(user)} LOGNAME={shlex.quote(user)} '
               f'/usr/bin/python3 - {shlex.quote(TOOLCHAIN)} <<\'RBOX_PROFILE_PATH\'\n')
    return command.encode() + installer + b"\nRBOX_PROFILE_PATH\n"


def bootstrap_bytes(via: str, content: bytes) -> bytes:
    """Inject remote proxy expansions only for Simular; safe for nested assembly."""
    if via != "simular":
        return content
    assignments = proxy_env().encode() + b" "
    return re.sub(rb"env -i (?!" + re.escape(assignments) + rb")",
                  lambda match: match[0] + assignments, content)
