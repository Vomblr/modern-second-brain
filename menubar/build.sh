#!/bin/sh
# Сборка значка и установка в ~/Applications/BrainBar.app. Если он был запущен — перезапускает.
set -e
cd "$(dirname "$0")"
BUILD=build/BrainBar.app
APP="$HOME/Applications/BrainBar.app"

rm -rf "$BUILD"
mkdir -p "$BUILD/Contents/MacOS" "$BUILD/Contents/Resources"
cp Info.plist "$BUILD/Contents/Info.plist"
cp ../assets/icons/second-brain.icns "$BUILD/Contents/Resources/"
# Путь к проекту — в Info.plist: значок работает, куда бы ни поставили второй мозг.
/usr/libexec/PlistBuddy -c "Add :BrainDir string $(cd .. && pwd)" "$BUILD/Contents/Info.plist"
xcrun swiftc -O -swift-version 5 -parse-as-library -module-cache-path "$PWD/build/module-cache" \
    -o "$BUILD/Contents/MacOS/BrainBar" BrainBar.swift MenuViews.swift ModelSettings.swift
codesign --force --sign - "$BUILD"
if [ "${1:-}" = "--build-only" ]; then
    echo "собрано: $PWD/$BUILD"
    exit 0
fi

running=0
pgrep -x BrainBar >/dev/null && running=1 && pkill -x BrainBar
mkdir -p "$HOME/Applications"
rm -rf "$APP"
cp -R "$BUILD" "$APP"
echo "установлено: $APP"
[ "$running" = 1 ] && open "$APP" && echo "перезапущен"
exit 0
