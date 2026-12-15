#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read-only source checks. Run under Linux/WSL with Python 3.10+, sh and gcc.

Optional node and dtc add syntax checks; missing tools are reported as skipped.
No target connection, NAND operations, downloads or firmware packaging.
"""
import argparse
import ast
from collections import Counter
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dtc', help='Optional isolated dtc executable')
    parser.add_argument('--ucode', help='Optional OpenWrt ucode executable with fs, uci and ubus modules')
    parser.add_argument('--node', help='Optional node executable (including WSL interop)')
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    counts = Counter()
    failures = []
    skipped = []
    warnings = Counter()

    def run(argv, name, **kwargs):
        result = subprocess.run(argv, capture_output=True, text=True, **kwargs)
        if result.returncode:
            failures.append(name + ': ' + result.stderr.strip() + result.stdout.strip())
        return result

    for path in repo.rglob('*'):
        rel = path.relative_to(repo)
        if any(part in ('.git', '__pycache__', 'build', 'dist') for part in rel.parts) or not path.is_file():
            continue
        if path.suffix == '.json':
            try:
                json.loads(path.read_text(encoding='utf-8'))
                counts['json'] += 1
            except (ValueError, UnicodeError) as exc:
                failures.append(f'{rel}: {exc}')
        if path.suffix == '.patch':
            if shutil.which('git'):
                run(['git', 'apply', '--numstat', str(path)], str(rel), cwd=str(repo))
                counts['patch_syntax'] += 1
            else:
                skipped.append('Patch syntax: git unavailable')
        if path.suffix == '.py':
            try:
                ast.parse(path.read_text(encoding='utf-8-sig'), filename=str(rel))
                counts['python_syntax'] += 1
            except (SyntaxError, UnicodeError) as exc:
                failures.append(f'{rel}: {exc}')
        if path.suffix == '.js':
            node = args.node or shutil.which('node')
            if node:
                run([node, '--check'], str(rel), input=path.read_text(encoding='utf-8'))
                counts['javascript'] += 1
            else:
                skipped.append('JavaScript syntax: node unavailable')
        if rel.parts[0] in ('files', 'scripts'):
            start = path.read_bytes()[:128]
            if (path.suffix == '.sh' or rel.parts[:3] == ('files', 'lib', 'preinit')
                    or start.startswith((b'#!/bin/sh', b'#!/bin/ash'))):
                run(['sh', '-n', str(path)], str(rel))
                counts['shell'] += 1

    native = [
        'src/ledgpio/ledgpio.c',
        'tools/sr7110-ssh-flasher/native/sr7110_flash_b.c',
        'tools/sr7110-ssh-flasher/tests/test_native.c',
    ]
    if shutil.which('gcc'):
        for rel in native:
            run(['gcc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsyntax-only', str(repo / rel)], rel)
            counts['c_syntax'] += 1
    else:
        skipped.append('Native C syntax: gcc unavailable')

    dtc = args.dtc or shutil.which('dtc')
    if dtc:
        for path in sorted((repo / 'dts').glob('*.dts')):
            result = run([dtc, '-I', 'dts', '-O', 'dtb', '-i', str(repo / 'dts'),
                          '-o', '/dev/null', str(path)], path.name)
            for kind in re.findall(r'Warning \(([^)]+)\)', result.stderr):
                warnings[kind] += 1
            if result.stderr.strip():
                failures.append(f'{path.name}: {result.stderr.strip()}')
            counts['device_tree'] += 1
    else:
        skipped.append('DTS compilation: dtc unavailable')
    ucode = args.ucode or shutil.which('ucode')
    if ucode:
        for path in sorted((repo / 'files/usr/share/rpcd/ucode').iterdir()):
            mode = '-cdynlink=fs,dynlink=uci,dynlink=ubus,dynlink=luci.sys,dynlink=luci.version,dynlink=luci.core,dynlink=luci.zoneinfo'
            run([ucode, mode, '-o', '/dev/null', str(path)], path.name)
            counts['rpc_ucode'] += 1
    else:
        skipped.append('RPC syntax: ucode unavailable')
    skipped.append('Live rpcd/ubus services and LuCI runtime: not run')
    skipped.append('Full platform kernel/OpenWrt/ARM64 build and physical router acceptance: not run')
    print(json.dumps({'ok': not failures, 'checked': dict(counts), 'dtc_warnings': dict(warnings),
                      'skipped': sorted(set(skipped)), 'failures': failures}, indent=2))
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
