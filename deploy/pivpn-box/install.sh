#!/bin/sh
# Installs the bike's limits on the PiVPN box, not on the Pi. From the repo
# on your laptop:
#   rsync -a deploy/pivpn-box/ <box>:pivpn-box/ && ssh -t <box> sudo sh pivpn-box/install.sh
# Run it again after changing bike-firewall.nft. With --try it only loads the
# rules from this folder and installs nothing: they last until the box
# reboots, or until `sudo nft delete table inet bike`.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
root=${DESTDIR:-}       # installs under this folder instead of /; for the tests

say() { echo "install: $*"; }
warn() { echo "install: $*" >&2; }

try=no
case "${1:-}" in
    "") ;;
    --try) try=yes ;;
    *) warn "unknown option: $1"; exit 2 ;;
esac

if [ "$(id -u)" -ne 0 ]; then
    warn "run it as root: sudo sh $0"
    exit 1
fi

# nft checks the whole file first, so a broken one changes nothing
nft -c -f "$here/bike-firewall.nft"
if [ "$try" = yes ]; then
    nft -f "$here/bike-firewall.nft"
    say "trial: rules loaded, nothing installed; they last until the box reboots (sudo nft delete table inet bike drops them)"
else
    install -D -m 0644 "$here/bike-firewall.nft" "$root/etc/bike-firewall.nft"
    nft -f "$root/etc/bike-firewall.nft"
    say "loaded /etc/bike-firewall.nft"

    # From now on wg0 loads the rules whenever it starts, and won't start without them
    install -D -m 0644 "$here/bike-firewall.conf" "$root/etc/systemd/system/wg-quick@wg0.service.d/bike-firewall.conf"
    systemctl daemon-reload
    say "installed the wg-quick@wg0 drop-in"
fi

# The rules can trust the bike's address only if its peer has no other one
bike=$(sed -n 's/^define BIKE = \([0-9.]*\).*/\1/p' "$here/bike-firewall.nft")
n=$(wg show wg0 allowed-ips | awk -v ip="$bike/32" '{ for (i = 2; i <= NF; i++) if ($i == ip) { print NF - 1; exit } }')
case "${n:-0}" in
    1) say "done: the bike ($bike) may reach only what's in allowed_tcp" ;;
    0) warn "no peer on wg0 has $bike/32; is BIKE in bike-firewall.nft right?" ;;
    *) warn "the bike's peer has more addresses than $bike/32 (IPv6?), which these rules don't cover; remove them from its AllowedIPs in /etc/wireguard/wg0.conf" ;;
esac
