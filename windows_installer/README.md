# KA Lite Windows installer

This directory builds `KALiteSetup-0.17.5-working.1.exe` (37 MB), a
self-contained 32-bit Windows installer for the maintenance fork. It bundles:

- Windows Python 2.7.18 (`python\`)
- KA Lite 0.17.5 with its dependencies (`python\Lib\site-packages\kalite`)
- the compiled frontend bundles from `ka-lite-static` 0.17.5
- Inno Setup launchers and Start Menu shortcuts

No Python installation, Internet connection, or pip run is needed on the
target machine.

## Build on Linux with Wine

The build was validated with Wine 9 on Ubuntu. A 32-bit-capable Wine prefix
is required.

1. Create a Wine prefix and install Python 2.7.18 into `C:\Python27`:

   ```bash
   export WINEPREFIX=$PWD/winepy WINEARCH=win32 WINEDEBUG=-all
   wineboot -i
   wine msiexec /i python-2.7.18.msi /qn TARGETDIR=C:\\Python27 ALLUSERS=1
   ```

2. Install KA Lite and its dependencies into that Python:

   ```bash
   wine "C:\\Python27\\python.exe" -m pip install --upgrade "pip==20.3.4"
   wine "C:\\Python27\\python.exe" -m pip install "Z:\\path\\to\\ka-lite"
   ```

3. Overlay the compiled static bundles from the official wheel, because the
   GitHub source tree does not contain them:

   ```bash
   curl -LO https://files.pythonhosted.org/packages/.../ka_lite_static-0.17.5-py2-none-any.whl
   unzip -q ka_lite_static-0.17.5-py2-none-any.whl -d wheelstage
   SP="$WINEPREFIX/drive_c/Python27/Lib/site-packages"
   rsync -a --include='*/' --include='static/***' --exclude='*' \
       wheelstage/kalite/ "$SP/kalite/"
   ```

4. Build the installer from this directory:

   ```bash
   WINEPREFIX=/path/to/winepy ./build-windows-installer.sh
   ```

   The output is written to `../dist/`.

## Validation performed

Validated on 2026-11-30 with Wine 9.0 on Linux, using a fresh 64-bit
(Windows 10) Wine prefix:

- Silent install:
  `KALiteSetup-*.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=...`
  exited 0; Inno's log reported "Installation process succeeded".
- The bundled interpreter ran from the installed directory and reported
  `Python 2.7.18` and `KA Lite 0.17.5`.
- The installed `Start KA Lite.bat` was launched with `KA_LITE_PORT=8028`
  (the host already uses 8008). First-run initialization completed, then:
  - `GET /` returned HTTP 200 (`<title>Welcome | KA Lite</title>`)
  - `GET /static/js/distributed/bundles/bundle_common.js` returned HTTP 200
    (870,573 bytes)
- Uninstall (`unins000.exe /VERYSILENT`) exited 0, removed the application
  directory, and preserved `%USERPROFILE%\.kalite`.

### Real Windows 11 validation

The final artifact was also installed on a physical Windows 11 machine
(`10.0.26300`, AMD64, elevated SSH session) on 2026-12-01:

- Smart App Control initially blocked the unsigned installer. After disabling
  SAC on the test machine (with the owner's approval), the silent install
  completed and Inno's log reported "Installation process succeeded".
- The installed interpreter reported `Python 2.7.18` and `KA Lite 0.17.5`.
- The installed `Start KA Lite.bat` was launched via a scheduled task with
  `KA_LITE_PORT=8018`. It initialized `%USERPROFILE%\.kalite`, opened
  Microsoft Edge automatically, and served:
  - `GET /` → HTTP 200, `<title>Welcome | KA Lite</title>`
  - `GET /static/js/distributed/bundles/bundle_common.js` → HTTP 200
  - all other page assets (bundle_base, images, fonts, i18n) → HTTP 200

## Artifact

```
dist/KALiteSetup-0.17.5-working.1.exe
SHA-256: dad7fcaf3b4d60525bffed54c4d8e33c9e68f00da1312bfb0044009767d68329
```

## Notes

- The installer is unsigned. Windows SmartScreen may warn about an unknown
  publisher; choose "More info" → "Run anyway" when testing. Machines with
  Smart App Control enabled will block it entirely; sign the installer with a
  trusted code-signing certificate before distributing it to such machines.
- User data lives in `%USERPROFILE%\.kalite` and is kept on uninstall.
- Content packs and videos are not bundled.
- Inno Setup 5.5.3 is vendored in `inno-compiler/`; it runs under Wine.
