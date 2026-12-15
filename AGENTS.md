# Maintenance

This repository builds Benber HiFi Tools independently. Keep the Windows GUI, conversion engine, tests and build scripts self-contained. Read COPYRIGHT.md and CONTRIBUTING.md before preparing external contributions.

- hifi_app.py starts Tk. optimizer_gui.py manages UI events. Keep filesystem and conversion work off the Tk thread.
- flac_optimizer.py plans and verifies jobs. dsd_audio.py and dsd_encoder.cs handle DSF output. Preserve originals and prevent silent overwrites.
- Use synthetic fixtures. Never commit media, user paths, logs, settings, dependencies or executables.
- From the repo root run .\build.ps1 -Test with local FFmpeg prepared. For source tests run .\.venv\Scripts\python.exe hifi_app.py --optimizer-tests build\source-tests.json after building.
- Review staged files and git diff --cached --check. Update VERSION and CHANGELOG.md before tagging. Release source only. Keep installed copies outside dist.
