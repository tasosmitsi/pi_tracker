#!/bin/sh
# Installs the Pi's system files from this folder, only those that changed:
# the tracker's unit and its rights to the GPS, the WireGuard tunnel home and
# the timer that keeps it up, and the SSH firewall. Run it on the Pi; autosync
# can run it after a sync.
#
# With the overlay file system on, nothing installed would survive a reboot,
# so it only reports what's out of date. With --try it installs into the
# overlay anyway, as a trial the next reboot undoes; later runs, autosync's
# included, keep the trial going until then.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
root=${DESTDIR:-}       # installs under this folder instead of /; for the tests

say() { echo "deploy: $*"; }
warn() { echo "deploy: $*" >&2; }

is_pi() {
    [ -r /proc/device-tree/model ] && tr -d '\0' </proc/device-tree/model | grep -q 'Raspberry Pi'
}
if [ -z "$root" ] && ! is_pi; then
    warn "this is for the Pi; the PiVPN box has pivpn-box/install.sh"
    exit 1
fi

# --via is for the rerun with sudo, which drops SSH_CONNECTION: the interface
# this SSH session came in on, so the SSH firewall can't cut it off
try=no
via=unset
while [ $# -gt 0 ]; do
    case "$1" in
        --try) try=yes ;;
        --via) via=${2-}; shift ;;
        *) warn "unknown option: $1"; exit 2 ;;
    esac
    shift
done
if [ "$via" = unset ]; then
    via=""
    if [ -n "${SSH_CONNECTION:-}" ]; then
        addr=$(echo "$SSH_CONNECTION" | cut -d ' ' -f 3)
        via=$(ip -o addr show | awk -v a="$addr" '{ split($4, p, "/"); if (p[1] == a) { print $2; exit } }')
    fi
fi

if [ "$(id -u)" -ne 0 ]; then
    if ! sudo -n true 2>/dev/null; then
        warn "needs sudo without a password; or run it as: sudo sh $0"
        exit 1
    fi
    if [ "$try" = yes ]; then set -- --try; else set --; fi
    exec sudo -n sh "$0" --via "$via" "$@"
fi

# With the overlay on, installing only makes sense as a trial. Its mark is in
# /run, which a reboot clears along with the trial
mark="$root/run/pi-tracker-deploy-trial"
report=no       # only report what's out of date
if [ "$(findmnt -n -o FSTYPE /)" = overlay ]; then
    if [ "$try" = yes ]; then
        mkdir -p "$root/run"
        : >"$mark"
    fi
    if [ -e "$mark" ]; then
        say "trial: everything goes to RAM, and the next reboot undoes it"
    else
        report=yes
    fi
elif [ "$try" = yes ]; then
    warn "--try needs the overlay file system on: with it off, everything would stay. Without --try this installs for good"
    exit 1
fi

stale=""        # what reporting kept out, one per line
did=no          # anything installed, enabled or started
reload=no       # a unit file changed

# put SRC DEST MODE: installs SRC as DEST if they differ; true if it did
put() {
    if cmp -s "$1" "$root$2"; then return 1; fi
    if [ "$report" = yes ]; then
        stale="$stale
  $2"
        return 1
    fi
    install -D -m "$3" "$1" "$root$2"
    say "installed $2"
    did=yes
}

# unit SRC: put for a systemd unit file
unit() {
    put "$1" "/etc/systemd/system/$(basename "$1")" 0644 || return 1
    reload=yes
}

# enable UNIT...: enables the ones that aren't yet
enable() {
    for u in "$@"; do
        if systemctl is-enabled --quiet "$u"; then continue; fi
        if [ "$report" = yes ]; then
            stale="$stale
  enable $u"
            continue
        fi
        systemctl enable --quiet "$u"
        say "enabled $u"
        did=yes
    done
}

# start UNIT: starts it if it isn't running
start() {
    if systemctl is-active --quiet "$1"; then return 0; fi
    systemctl start "$1" || return 1
    say "started $1"
    did=yes
}

restart() {
    systemctl restart "$1" || return 1
    say "restarted $1"
    did=yes
}

# The tools the tunnel and the firewall need
missing=""
command -v wg-quick >/dev/null || missing="$missing wireguard-tools"
command -v nft >/dev/null || missing="$missing nftables"
if [ -n "$missing" ]; then
    if [ "$report" = yes ]; then
        stale="$stale
  packages:$missing"
    else
        say "installing$missing"
        export DEBIAN_FRONTEND=noninteractive
        # Without recommends: the kernel has WireGuard, no DKMS module needed
        apt-get install -y --no-install-recommends $missing >/dev/null ||
            { apt-get update >/dev/null && apt-get install -y --no-install-recommends $missing >/dev/null; } ||
            { warn "couldn't install$missing"; exit 1; }
        did=yes
    fi
fi

# The tracker's own unit. Enabling it stays yours (README.md, Run as a service)
tracker=same
if unit "$here/pi-tracker/pi-tracker@.service"; then tracker=new; fi

# The tracker's rights to the modem's GNSS, for the user it runs as: the one
# running this. polkit picks the rule up by itself
user=${SUDO_USER:-}
if [ -n "$user" ] && [ "$user" != root ]; then
    rule=$(mktemp)
    sed "s/@USER@/$user/g" "$here/polkit/pi-tracker.rules" >"$rule"
    put "$rule" /etc/polkit-1/rules.d/50-pi-tracker.rules 0644 || :
    rm -f "$rule"
else
    warn "the GPS rule for polkit isn't installed: run this as yourself (sh $0), so it knows the tracker's user"
fi

# The SSH firewall, unless it would block the interface this session uses
firewall=same
nft_file="$here/ssh-firewall/ssh-firewall.nft"
if [ -n "$via" ] && ! grep -v '^[[:space:]]*#' "$nft_file" | grep -qF "\"$via\""; then
    warn "SSH firewall not deployed: it would block SSH on $via, which this session uses; add \"$via\" to ssh-firewall.nft first"
    firewall=skip
else
    if put "$nft_file" /etc/ssh-firewall.nft 0644; then firewall=new; fi
    if unit "$here/ssh-firewall/ssh-firewall.service"; then firewall=new; fi
fi

# The tunnel home. wg0.conf is yours (not in git), made from wg0.conf.example
tunnel=same
conf="$here/wireguard/wg0.conf"
if [ -f "$conf" ]; then
    if grep -v '^[[:space:]]*#' "$conf" | grep -q '<'; then
        warn "wireguard/wg0.conf still has <placeholders>, not installed"
    elif put "$conf" /etc/wireguard/wg0.conf 0600; then
        tunnel=new
    fi
fi
put "$here/wireguard/wg-home-check" /usr/local/sbin/wg-home-check 0755 || :
unit "$here/wireguard/wg-home-check.service" || :
timer=same
if unit "$here/wireguard/wg-home-check.timer"; then timer=new; fi

if [ "$reload" = yes ]; then systemctl daemon-reload; fi

if [ "$firewall" != skip ]; then enable ssh-firewall.service; fi
if [ -f "$root/etc/wireguard/wg0.conf" ]; then enable wg-quick@wg0.service wg-home-check.timer; fi

if [ -n "$stale" ]; then
    warn "the overlay file system is on, so these would be lost at the next reboot:$stale"
    warn "to try them until the next reboot: sh $0 --try"
    warn "to install them for good: turn the overlay off (sudo raspi-config: Performance options), reboot and sync again"
    exit 1
fi

if [ "$firewall" = new ]; then
    if systemctl reload-or-restart ssh-firewall.service; then
        say "loaded the SSH firewall"
        did=yes
    else
        warn "couldn't load the SSH firewall"
    fi
elif [ "$firewall" = same ]; then
    start ssh-firewall.service || warn "couldn't load the SSH firewall"
fi

if [ "$tracker" = new ]; then
    say "if the tracker runs as a service, restart it to use the new unit: sudo systemctl restart pi-tracker@${SUDO_USER:-<you>}"
fi

if [ -f "$root/etc/wireguard/wg0.conf" ]; then
    if [ "$timer" = new ]; then
        restart wg-home-check.timer || warn "couldn't start wg-home-check.timer"
    else
        start wg-home-check.timer || warn "couldn't start wg-home-check.timer"
    fi
    # Last, since this session may run through the tunnel
    if [ "$tunnel" = new ]; then
        restart wg-quick@wg0.service || warn "the tunnel didn't come up; wg-home-check tries again every minute"
    else
        start wg-quick@wg0.service || warn "the tunnel didn't come up; wg-home-check tries again every minute"
    fi
fi

if [ "$did" = yes ]; then say "done"; else say "up to date"; fi
