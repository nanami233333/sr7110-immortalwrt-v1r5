# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import struct
from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH)
helper = root / 'assets' / 'sr7110_flash_b'
elf = helper.read_bytes()
if len(elf) < 64 or elf[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', elf, 18)[0] != 183:
    raise ValueError('Target helper must be ELF64 AArch64')

datas = [(str(root / 'assets' / name), 'assets') for name in ('app.ico', 'app.png', 'profiles.json', 'entware.lock.json')]
for ub in sorted((root / 'assets').glob('UBOOT-B-PREFIX-WEB-*.bin')):
    datas.append((str(ub), 'assets'))
datas += collect_data_files('customtkinter')

a = Analysis(
    [str(root / 'main.py')],
    pathex=[str(root)],
    binaries=[(str(helper), 'assets')],
    datas=datas,
    hiddenimports=['paramiko', 'cryptography', 'nacl', 'bcrypt', 'cli', 'fit_packager', 'zte_config_unlock', 'telnet_unlock'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['matplotlib', 'numpy', 'scipy', 'cv2', 'playwright', 'IPython', 'ziglang'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='SR7110-SSH-Flasher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(root / 'assets' / 'app.ico')],
)
