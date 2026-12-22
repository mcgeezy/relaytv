#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
# Raspberry Pi OS Trixie arm64 FFmpeg. Update all nine hashes together from
# the signed Packages index. Leave Debian's packages and loader cache intact.
set -eu
[ "$(dpkg --print-architecture)" = arm64 ] || exit 0
manifest="$(dirname "$0")/SHA256SUMS"
dest=/opt/relaytv-pi-ffmpeg
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$dest/bin" "$dest/lib"
while read -r sha package; do
    curl --retry 3 --connect-timeout 15 -fsSL \
        "https://archive.raspberrypi.com/debian/pool/main/f/ffmpeg/$package" -o "$tmp/$package"
    echo "$sha  $tmp/$package" | sha256sum -c -
    dpkg-deb -x "$tmp/$package" "$tmp/root"
done < "$manifest"
cp -a "$tmp"/root/usr/lib/aarch64-linux-gnu/*.so.* "$dest/lib/"
cp "$tmp/root/usr/bin/ffmpeg" "$tmp/root/usr/bin/ffprobe" "$dest/bin/"
cp -L "$tmp/root/usr/share/doc/ffmpeg/copyright" "$dest/"
cp "$manifest" "$dest/"
# Generate three black frames for each supported depth with the stock encoder.
for depth in 8 10; do
    pixel=yuv420p
    if [ "$depth" = 10 ]; then pixel=yuv420p10le; fi
    ffmpeg -nostdin -loglevel error -f lavfi -i color=s=1920x1080 -frames:v 3 \
        -pix_fmt "$pixel" -c:v libx265 -preset ultrafast \
        -x265-params pools=none:frame-threads=1:log-level=error "$dest/$depth.hevc"
done
LD_LIBRARY_PATH="$dest/lib" "$dest/bin/ffmpeg" -version
LD_LIBRARY_PATH="$dest/lib" mpv --version
