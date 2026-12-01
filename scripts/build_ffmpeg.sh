#!/bin/bash
# Bouwt de eigen LGPL-build van ffmpeg en ffprobe in build/ffmpeg-out (geen externe bibliotheken).
set -e
VERSION=9.0.3
SHA256=ca9648b3add91f598ae8fecdddc18d8e58adc210efff22fd14a3ed39664aa7da
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$HERE/build/ffmpeg-src"
cd "$HERE/build/ffmpeg-src"
if [ ! -d "ffmpeg-$VERSION" ]; then
  curl -fLO "https://ffmpeg.org/releases/ffmpeg-$VERSION.tar.xz"
  echo "$SHA256  ffmpeg-$VERSION.tar.xz" | shasum -a 256 -c -
  tar -xf "ffmpeg-$VERSION.tar.xz"
fi
cd "ffmpeg-$VERSION"
# ffmpeg bakt zijn prefix in het programma (zichtbaar in `ffmpeg -version` en als pad voor presets). Daarom
# een neutrale prefix en installeren via DESTDIR, zodat het pad van de bouwmap niet in de dmg komt.
PREFIX=/opt/local-transcribe/ffmpeg
STAGE="$HERE/build/ffmpeg-stage"
./configure --prefix="$PREFIX" --disable-gpl --disable-nonfree --disable-autodetect \
  --enable-zlib --disable-doc --disable-ffplay --disable-debug --disable-network
make -j"$(sysctl -n hw.ncpu)"
rm -rf "$STAGE" "$HERE/build/ffmpeg-out"
make install DESTDIR="$STAGE"
mv "$STAGE$PREFIX" "$HERE/build/ffmpeg-out"
rm -rf "$STAGE"
"$HERE/build/ffmpeg-out/bin/ffmpeg" -version | head -1
