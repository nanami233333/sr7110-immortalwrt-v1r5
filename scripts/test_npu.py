import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'files'
RPC = (ROOT / 'usr/share/rpcd/ucode/sr7110_hw').read_text()
SAMPLE = RPC[RPC.index('function npu_sample'):RPC.index('function get_offload_info')]
PORTS = 'R2257 native 1 probe 1 fault 0 prepared 1 required 0xf wan_ppus 0x2 primary_wan 1 wan_pc 2\ndev lan1 engine WAN ppu 1 running 1 rx_wanq 0 rx_lanq 0'
HDR = 'R2079 tc replace 2 ok 1 reject 1 last_errno -1 destroy 0 stats 0\n'
FT = 'flowtable ft { flags offload; }'
KEY = 'ab' * 16
ROW = KEY + ' up full wanid 0 pppoe 1 snat 1 age 5 ddr 4%s engines 1/2 egress_ppu 2 response ' + 'ff' * 32


def sample(rows='', ports=PORTS, ft=FT, nikki=False, hdr=HDR):
    args = json.dumps([ports, hdr + rows, ft, nikki])
    return json.loads(subprocess.check_output(['ucode', '-e', SAMPLE + 'print(npu_sample(...' + args + '));']))


class NPU(unittest.TestCase):
    def test_refused(self):
        n = sample(KEY + ' lan refused pppoe\nhost mac port 1\ngarbage')
        self.assertEqual((n['state'], n['refused'], n['active_flows']), ('standby', 1, 0))

    def test_counters(self):
        self.assertEqual(sample(ROW % '')['state'], 'installed')
        self.assertEqual(sample(ROW % ' stat 2 packets 0 bytes 0')['state'], 'installed')
        n = sample((ROW % ' stat 3 packets 4 bytes 567').replace('ddr 4', 'zcam 0/1/2') + '\n' + ROW % '')
        self.assertEqual([n[k] for k in ('state', 'sampled', 'hits', 'pppoe_flows', 'hw_packets', 'hw_bytes')], ['active', 1, 1, 2, 4, 567])

    def test_state(self):
        self.assertEqual(sample(ports='')['state'], 'unknown')
        self.assertEqual(sample(hdr='')['state'], 'unknown')
        self.assertEqual(sample(ports=PORTS.replace('fault 0', 'fault 1'))['state'], 'error')
        self.assertEqual(sample(ft='flowtable ft2 { flags offload; }')['state'], 'disabled')
        self.assertEqual(sample(ft='flowtable ft { }')['state'], 'bypassed')
        self.assertEqual(sample(nikki=True)['state'], 'conflict')
        self.assertEqual(sample(nikki=True, ft='')['state'], 'proxy')

    def test_rpc(self):
        code = RPC[RPC.index('function npu_sample'):RPC.index('const methods')]
        data = json.dumps([PORTS, HDR + ROW % ' stat 1 packets 2 bytes 333'])
        fixture = """
let rtxt = (path) => index(path, 'flow-ports') >= 0 ? data[0] : '';
let readfile = (path) => data[1];
let open = (path, mode) => null;
let rcmd = (cmd) => cmd == 'nft list flowtable inet fw4 ft 2>/dev/null' ?
    'flowtable ft { devices = { br-lan, lan1 }; flags offload; }' : '';
let u = { get: () => null, foreach: (c,t,cb) => cb({flow_offloading: '1', flow_offloading_hw: '1'}) };
"""
        script = 'let data = ' + data + ';' + fixture + code + 'print(get_offload_info(u, null));'
        result = json.loads(subprocess.check_output(['ucode', '-e', script]))
        n = result['npu']
        self.assertEqual((n['state'], n['tc_ok'], n['hw_bytes'], n['wan_engines']), ('active', 1, 333, ['lan1(PPU1)']))
        self.assertFalse(result['sw']['wifi_covered'])
        self.assertNotIn(KEY, json.dumps(result))

    def test_guard(self):
        guard = (ROOT / 'etc/init.d/sr7110-feature-guard').read_text()
        guard = guard.replace('/sys/kernel/debug/zx279133-flow-ports', 'ports')
        guard = guard.replace('/sys/class/net/$dev/carrier', 'carrier')
        guard = guard.replace('/usr/libexec/zx279133-wan-ports', './absent')
        mock = '''
uci() {
  case "$*" in
    *nikki.config.enabled) echo "$nikki" ;;
    *turboacc.config.*) echo 1 ;;
    *'show sqm') [ "$sqm" = 1 ] && echo "sqm.test.enabled='1'" ;;
    *'get firewall.'*) echo 0 ;;
    set*) echo "${2##*=}" ;;
  esac
}
fw4() { :; }
logger() { :; }
apply_guard
'''
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            native = PORTS.replace('running 1', 'spa 1 slot 1 kind 1 admitted 1 active 1 ready 1')
            for data, carrier, nikki, sqm, expected in [
                (PORTS, 1, 0, 0, '11'), (native, 1, 0, 0, '11'), (native, 0, 0, 0, '10'),
                (native.replace('ready 1', 'ready 0'), 1, 0, 0, '10'), ('', 1, 0, 0, '10'),
                (PORTS, 1, 1, 0, ''), (PORTS, 1, 0, 1, '')]:
                Path(d, 'ports').write_text(data)
                Path(d, 'carrier').write_text(str(carrier))
                result = subprocess.check_output(['sh', '-c', guard + f'\nnikki={nikki}; sqm={sqm}\n' + mock], cwd=d, text=True)
                self.assertEqual(''.join(result.split()), expected)

    def test_full_status_call(self):
        script = RPC.replace(
            "import { connect } from 'ubus';",
            "function connect() { return { call: () => ({ up: false }), disconnect: () => true }; }",
        ).replace(
            "return { 'luci.sr7110-hw': methods };",
            "print(methods.status.call());",
        )
        result = json.loads(subprocess.check_output(['ucode', '-e', script]))
        self.assertIn('cpu', result)
        self.assertIn('wifi', result)
        self.assertIn('ethernet', result)
        self.assertIn('npu', result)
        self.assertIn('sw_offload', result)
