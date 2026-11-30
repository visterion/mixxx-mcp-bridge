#!/usr/bin/env bash
# Build tests/js/qjs_runner against the system libQt6Qml/libQt6Core (the
# libraries the mixxx binary links).
#
# Usage: tests/js/build.sh [OUTPUT]   (default: tests/js/build/qjs_runner)
# Exit 77 when a prerequisite is missing (the unittest then skips).
#
# Needs g++ and the Qt 6 headers of QtCore, QtQml and QtNetwork (qtqmlglobal.h
# includes QtNetwork/qtnetworkglobal.h). Header search order:
#   $QT6_INCLUDE_DIR, /usr/include/x86_64-linux-gnu/qt6, /usr/include/qt6.
# Library directory: $QT6_LIB_DIR, else the first of /usr/lib/x86_64-linux-gnu,
# /usr/lib64, /usr/lib that holds libQt6Qml.so.6.
# To get the headers without installing anything:
#   apt-get download qt6-base-dev qt6-declarative-dev
#   dpkg-deb -x qt6-base-dev_*.deb x && dpkg-deb -x qt6-declarative-dev_*.deb x
#   export QT6_INCLUDE_DIR=$PWD/x/usr/include/x86_64-linux-gnu/qt6
# The header version should match the runtime library (qjs_runner prints it).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
src="$here/qjs_runner.cpp"
out="${1:-$here/build/qjs_runner}"
libdir="${QT6_LIB_DIR:-}"

missing() {
  echo "qjs_runner build skipped: $*" >&2
  exit 77
}

command -v g++ >/dev/null 2>&1 || missing "g++ not found"

inc=""
for cand in "${QT6_INCLUDE_DIR:-}" /usr/include/x86_64-linux-gnu/qt6 /usr/include/qt6; do
  if [[ -n "$cand" && -f "$cand/QtQml/qjsengine.h" && -f "$cand/QtCore/qglobal.h" &&
    -f "$cand/QtNetwork/qtnetworkglobal.h" ]]; then
    inc="$cand"
    break
  fi
done
[[ -n "$inc" ]] || missing "Qt 6 headers (QtQml/qjsengine.h) not found; set QT6_INCLUDE_DIR"

if [[ -z "$libdir" ]]; then
  libdir=/usr/lib/x86_64-linux-gnu
  for cand in /usr/lib/x86_64-linux-gnu /usr/lib64 /usr/lib; do
    if [[ -f "$cand/libQt6Qml.so.6" ]]; then
      libdir="$cand"
      break
    fi
  done
fi
for lib in libQt6Qml.so.6 libQt6Core.so.6; do
  [[ -f "$libdir/$lib" ]] || missing "$libdir/$lib not found (set QT6_LIB_DIR)"
done

if [[ -x "$out" && "$out" -nt "$src" && "$out" -nt "${BASH_SOURCE[0]}" ]]; then
  exit 0
fi

mkdir -p "$(dirname "$out")"
g++ -std=c++17 -O1 -fPIC -Wall \
  -I"$inc" -I"$inc/QtCore" -I"$inc/QtQml" \
  "$src" -o "$out.tmp" \
  "$libdir/libQt6Qml.so.6" "$libdir/libQt6Core.so.6"
mv "$out.tmp" "$out"
echo "built $out (headers: $inc)" >&2
