# SPDX-License-Identifier: GPL-2.0-only
"""Isolated board tests. Never operate on live MTD, networking or UCI files."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from validate_fit import parse_fdt

REPO = Path(__file__).resolve().parents[1]
FILES = REPO / 'files'
DTC = os.getenv('DTC') or shutil.which('dtc')
UCODE = os.getenv('UCODE') or shutil.which('ucode')


class PortTests(unittest.TestCase):
    def test_sr7110_physical_ports(self):
        board = json.loads((FILES / 'etc/board.json').read_text())
        ports = ['eth0', 'lan-cpu2', 'lan-cpu0']
        self.assertEqual(board['network']['lan']['ports'], ports)
        self.assertEqual(board['network']['wan']['device'], 'lan1')
        self.assertEqual([p['device'] for p in board['sr7110']['physical_ports']],
                         ['lan1', *ports])
        network = (FILES / 'etc/config/network').read_text()
        self.assertIn("option device 'lan1'", network)
        self.assertNotIn("list ports 'lan1'", network)
        for port in ports:
            self.assertIn(f"list ports '{port}'", network)
        self.assertNotIn('sr7110:wan', (FILES / 'etc/config/system').read_text())

    def test_cn_5g_ap_defaults(self):
        text = (FILES / 'etc/config/wireless').read_text()
        radio, ap = text.split("config wifi-device 'radio1'", 1)[1].split(
            "config wifi-iface 'default_radio1'", 1)
        for key, value in [('country', 'CN'), ('band', '5g'), ('radio', '1'),
                           ('channel', '149'), ('htmode', 'EHT80')]:
            self.assertIn(f"option {key} '{value}'", radio)
        self.assertIn("option network 'lan'", ap)
        self.assertIn("option mode 'ap'", ap)
        self.assertIn("option disabled '0'", ap)
        self.assertNotIn("option disabled '1'", radio + ap)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    @unittest.skipUnless(DTC, 'dtc unavailable')
    def test_compiled_partitions_and_preinit(self):
        for variant in ('qualified-ram', 'persistent-bdata'):
            src = REPO / 'dts' / f'sr7110-{variant}.dts'
            proc = subprocess.run([DTC, '-I', 'dts', '-O', 'dtb', '-i', str(REPO / 'dts'), str(src)],
                                  capture_output=True, check=True)
            self.assertEqual(proc.stderr, b'')
            dtb = proc.stdout
            props, _ = parse_fdt(dtb)
            hog = '/soc/gpio@10d10040/external-phy-enable:'
            self.assertIn(hog + 'output-high', props)
            self.assertEqual(props[hog + 'gpios'], struct.pack('>4I', 10, 0, 11, 0))
            for key, value in props.items():
                if key.startswith('/leds/') and key.endswith(':gpios'):
                    controller, line, _ = struct.unpack('>3I', value)
                    self.assertNotIn((controller, line), [(0x20, 10), (0x20, 11)])
            parts = {}
            for key, label in props.items():
                if '/partitions/partition@' in key and key.endswith(':label'):
                    node = key[:-6]
                    name = label[:-1].decode()
                    self.assertNotIn(name, parts)
                    parts[name] = (*struct.unpack('>II', props[node + ':reg']), node + ':read-only' in props)
            self.assertEqual(len(parts), 8 if variant == 'qualified-ram' else 9)
            if variant == 'qualified-ram':
                self.assertIn('/chosen:zte,sr7110-ram-test', props)
                self.assertTrue(all(p[2] for p in parts.values()))
                continue
            self.assertNotIn('/chosen:zte,sr7110-ram-test', props)
            self.assertEqual(parts['rootfs'], (0x3c80000, 0x2440000, True))
            self.assertEqual([name for name, p in parts.items() if not p[2]], ['b_header', 'rootfs_data'])
            end = 0
            for offset, size, _ in sorted(parts.values()):
                self.assertGreaterEqual(offset, end)
                end = offset + size
            self.assertEqual(end, 0x8000000)
        # Populate simulated sysfs from the actual DTB, deliberately renumbered.
        for i, (name, (offset, size, ro)) in enumerate(parts.items(), 13):
            mtd = self.tmp / 'mtd' / f'mtd{i}'
            mtd.mkdir(parents=True)
            for field, value in dict(offset=offset, size=size, erasesize=131072,
                                     name=name, flags='0x800' if ro else '0xc00').items():
                (mtd / field).write_text(f'{value}\n')
            if name == 'rootfs':
                root = mtd
                block = self.tmp / 'block' / f'mtdblock{i}'
                block.mkdir(parents=True)
                (block / 'dev').write_text(f'31:{i}\n')
                mount = f'1 0 31:{i} / / ro,relatime - squashfs /dev/root ro\n'
            if name == 'b_header':
                header = mtd
        script = (FILES / 'lib/preinit/80_mount_root').read_text()
        script = script.replace('/sys/class/', str(self.tmp) + '/').replace('/proc/self/mountinfo', str(self.tmp / 'mountinfo'))
        def admitted():
            return subprocess.run(['sh', '-c', 'INITRAMFS=1\n' + script + '\nsr7110_bdata_admit']).returncode == 0
        (self.tmp / 'mountinfo').write_text(mount)
        self.assertTrue(admitted())
        (self.tmp / 'mountinfo').write_text(mount.replace('squashfs', 'tmpfs'))
        self.assertFalse(admitted())
        (self.tmp / 'mountinfo').write_text(mount)
        (header / 'flags').write_text('0x800\n')
        self.assertFalse(admitted())
        (header / 'flags').write_text('0xc00\n')
        (root / 'offset').write_text(f'{0x3c80314}\n')
        self.assertFalse(admitted())

    def test_overlay_sandbox(self):
        stage = self.tmp / 'stage'
        stage.mkdir()
        outside = self.tmp / 'outside'
        outside.mkdir()
        (stage / 'etc').symlink_to(outside, target_is_directory=True)
        cmd = ['sh', str(REPO / 'scripts/apply_overlay.sh'), str(stage)]
        denied = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn('Symlink', denied.stderr)
        self.assertFalse(list(outside.iterdir()))
        (stage / 'etc').unlink()
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((stage / 'etc/config/zte_mesh').stat().st_mode & 0o777, 0o600)
        self.assertTrue(os.access(stage / 'etc/init.d/sr7110-feature-guard', os.X_OK))

    def test_offload_policy(self):
        script = (FILES / 'etc/init.d/sr7110-feature-guard').read_text()
        script = script.replace('/usr/libexec/zx279133-wan-ports', str(self.tmp / 'absent'))
        stub = '''
uci() {
    [ "$1" != -q ] || shift
    case "$1:$2" in
        get:turboacc.*) echo 1 ;;
        get:openclash.config.enable) echo "$OC" ;;
        get:openclash.config.en_mode) echo "$MODE" ;;
        get:nikki.config.enabled) echo "${NIKKI:-0}" ;;
        show:mwan3) [ "$MWAN" != 1 ] || echo "mwan3.wan.enabled='1'" ;;
        get:firewall.*) echo 1 ;;
        set:*) echo "$2" ;;
    esac
    return 0
}
fw4() { return 0; }
logger() { return 0; }
apply_guard
'''
        for oc, mode, nikki, mwan, sw in [
            ('1', 'redir', '0', '0', '1'),
            ('1', 'tun', '0', '0', '0'),
            ('0', '', '1', '0', '0'),
            ('0', '', '0', '1', '0'),
        ]:
            result = subprocess.run(['sh', '-c', script + stub], capture_output=True, text=True,
                                    env=dict(os.environ, OC=oc, MODE=mode, NIKKI=nikki, MWAN=mwan))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('flow_offloading_hw=0', result.stdout)
            self.assertIn('flow_offloading=' + sw, result.stdout)

    @unittest.skipUnless(UCODE, 'ucode unavailable')
    def test_iptv_with_isolated_uci(self):
        network = self.tmp / 'network'
        saved = self.tmp / 'changes'
        saved.mkdir()
        network.write_text("config device 'other'\n option name 'br-other'\n list ports 'spare'\n" +
                           (FILES / 'etc/config/network').read_text().replace("\tlist ports 'eth0'\n", ''))
        source = (FILES / 'usr/share/rpcd/ucode/sr7110_extra').read_text()
        source = source.replace('cursor()', f'cursor({json.dumps(str(self.tmp))}, {json.dumps(str(saved))})')
        source = source.replace("system('/etc/init.d/network reload')", '0')
        self.assertNotIn('cursor()', source)
        self.assertNotIn('/etc/init.d/network reload', source)
        source = source.split("return { 'luci.sr7110-extra': methods };")[0]
        path = self.tmp / 'test.uc'
        path.write_text(source + '\nprint(sprintf("%J", methods.set_iptv.call({ args: request })));\n')
        def apply(enabled, port, vlan):
            request = dict(enabled=enabled, port=port, vlan=vlan)
            result = subprocess.run([UCODE, '-D', 'request=' + json.dumps(request), str(path)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)['ok']
        original = network.read_bytes()
        self.assertFalse(apply(True, 'eth0', '43'))
        self.assertFalse(apply(True, 'lan-cpu2', ''))
        self.assertEqual(network.read_bytes(), original)
        self.assertTrue(apply(True, 'lan-cpu2', '43'))
        self.assertIn('lan1.43', network.read_text())
        self.assertTrue(apply(True, 'lan-cpu0', '44'))
        self.assertTrue(apply(False, 'lan-cpu0', ''))
        final = network.read_text()
        self.assertNotIn('br-iptv', final)
        self.assertNotIn("'eth0'", final)
        for port in ['lan-cpu0', 'lan-cpu2', 'spare']:
            self.assertEqual(final.count("'" + port + "'"), 1)

    @unittest.skipUnless(shutil.which('bash'), 'bash unavailable')
    def test_istoreos_staged_luci_menus(self):
        tree = self.tmp / 'istoreos-mock'
        (tree / 'package/base-files/files/etc/init.d').mkdir(parents=True)
        (tree / '.config').write_text('CONFIG_TARGET_zte_zx279133_DEVICE_zte_zxslc-sr7110=y\n')
        (tree / 'package/base-files/files/etc/init.d/done').write_text('\tmount_root done\n')
        proc = subprocess.run(['bash', str(REPO / 'istoreos/stage.sh')],
                              cwd=tree, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = tree / 'files'
        acl_names = set()
        for acl_file in (out / 'usr/share/rpcd/acl.d').glob('*.json'):
            acl_names.update(json.loads(acl_file.read_text()).keys())
        menu_files = list((out / 'usr/share/luci/menu.d').glob('*.json'))
        self.assertTrue(menu_files)
        for menu_file in menu_files:
            menu = json.loads(menu_file.read_text())
            for key, item in menu.items():
                action = item.get('action', {})
                atype = action.get('type')
                apath = action.get('path')
                if atype == 'view':
                    self.assertTrue(
                        (out / 'www/luci-static/resources/view' / f'{apath}.js').is_file(),
                        f'{menu_file.name} ({key}) missing view {apath}.js')
                elif atype == 'cbi':
                    self.assertTrue(
                        (out / 'usr/lib/lua/luci/model/cbi' / f'{apath}.lua').is_file(),
                        f'{menu_file.name} ({key}) missing cbi {apath}.lua')
                for acl in item.get('depends', {}).get('acl', []):
                    self.assertIn(acl, acl_names, f'{menu_file.name} ({key}) missing ACL {acl}')
        self.assertTrue((out / 'etc/config/sr7110_speedtest').is_file())
        self.assertTrue((out / 'etc/init.d/homebox').is_file())


if __name__ == '__main__':
    unittest.main()
