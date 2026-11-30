KA Lite for Windows (maintenance fork)
======================================

This package contains a self-contained 32-bit Python 2.7 runtime and
KA Lite 0.17.5 (maintenance fork). No separate Python installation is
required.

QUICK START
-----------
1. Open the Start Menu and run "Start KA Lite" (or use the desktop
   shortcut if you selected it during installation).
2. A console window opens and your browser is taken to:
       http://127.0.0.1:8008/
3. Keep the console window open while using KA Lite. Press Ctrl+C or
   close the window to stop the server.

If the browser does not open automatically, browse to the URL above
after the console reports that the server is running.

To use a different port (for example if 8008 is already in use), set
KA_LITE_PORT before starting, e.g. from a command prompt:

    set KA_LITE_PORT=8018
    "C:\Program Files (x86)\KA Lite\Start KA Lite.bat"

DATA AND CONTENT
----------------
User data (database, settings, downloaded content) is stored in:
    %USERPROFILE%\.kalite

Uninstalling KA Lite does NOT delete this folder.

The English curriculum database is bundled and copied into
%USERPROFILE%\.kalite\database\content_khan_en.sqlite on first launch.
The English language metadata is installed at the same time. This makes
the Learn topics and the admin Videos menu available offline.

Khan Academy video files themselves are not bundled. Put them in
%USERPROFILE%\.kalite\content, or serve them from the Khan Academy
archive service included in this repository.

ADMINISTRATION
--------------
Create or manage the administrator account with:
    python\python.exe -m kalite manage setup

More documentation: https://github.com/mesangbedo-source/ka-lite

ABOUT
-----
KA Lite is a lightweight Django server for offline Khan Academy content,
originally developed by Learning Equality. This is a community
maintenance fork and is not maintained, sponsored, or endorsed by
Learning Equality. Their successor project is Kolibri:
https://learningequality.org/kolibri/
