# Preview installation

Download the preview artifact from the [successful build run](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/build.yml). Extract the artifact and use `comma.mirror-usb.zip` for USB installation.

1. Park the vehicle and leave the Android head unit running. Use an existing NEMESIS 1.16.9 installation.
2. Extract the USB archive to the USB drive root. The root should contain `NEMESIS.data` and the `packages` directory.
3. Insert the drive and confirm the single APK package in NEMESIS Manager. Select **5W Comma Mirror** under **My Packages** and tap **Launch**.
4. Enter the sender address and authorization token. Connect after confirming the vehicle is parked. Android Back returns from the viewer.
5. To remove the app, select its row in **My Packages** and tap **Uninstall**.

The archive contains the ordinary Android viewer and package descriptors. The preview uses a debug APK. Plan on uninstalling one preview before installing another if they carry different signing keys.
