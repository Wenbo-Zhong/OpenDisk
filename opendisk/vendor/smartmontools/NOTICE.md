# smartmontools 7.5 r5714

OpenDisk bundles unmodified Windows x86-64 smartctl and drivedb.h from the official Windows installer. The program runs in a separate process. No installer, smartd service, database updater or privilege change is required. No warranty is provided.

- Project [smartmontools](https://www.smartmontools.org/)
- License GPL-2.0-or-later, see COPYING.txt, README.txt and AUTHORS.txt. Copyright notices are retained in the corresponding source.
- [Official Windows installer](https://sourceforge.net/projects/smartmontools/files/smartmontools/7.5/smartmontools-7.5.win32-setup.exe/download) SHA-256 `896337fcc253220614cf8cdbd5cf2321c5aa326a37a04160a672a281e6104c70`
- [Corresponding upstream source](https://sourceforge.net/projects/smartmontools/files/smartmontools/7.5/smartmontools-7.5.tar.gz/download) SHA-256 `690b83ca331378da9ea0d9d61008c4b22dde391387b9bbad7f29387f2595f76e`. Included in the ZIP as `sources/smartmontools-7.5.tar.gz`, with build instructions in INSTALL.txt.
- Installer member `bin/smartctl.exe` SHA-256 `b5db94e5082c042be44994b7a4fa8f7b5c8e713b2ab1c9a560d8f7a7995ea27d`, checked against the upstream checksums64.txt.
- Installer member `bin/drivedb.h` SHA-256 `dd39c6a520d38895da61923fe26fe7c9c5eb3f42325f2e4477a06ed7a61966d0`. The Windows release uses CRLF and unexpanded revision markers. Use the installer copy for byte-identical packaging.

To refresh the bundled files, verify both official downloads, extract the two bin members from the installer without running it, and retain the original source archive, COPYING, README, INSTALL and AUTHORS. Update the version and SHA-256 pins in opendisk/smartmontools.py. Run the build and the offline component tests before packaging. Keep this notice, source and license with the application.
