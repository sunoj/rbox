# Install and supervise the optional HiBoss producer as the dedicated build user.
# Consumes HIBOSS_PAYLOAD, HOME, user and box_name from ensure; requires root and util-linux.
set -eu
test "$(uname -m)" = x86_64
python3 -c 'import sys; assert sys.version_info >= (3, 11), "HiBoss node needs Python 3.11+"'
install -m 0755 "$HIBOSS_PAYLOAD/hiboss" /usr/local/bin/hiboss
install -m 0755 "$HIBOSS_PAYLOAD/hiboss-node.py" /usr/local/bin/hiboss-node.py
install -m 0644 "$HIBOSS_PAYLOAD/hiboss_work.py" /usr/local/bin/hiboss_work.py
install -m 0644 "$HIBOSS_PAYLOAD/hiboss_definition.py" /usr/local/bin/hiboss_definition.py
if [ ! -d "$HOME/.config" ]; then
    install -d -m 0700 -o "$user" "$HOME/.config"
elif [ "$(stat -c %u "$HOME/.config")" = 0 ]; then
    chown "$user" "$HOME/.config"
fi
install -d -m 0700 -o "$user" "$HOME/.config/hiboss"
config="$HOME/.config/hiboss/config.json"
if [ -f "$HIBOSS_PAYLOAD/config.json" ]; then
    install -m 0600 -o "$user" "$HIBOSS_PAYLOAD/config.json" "$config"
elif [ -f /root/.config/hiboss/config.json ] && [ ! -e "$config" ]; then
    install -m 0600 -o "$user" /root/.config/hiboss/config.json "$config"
    rm /root/.config/hiboss/config.json
fi
pid_file="$HOME/.rbox/hiboss-node.pid"
pid=$(cat "$pid_file" 2>/dev/null || true)
case "$pid" in
    ''|*[!0-9]*|0|1) ;;
    *)
        if runuser -u "$user" -- kill -TERM -- "-$pid" 2>/dev/null; then
            sleep 1
            runuser -u "$user" -- kill -KILL -- "-$pid" 2>/dev/null || true
        fi
        ;;
esac
rm -f "$pid_file"
if [ ! -f "$config" ]; then
    printf '%s\n' "$box_name has no HiBoss identity"
    return 0
fi
log="$HOME/.rbox/hiboss-node.log"
touch "$log"
chown "$user" "$log"
chmod 0600 "$log"
# Sanitize before runuser forks: its waiting parent must not retain the delivery session.
python3 -c 'import os, sys
os.closerange(3, os.sysconf("SC_OPEN_MAX"))
os.execvp(sys.argv[1], sys.argv[1:])
' runuser -u "$user" -- env HOME="$HOME" PATH=/usr/local/bin:/usr/bin:/bin \
    RBOX_BOX_NAME="$box_name" HIBOSS_PROJECT=rbox setsid nohup bash -c '
    umask 077
    cd "$HOME" || exit 1
    echo "$$" > "$HOME/.rbox/hiboss-node.pid" || exit 1
    while :; do
        python3 /usr/local/bin/hiboss-node.py || true
        sleep 30
    done
' </dev/null >>"$log" 2>&1 &
sleep 1
pid=$(cat "$pid_file")
runuser -u "$user" -- kill -0 "$pid"
