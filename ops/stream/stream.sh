#!/usr/bin/env bash
# Spotify (librespot pipe) -> relay.py -> ffmpeg MP3 -> Icecast, for the
# BrightSign/Sonos signage stream. Run as the spotify-stream.service unit.
#
# relay.py reclocks librespot's PCM to real time AND owns the ffmpeg->Icecast uplink, reconnecting it
# on its own if Icecast restarts or drops the source — so an Icecast hiccup never needs this unit restarted.
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIBRESPOT="${LIBRESPOT_BIN:-$HOME/.cargo/bin/librespot}"

# shellcheck disable=SC1091
[ -f "$DIR/stream.env" ] && source "$DIR/stream.env"
# shellcheck disable=SC1091
[ -f "$DIR/audio.env" ] && source "$DIR/audio.env" 2>/dev/null || true

export ICECAST_HOST="${ICECAST_HOST:-localhost}"
export ICECAST_PORT="${ICECAST_PORT:-8000}"
export ICECAST_MOUNT="${ICECAST_MOUNT:-/spotify.mp3}"
export ICECAST_SOURCE_PW="${ICECAST_SOURCE_PW:-}"
export STREAM_BITRATE="${STREAM_BITRATE:-128}"

NORM_FLAGS=()
if [ "${NORMALIZE:-0}" = "1" ]; then
  NORM_FLAGS=(
    --enable-volume-normalisation
    --normalisation-gain-type "${NORMALIZE_GAIN_TYPE:-track}"
    --normalisation-method "${NORMALIZE_METHOD:-dynamic}"
    --normalisation-pregain "${NORMALIZE_PREGAIN:-0}"
  )
fi

# `${arr[@]+"${arr[@]}"}`: an empty array must expand to nothing even under `set -u` on older bash.
exec "$LIBRESPOT" \
  --name "Signage" \
  --backend pipe \
  --format S16 \
  --bitrate 320 \
  --initial-volume 80 \
  --disable-discovery \
  --cache "$HOME/.cache/librespot" \
  ${NORM_FLAGS[@]+"${NORM_FLAGS[@]}"} \
  | exec python3 -u "$DIR/relay.py"
