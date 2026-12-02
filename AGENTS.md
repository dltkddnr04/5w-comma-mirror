# 5W Comma Mirror

Preserve the final ZoomPilot render in an unprivileged Android viewer for parked evaluation. Keep transport and encoding out of the UI thread. Keep frame queues and retry work bounded. Only display fresh frames. Do not alter driving models, vehicle control, Panda, CAN, vehicle UI priorities or display restrictions. Do not implement remote input or modify stock system files.

Use the checked-in workflow for Java/Android builds and APK verification. Run `python3 -m unittest discover -s tests -v` for the transport checks. Build the archives with `python3 scripts/package.py <signed-apk>`.

Treat software acceptance and hardware acceptance as independent gates. Software acceptance requires a built, verified APK and Manager archive, automated protocol and emulator checks and a downloadable CI artifact. Hardware acceptance requires parked tests on the named devices, including OEM UI priority and rollback.
