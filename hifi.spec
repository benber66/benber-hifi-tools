# Reproducible Windows onedir build from this source directory.
from pathlib import Path
import os
import subprocess
from PyInstaller.utils.hooks import collect_all
root = Path(SPECPATH)
datas, binaries, hiddenimports = [], [], ['test_optimizer', 'optimizer_validation']
version = (root / 'VERSION').read_text(encoding='utf8').strip()
if '4' in version:
    raise ValueError('Choose a release version without digit 4.')
compiler = Path(os.environ['WINDIR']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
encoder = root / 'dsd_encoder.exe'
subprocess.run([str(compiler), '/nologo', '/optimize+', '/platform:x64', '/out:' + str(encoder),
                str(root / 'dsd_encoder.cs')], check=True)
datas.extend([(str(encoder), '.'), (str(root / 'VERSION'), '.')])
for module in ('soundfile', '_soundfile_data'):
    collected = collect_all(module)
    datas += collected[0]
    binaries += collected[1]
    hiddenimports += collected[2]
a = Analysis([str(root / 'hifi_app.py')], pathex=[str(root)],
             binaries=binaries, datas=datas, hiddenimports=hiddenimports,
             hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=[],
             noarchive=False, optimize=0)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], name='Benber HiFi Tools', exclude_binaries=True,
          debug=False, bootloader_ignore_signals=False, strip=False,
          upx=False, console=False, disable_windowed_traceback=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='Benber HiFi Tools')
