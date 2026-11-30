# KA Lite Windows installer

This directory builds `KALiteSetup-0.17.5-working.3.exe` (48 MB), a
self-contained 32-bit Windows installer for the maintenance fork. It bundles:

- Windows Python 2.7.18 (`python\`)
- KA Lite 0.17.5 with its dependencies (`python\Lib\site-packages\kalite`)
- the compiled frontend bundles from `ka-lite-static` 0.17.5
- the English curriculum database (`ka-lite-content\content_khan_en.sqlite`)
- Inno Setup launchers and Start Menu shortcuts

`Start KA Lite.bat` seeds the curriculum database into
`%USERPROFILE%\.kalite\database\content_khan_en.sqlite` before first launch.
Without it KA Lite creates a 0-byte database, which leaves `/learn/` empty and
hides the admin **Videos** menu. Existing valid databases are never
overwritten.

It also writes `%USERPROFILE%\.kalite\locale\en\en_metadata.json` so the admin
dashboard does not claim the English language pack is missing when the DB and
UI translation are already present.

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

### Curriculum database bug fix (working.2 / working.3)

The first Windows build shipped without a content database. KA Lite then
created a 0-byte `content_khan_en.sqlite`, so `/learn/` was empty and the
admin **Videos** menu was missing. `working.2` bundles the real 90 MB
curriculum database and seeds it on first launch.

Validated on the physical Windows 11 machine by deliberately replacing the
database with a 0-byte file, installing `working.2`, and launching only the
normal Start Menu entry:

- `seed_content.py` reported “Seeding English curriculum database (90 MB)”
  and installed 94,892,032 bytes.
- `/learn/` showed Math, Science, Economics and finance, Arts and humanities,
  Computing, Test prep and Partner content.
- Logged in as `david`, `/update/videos/` returned HTTP 200 and the **Videos**
  menu was present.

`working.3` additionally writes the English language metadata. The seed script
was verified in a clean Wine profile (DB + metadata created); the metadata file
was separately applied to the Windows host and removed the misleading
“download the full English language pack” admin banner while keeping the
Videos menu. The host went offline before the final `working.3` installer could
be deployed there.

The older `working.1` artifact was also installed on the same machine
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
dist/KALiteSetup-0.17.5-working.3.exe   (48 MB)
SHA-256: 2897593cad75ebca653ed6b7ade2938ceb59dc39fbfd21b91ba7c179926b27c2
```

## Notes

- The installer is unsigned. Windows SmartScreen may warn about an unknown
  publisher; choose "More info" → "Run anyway" when testing. Machines with
  Smart App Control enabled will block it entirely; sign the installer with a
  trusted code-signing certificate before distributing it to such machines.
- User data lives in `%USERPROFILE%\.kalite` and is kept on uninstall.
- The curriculum database is bundled, so Learn topics and the Videos menu work
  offline. Video files themselves are not bundled; place them in
  `%USERPROFILE%\.kalite\content`.
- Inno Setup 5.5.3 is vendored in `inno-compiler/`; it runs under Wine.
