"""Behavioral tests for the real Docker injection entrypoint."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DockerBootGuardTests(unittest.TestCase):
    def run_entrypoint(self, dhcp_ha='true', guard_fails=False, stop=False, vip_enabled='false'):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / 'nodes.conf'
            conf.write_text(f'HA_ENABLED=true\nDHCP_HA={dhcp_ha}\n'
                            f'VIP_ENABLED="{vip_enabled}" # managed VIP\n'
                            'VIP=10.0.0.9\nGATEWAY=10.0.0.1\n')
            events = root / 'events'
            vip = root / 'vip'
            vip.touch()
            ip = root / 'ip'
            ip.write_text('''#!/bin/sh
case "$*" in
    '-o route get 10.0.0.1') echo '10.0.0.1 dev eth7' ;;
    '-4 addr show dev eth7') [ ! -f "$VIP_STATE" ] || echo 'inet 10.0.0.9/32 scope global eth7' ;;
    'addr del 10.0.0.9/32 dev eth7') rm "$VIP_STATE" && echo 'vip-deleted' >> "$EVENTS" ;;
esac
''')
            ip.chmod(0o755)
            binary = root / 'pihole-FTL'
            binary.write_text('#!/bin/sh\nprintf "guard:%s\\n" "$*" >> "$EVENTS"\n' + ('exit 1\n' if guard_fails else 'exit 0\n'))
            binary.chmod(0o755)
            entry = root / 'start'
            entry.write_text('#!/bin/sh\n' + (
                'trap \'echo ftl-stop >> "$EVENTS"; exit 23\' TERM\n' if stop else '')
                + 'printf "ftl-start\\n" >> "$EVENTS"\n'
                + ('while :; do sleep .02; done\n' if stop else ''))
            entry.chmod(0o755)
            # Keep the actual guard/handoff paths; prevent unrelated background UI work.
            source = (ROOT / 'docker/pihole-ha-inject-docker.sh').read_text().replace('inject_ha &', ': # UI injection omitted in isolated entrypoint test')
            script = root / 'entrypoint.sh'
            script.write_text(source)
            env = dict(os.environ, PATH=f'{root}:{os.environ["PATH"]}',
                       PIHOLE_HA_NODES_CONF=str(conf), PIHOLE_HA_ENTRYPOINT=str(entry),
                       EVENTS=str(events), VIP_STATE=str(vip))
            with subprocess.Popen(['bash', str(script)], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
                try:
                    if stop:
                        deadline = time.monotonic() + 5
                        while not events.exists() or 'ftl-start' not in events.read_text():
                            self.assertLess(time.monotonic(), deadline, 'child did not start')
                            time.sleep(.02)
                        proc.terminate()
                    out, err = proc.communicate(timeout=5)
                except BaseException:
                    os.killpg(proc.pid, signal.SIGKILL)
                    raise
            return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), (
                events.read_text().splitlines() if events.exists() else [])

    def test_ha_dhcp_is_disabled_before_docker_entrypoint(self):
        result, events = self.run_entrypoint()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(events, ['guard:--config dhcp.active false', 'ftl-start'])

    def test_dns_only_does_not_change_dhcp(self):
        result, events = self.run_entrypoint(dhcp_ha='false')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(events, ['ftl-start'])

    def test_failed_guard_does_not_start_ftl(self):
        result, events = self.run_entrypoint(guard_fails=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('ftl-start', events)

    def test_docker_stop_releases_vip_before_ftl_stops(self):
        result, events = self.run_entrypoint(stop=True, vip_enabled='true')
        self.assertEqual(events, ['guard:--config dhcp.active false', 'ftl-start',
                                  'vip-deleted', 'ftl-stop'], result.stderr)
        self.assertEqual(result.returncode, 23, result.stderr)

    def test_ftl_exit_also_releases_vip(self):
        result, events = self.run_entrypoint(dhcp_ha='false', vip_enabled='true')
        self.assertEqual(events, ['ftl-start', 'vip-deleted'], result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
