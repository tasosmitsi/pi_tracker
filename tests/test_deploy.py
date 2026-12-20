"""The scripts in deploy/, run against stand-ins.

Each script runs with a PATH of real coreutils and stand-ins for the system
tools (systemctl, nft, apt-get, wg, …) that log their calls, and installs
under a temporary folder (DESTDIR), so nothing on this machine changes.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

REAL_TOOLS = ['sh', 'awk', 'basename', 'cat', 'cmp', 'cut', 'date', 'dirname', 'grep', 'install',
              'mkdir', 'mktemp', 'rm', 'sed', 'tr']

STUBS = {
    # Answers is-enabled and is-active from what earlier calls enabled and started
    'systemctl': r'''
echo "systemctl $*" >> "$STUB_LOG"
for last; do :; done
case "$1" in
    is-enabled) grep -qxF "$last" "$STUB_STATE/enabled" 2>/dev/null ;;
    is-active) grep -qxF "$last" "$STUB_STATE/active" 2>/dev/null ;;
    enable) for u; do case "$u" in -*|enable) ;; *) echo "$u" >> "$STUB_STATE/enabled" ;; esac; done ;;
    start|restart|reload-or-restart)
        [ "$last" != "${STUB_FAIL:-}" ] || exit 1
        echo "$last" >> "$STUB_STATE/active" ;;
esac
''',
    'id': 'case "$1" in -u) echo "${STUB_UID:-0}" ;; *) echo tester ;; esac',
    # Passwordless sudo when STUB_SUDO is set; drops SSH_CONNECTION and sets SUDO_USER as sudo does
    'sudo': r'''
echo "sudo $*" >> "$STUB_LOG"
[ -n "${STUB_SUDO:-}" ] || exit 1
shift
[ "$1" = true ] && exit 0
unset SSH_CONNECTION
export STUB_UID=0 SUDO_USER=tester
exec "$@"
''',
    'findmnt': 'echo "${STUB_ROOT_FS:-ext4}"',
    'apt-get': 'echo "apt-get $*" >> "$STUB_LOG"',
    'nft': 'echo "nft $*" >> "$STUB_LOG"; [ "$1 ${STUB_NFT_REJECTS:-}" != "-c yes" ]',
    'wg': r'''
echo "wg $*" >> "$STUB_LOG"
case "$*" in
    "show wg0 allowed-ips") printf '%s\n' "${STUB_WG_PEERS:-}" ;;
    "show wg0 latest-handshakes") printf 'HOMEKEY=\t%s\n' "${STUB_HANDSHAKE:-0}" ;;
esac
''',
    'wg-quick': r'''
case "$*" in
    "strip wg0") printf '%s\n' '[Peer]' 'PublicKey = HOMEKEY=' 'Endpoint = home.example:51820  # your DDNS name' ;;
esac
''',
    'ip': r'''
case "$*" in
    "-o addr show") printf '%s\n' \
        '1: lo    inet 127.0.0.1/8 scope host lo\       valid_lft forever preferred_lft forever' \
        '3: wlan0    inet 192.168.178.55/24 brd 192.168.178.255 scope global wlan0\       valid_lft 86000sec preferred_lft 86000sec' \
        '4: usb0    inet 10.55.0.1/24 scope global usb0\       valid_lft forever preferred_lft forever' \
        '5: wg0    inet 10.6.0.5/24 scope global wg0\       valid_lft forever preferred_lft forever' ;;
    "link show wg0") [ "${STUB_WG0:-up}" = up ] ;;
esac
''',
}

# A wg0.conf with every placeholder filled in
FILLED_CONF = '''\
[Interface]
PrivateKey = cGlrZXk=
Address = 10.6.0.5/24
MTU = 1280

[Peer]
PublicKey = SE9NRUtFWQ==
Endpoint = home.example:51820
AllowedIPs = 10.6.0.0/24, 192.168.178.203/32
PersistentKeepalive = 25
'''

OVER_WIFI = '192.168.178.20 50000 192.168.178.55 22'
OVER_USB = '10.55.0.2 50000 10.55.0.1 22'
OVER_TUNNEL = '10.6.0.3 50000 10.6.0.5 22'


@unittest.skipUnless(all(shutil.which(t) for t in REAL_TOOLS), 'needs a POSIX shell and coreutils')
class ScriptTest(unittest.TestCase):
    """A copy of deploy/, an empty root to install into, and a PATH of stand-ins."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        self.root = tmp / 'root'
        self.deploy = tmp / 'deploy'
        # Your own wg0.conf, if you have one, stays out of the tests
        shutil.copytree(REPO / 'deploy', self.deploy, ignore=shutil.ignore_patterns('wg0.conf'))
        self.log = tmp / 'log'
        state = tmp / 'state'
        state.mkdir()
        self.bin = tmp / 'bin'
        self.bin.mkdir()
        for tool in REAL_TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        for name, body in STUBS.items():
            path = self.bin / name
            path.write_text('#!/bin/sh\n' + body.lstrip('\n'))
            path.chmod(0o755)
        self.env = {'PATH': str(self.bin), 'DESTDIR': str(self.root), 'TMPDIR': str(tmp),
                    'STUB_LOG': str(self.log), 'STUB_STATE': str(state)}

    def run_script(self, script, *args, **env):
        self.log.write_text('')
        return subprocess.run([str(self.bin / 'sh'), str(self.deploy / script), *args],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=30)

    def calls(self):
        return self.log.read_text().splitlines()

    def installed(self, path):
        return self.root / path.lstrip('/')

    def mode(self, path):
        return stat.S_IMODE(os.stat(self.installed(path)).st_mode)


class DeployTest(ScriptTest):
    def deploy_sh(self, *args, **env):
        return self.run_script('deploy.sh', *args, **env)

    def test_first_run_installs_the_units_and_loads_the_ssh_firewall(self):
        result = self.deploy_sh(SSH_CONNECTION=OVER_WIFI)
        self.assertEqual(result.returncode, 0, result.stderr)
        for src, dest, mode in [('pi-tracker/pi-tracker@.service', '/etc/systemd/system/pi-tracker@.service', 0o644),
                                ('ssh-firewall/ssh-firewall.nft', '/etc/ssh-firewall.nft', 0o644),
                                ('ssh-firewall/ssh-firewall.service', '/etc/systemd/system/ssh-firewall.service', 0o644),
                                ('wireguard/wg-home-check', '/usr/local/sbin/wg-home-check', 0o755),
                                ('wireguard/wg-home-check.service', '/etc/systemd/system/wg-home-check.service', 0o644),
                                ('wireguard/wg-home-check.timer', '/etc/systemd/system/wg-home-check.timer', 0o644)]:
            self.assertEqual(self.installed(dest).read_bytes(), (self.deploy / src).read_bytes(), dest)
            self.assertEqual(self.mode(dest), mode, dest)
        calls = self.calls()
        self.assertLess(calls.index('systemctl daemon-reload'),
                        calls.index('systemctl enable --quiet ssh-firewall.service'))
        self.assertIn('systemctl reload-or-restart ssh-firewall.service', calls)
        self.assertNotIn('apt-get', ' '.join(calls))
        self.assertIn('deploy: done', result.stdout)

    def test_without_wg0_conf_the_tunnel_stays_off_and_the_tracker_is_never_enabled(self):
        self.deploy_sh()
        calls = ' '.join(self.calls())
        self.assertNotIn('wg-quick@wg0', calls)
        self.assertNotIn('wg-home-check.timer', calls.replace('/etc/systemd/system/wg-home-check.timer', ''))
        self.assertNotIn('pi-tracker@', calls)

    def test_second_run_is_up_to_date(self):
        self.deploy_sh()
        result = self.deploy_sh()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'deploy: up to date\n')
        self.assertEqual([c for c in self.calls() if c.split()[1] not in ('is-enabled', 'is-active')], [])

    def test_a_changed_file_is_installed_again_and_reloaded(self):
        self.deploy_sh()
        with open(self.deploy / 'ssh-firewall/ssh-firewall.nft', 'a') as f:
            f.write('# changed\n')
        result = self.deploy_sh()
        self.assertIn('deploy: installed /etc/ssh-firewall.nft', result.stdout)
        self.assertIn('systemctl reload-or-restart ssh-firewall.service', self.calls())
        self.assertNotIn('systemctl daemon-reload', self.calls())  # only the rules changed

    def test_the_tunnel_config_is_installed_private_and_the_tunnel_restarted_last(self):
        (self.deploy / 'wireguard/wg0.conf').write_text(FILLED_CONF)
        result = self.deploy_sh()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.mode('/etc/wireguard/wg0.conf'), 0o600)
        calls = self.calls()
        self.assertIn('systemctl enable --quiet wg-quick@wg0.service', calls)
        self.assertIn('systemctl enable --quiet wg-home-check.timer', calls)
        self.assertIn('systemctl restart wg-home-check.timer', calls)
        self.assertEqual(calls[-1], 'systemctl restart wg-quick@wg0.service')

    def test_unchanged_tunnel_config_only_starts_a_stopped_tunnel(self):
        (self.deploy / 'wireguard/wg0.conf').write_text(FILLED_CONF)
        self.deploy_sh(STUB_FAIL='wg-quick@wg0.service')  # no coverage: it didn't come up
        result = self.deploy_sh()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], 'systemctl start wg-quick@wg0.service')
        self.assertNotIn('systemctl restart wg-quick@wg0.service', self.calls())

    def test_a_tunnel_that_does_not_come_up_is_a_warning(self):
        (self.deploy / 'wireguard/wg0.conf').write_text(FILLED_CONF)
        result = self.deploy_sh(STUB_FAIL='wg-quick@wg0.service')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("the tunnel didn't come up", result.stderr)

    def test_a_config_with_placeholders_is_not_installed(self):
        shutil.copy(self.deploy / 'wireguard/wg0.conf.example', self.deploy / 'wireguard/wg0.conf')
        result = self.deploy_sh()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('placeholders', result.stderr)
        self.assertFalse(self.installed('/etc/wireguard/wg0.conf').exists())
        self.assertNotIn('wg-quick@wg0', ' '.join(self.calls()))

    def test_with_the_overlay_on_it_only_reports(self):
        result = self.deploy_sh(STUB_ROOT_FS='overlay')
        self.assertEqual(result.returncode, 1)
        self.assertIn('/etc/ssh-firewall.nft', result.stderr)
        self.assertIn('enable ssh-firewall.service', result.stderr)
        self.assertFalse(self.root.exists())
        self.assertEqual([c for c in self.calls() if c.split()[1] not in ('is-enabled', 'is-active')], [])

    def test_with_the_overlay_on_and_nothing_to_do_it_succeeds(self):
        self.deploy_sh()
        result = self.deploy_sh(STUB_ROOT_FS='overlay')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'deploy: up to date\n')

    def test_with_the_overlay_on_try_installs_into_it_as_a_trial(self):
        result = self.deploy_sh('--try', STUB_ROOT_FS='overlay')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('deploy: trial:', result.stdout)
        self.assertTrue(self.installed('/etc/ssh-firewall.nft').exists())
        self.assertIn('systemctl reload-or-restart ssh-firewall.service', self.calls())

    def test_a_trial_lasts_until_the_reboot(self):
        self.deploy_sh('--try', STUB_ROOT_FS='overlay')
        nft = self.deploy / 'ssh-firewall/ssh-firewall.nft'
        with open(nft, 'a') as f:
            f.write('# changed\n')
        result = self.deploy_sh(STUB_ROOT_FS='overlay')  # autosync's run, without --try
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('deploy: installed /etc/ssh-firewall.nft', result.stdout)
        shutil.rmtree(self.root / 'run')  # the reboot
        with open(nft, 'a') as f:
            f.write('# changed again\n')
        result = self.deploy_sh(STUB_ROOT_FS='overlay')
        self.assertEqual(result.returncode, 1)
        self.assertIn('--try', result.stderr)
        self.assertNotIn('installed', result.stdout)

    def test_try_with_the_overlay_off_installs_nothing(self):
        result = self.deploy_sh('--try')
        self.assertEqual(result.returncode, 1)
        self.assertIn('--try needs the overlay', result.stderr)
        self.assertFalse(self.root.exists())

    def test_the_rerun_with_sudo_keeps_try(self):
        result = self.deploy_sh('--try', STUB_UID='1000', STUB_SUDO='yes', STUB_ROOT_FS='overlay',
                                SSH_CONNECTION=OVER_WIFI)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'sudo -n sh {self.deploy}/deploy.sh --via wlan0 --try', self.calls())
        self.assertIn('deploy: trial:', result.stdout)

    def test_an_unknown_option_stops_it(self):
        result = self.deploy_sh('--force')
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.root.exists())

    def test_the_ssh_firewall_is_left_alone_when_it_would_block_this_session(self):
        result = self.deploy_sh(SSH_CONNECTION=OVER_USB)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usb0', result.stderr)
        self.assertFalse(self.installed('/etc/ssh-firewall.nft').exists())
        self.assertNotIn('ssh-firewall', ' '.join(self.calls()))
        self.assertTrue(self.installed('/etc/systemd/system/pi-tracker@.service').exists())

    def test_through_the_tunnel_the_ssh_firewall_is_loaded(self):
        result = self.deploy_sh(SSH_CONNECTION=OVER_TUNNEL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('systemctl reload-or-restart ssh-firewall.service', self.calls())

    def test_missing_tools_are_installed_without_recommends(self):
        (self.bin / 'wg-quick').unlink()
        (self.bin / 'nft').unlink()
        result = self.deploy_sh()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[0], 'apt-get install -y --no-install-recommends wireguard-tools nftables')

    def test_run_as_you_it_reruns_itself_with_sudo_and_keeps_the_session_interface(self):
        result = self.deploy_sh(STUB_UID='1000', STUB_SUDO='yes', SSH_CONNECTION=OVER_USB)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'sudo -n sh {self.deploy}/deploy.sh --via usb0', self.calls())
        self.assertIn('usb0', result.stderr)  # known to the root run although sudo dropped SSH_CONNECTION

    def test_the_gps_rule_names_the_user_who_runs_it(self):
        result = self.deploy_sh(STUB_UID='1000', STUB_SUDO='yes')
        self.assertEqual(result.returncode, 0, result.stderr)
        rule = self.installed('/etc/polkit-1/rules.d/50-pi-tracker.rules')
        self.assertEqual(rule.read_text(), (self.deploy / 'polkit/pi-tracker.rules').read_text().replace('@USER@', 'tester'))
        self.assertEqual(self.mode('/etc/polkit-1/rules.d/50-pi-tracker.rules'), 0o644)
        self.assertIn('deploy: installed /etc/polkit-1/rules.d/50-pi-tracker.rules', result.stdout)
        self.assertEqual(self.deploy_sh(STUB_UID='1000', STUB_SUDO='yes').stdout, 'deploy: up to date\n')

    def test_run_as_root_without_sudo_the_gps_rule_is_left_out(self):
        result = self.deploy_sh()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.installed('/etc/polkit-1/rules.d/50-pi-tracker.rules').exists())
        self.assertIn('the GPS rule for polkit', result.stderr)

    def test_with_the_overlay_on_the_gps_rule_is_reported(self):
        result = self.deploy_sh(STUB_ROOT_FS='overlay', SUDO_USER='tester')
        self.assertEqual(result.returncode, 1)
        self.assertIn('/etc/polkit-1/rules.d/50-pi-tracker.rules', result.stderr)
        self.assertFalse(self.root.exists())

    def test_without_passwordless_sudo_it_stops(self):
        result = self.deploy_sh(STUB_UID='1000')
        self.assertEqual(result.returncode, 1)
        self.assertIn('sudo', result.stderr)
        self.assertEqual(self.calls(), ['sudo -n true'])
        self.assertFalse(self.root.exists())


class WgHomeCheckTest(ScriptTest):
    def check(self, **env):
        return self.run_script('wireguard/wg-home-check', **env)

    def test_a_missing_tunnel_is_started(self):
        self.check(STUB_WG0='down')
        self.assertEqual(self.calls(), ['systemctl restart wg-quick@wg0'])

    def test_a_fresh_handshake_needs_nothing(self):
        self.check(STUB_HANDSHAKE=str(int(time.time()) - 60))
        self.assertEqual(self.calls(), ['wg show wg0 latest-handshakes'])

    def test_a_stale_handshake_looks_the_endpoint_up_again(self):
        self.check(STUB_HANDSHAKE=str(int(time.time()) - 600))
        self.assertEqual(self.calls()[-1], 'wg set wg0 peer HOMEKEY= endpoint home.example:51820')


class PivpnBoxInstallTest(ScriptTest):
    def install(self, *args, **env):
        return self.run_script('pivpn-box/install.sh', *args, **env)

    def test_try_only_loads_the_rules_from_its_folder(self):
        result = self.install('--try', STUB_WG_PEERS='BIKEKEY=\t10.6.0.5/32')
        self.assertEqual(result.returncode, 0, result.stderr)
        rules = f'{self.deploy}/pivpn-box/bike-firewall.nft'
        self.assertEqual(self.calls()[:2], [f'nft -c -f {rules}', f'nft -f {rules}'])
        self.assertNotIn('systemctl daemon-reload', self.calls())
        self.assertFalse(self.root.exists())
        self.assertIn('trial', result.stdout)

    def test_it_checks_the_rules_before_installing_and_loading_them(self):
        result = self.install(STUB_WG_PEERS='BIKEKEY=\t10.6.0.5/32\nLAPTOPKEY=\t10.6.0.3/32 fd11::3/128')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        calls = self.calls()
        self.assertEqual(calls[0], f'nft -c -f {self.deploy}/pivpn-box/bike-firewall.nft')
        self.assertEqual(calls[1], f'nft -f {self.root}/etc/bike-firewall.nft')
        self.assertIn('systemctl daemon-reload', calls)
        self.assertEqual(self.installed('/etc/bike-firewall.nft').read_bytes(),
                         (self.deploy / 'pivpn-box/bike-firewall.nft').read_bytes())
        drop_in = self.installed('/etc/systemd/system/wg-quick@wg0.service.d/bike-firewall.conf')
        self.assertIn('ExecStartPre=/usr/sbin/nft -f /etc/bike-firewall.nft', drop_in.read_text())

    def test_rules_nft_rejects_change_nothing(self):
        result = self.install(STUB_NFT_REJECTS='yes')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.root.exists())

    def test_it_warns_when_the_bike_peer_has_another_address(self):
        result = self.install(STUB_WG_PEERS='BIKEKEY=\t10.6.0.5/32 fd11:5ee:bad:c0de::5/128')
        self.assertIn('IPv6', result.stderr)

    def test_it_warns_when_no_peer_has_the_bike_address(self):
        result = self.install(STUB_WG_PEERS='LAPTOPKEY=\t10.6.0.3/32')
        self.assertIn('BIKE', result.stderr)

    def test_it_needs_root(self):
        result = self.install(STUB_UID='1000')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls(), [])
