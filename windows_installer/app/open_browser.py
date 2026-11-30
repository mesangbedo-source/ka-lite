"""Wait for the local KA Lite server, then open the default browser.

Bundled with the Windows installer and launched by Start KA Lite.bat.
Set KA_LITE_PORT to override the default port (8008).
"""
from __future__ import print_function

import os
import socket
import time
import webbrowser

HOST = "127.0.0.1"
PORT = int(os.environ.get("KA_LITE_PORT", "8008"))
TIMEOUT_SECONDS = 600

deadline = time.time() + TIMEOUT_SECONDS
while time.time() < deadline:
    try:
        sock = socket.create_connection((HOST, PORT), 2)
        sock.close()
        webbrowser.open("http://%s:%d/" % (HOST, PORT))
        break
    except socket.error:
        time.sleep(1)
