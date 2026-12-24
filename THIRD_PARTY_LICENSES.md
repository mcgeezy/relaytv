# RelayTV Third-Party Notices

RelayTV depends on third-party software and assets. This file is the
human-maintained notice overview for the source repository. Release builds
should also include a generated inventory created from the exact build or
runtime environment.

Generate a release-time inventory with:

```bash
./scripts/generate-third-party-licenses.sh
```

The default output is:

```text
dist/licenses/relaytv-THIRD_PARTY_LICENSES.md
```

## Python Runtime Dependencies

RelayTV uses Python packages including, but not limited to:

- `fastapi`
- `cryptography`
- `PyJWT`
- `python-multipart`
- `uvicorn`
- `yt-dlp`
- `curl-cffi`
- `zeroconf`
- `qrcode`
- `PySide6` when the Qt runtime bundle is installed

The generated inventory records installed package names, versions, and package
metadata license fields where available.

## Container and System Packages

The Docker image installs Debian packages for playback, Qt runtime support,
hardware acceleration, audio, CEC, and diagnostics. Examples include:

- `mpv`
- `libmpv2`
- `cec-utils`
- `ffmpeg`
- `alsa-utils`
- `python3-jeepney` and `python3-pywayland` for Qt display sleep inhibition
- Mesa, VA-API, DRM, Wayland, Vulkan, and Qt runtime libraries
- optional debug/headless packages when build bundles are enabled

The generated inventory records installed Debian packages and versions when run
inside the container or another Debian-based runtime environment.

The `drm-qt` runtime loads a private libmpv built from Debian's mpv source
with the [upstream OpenGL fence fix](https://github.com/mpv-player/mpv/commit/f74adc4243bd9e1a8ee96d187c939e6232510650).
The image contains its patched source and license files in
`/usr/share/doc/relaytv/mpv-source.tar.gz`. See `app/Dockerfile` for the build commands.

The ARM64 image also bundles FFmpeg `8:7.1.6-0+deb13u1+rpt1` from the
[Raspberry Pi OS package and source archive](https://archive.raspberrypi.com/debian/pool/main/f/ffmpeg/).
These files are extracted separately from the system packages. The package
hashes and upstream license notices are in `/opt/relaytv-pi-ffmpeg/SHA256SUMS`
and `/opt/relaytv-pi-ffmpeg/copyright` in the image.

## Bundled Assets

RelayTV includes project artwork and UI assets under:

- `app/relaytv_app/static/brand/`
- `app/relaytv_app/static/providers/`
- `app/relaytv_app/static/weather/`
- `docs/images/`

The provider marks under `app/relaytv_app/static/providers/` are adapted from
[Simple Icons 16.29.0](https://github.com/simple-icons/simple-icons), released
under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The marks
identify their respective services; all trademarks remain the property of
their respective owners.

See [ASSETS.md](ASSETS.md) for RelayTV mark and bundled asset usage rules.

## Release Inventory

For official release artifacts, include the generated inventory alongside the
artifact or inside the container image. The inventory is more specific than
this overview because it is generated from the exact installed environment.

## Corrections

If a third-party notice is missing or inaccurate, open an issue or pull request
with the package/asset name, upstream URL, and license evidence.
