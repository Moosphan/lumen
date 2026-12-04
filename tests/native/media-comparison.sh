#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
lab="$(mktemp -d -t lumen-media-comparison)"
lab="$(cd "$lab" && pwd -P)"
trap '/usr/bin/python3 -B -c "import shutil,sys;shutil.rmtree(sys.argv[1])" "$lab"' EXIT
/usr/bin/xcrun swiftc -module-cache-path "$lab/modules" Sources/Lumen/MediaComparison.swift \
    tests/native/MediaComparisonSmoke.swift -o "$lab/media-check"
cat > "$lab/profile.sb" <<'PROFILE'
(version 1)
(allow default)
(deny network*)
(deny file-write*)
(allow file-write* (subpath (param "LAB")) (literal "/dev/null"))
(deny file-read-data (subpath (param "USERDIR")))
(allow file-read-data (subpath (param "LAB")))
PROFILE
LUMEN_MEDIA_FIXTURE="$lab" TMPDIR="$lab" /usr/bin/sandbox-exec -D "LAB=$lab" -D "USERDIR=$HOME" \
    -f "$lab/profile.sb" "$lab/media-check"
