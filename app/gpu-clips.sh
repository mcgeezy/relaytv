#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
# Produce short, local decoder samples with the image's own FFmpeg.
set -eu
[ "$(dpkg --print-architecture)" = amd64 ] || exit 0
dest=${1:-/opt/relaytv-gpu-probes}
mkdir -p "$dest"
clip() {
    name=$1
    shift
    ffmpeg -nostdin -loglevel error -f lavfi -i color=s=640x360:r=24 \
        -frames:v 5 -filter_threads 1 -threads 1 "$@" "$dest/$name.mkv"
}
clip h264 -c:v libx264 -preset veryfast
for codec in hevc hevc10; do
    pixel=yuv420p
    if [ "$codec" = hevc10 ]; then pixel=yuv420p10le; fi
    clip "$codec" -pix_fmt "$pixel" -c:v libx265 -preset ultrafast \
        -x265-params pools=none:frame-threads=1:log-level=error
done
clip vp9 -c:v libvpx-vp9 -deadline realtime -cpu-used 8
clip av1 -c:v libaom-av1 -cpu-used 8
