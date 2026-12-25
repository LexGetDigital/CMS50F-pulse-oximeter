#!/usr/bin/env bash
# Test, build and sign build/position-logger.apk. No Gradle.
set -euo pipefail
cd "$(dirname "$0")"

JAR="${ANDROID_JAR:-/usr/lib/android-sdk/platforms/android-23/android.jar}"
# Android's dx. On Debian and Ubuntu it's the package and command "dalvik-exchange";
# their /usr/bin/dx is OpenDX, an unrelated program.
DEXER="${DEXER:-dalvik-exchange}"
KEYSTORE=debug.keystore
APK=build/position-logger.apk

for tool in javac java keytool aapt "$DEXER" zipalign apksigner; do
    command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done
[ -f "$JAR" ] || { echo "missing $JAR (set ANDROID_JAR)" >&2; exit 1; }

rm -rf build
mkdir -p build/classes build/test

javac -nowarn -Xlint:-options -encoding UTF-8 -d build/test \
    src/com/cms50/poslogger/Core.java test/com/cms50/poslogger/CoreTest.java
java -cp build/test com.cms50.poslogger.CoreTest

javac -Xlint:-options -encoding UTF-8 -source 8 -target 8 -bootclasspath "$JAR" \
    -d build/classes src/com/cms50/poslogger/*.java
"$DEXER" --dex --output=build/classes.dex build/classes
aapt package -f -M AndroidManifest.xml -I "$JAR" -F build/unaligned.apk
(cd build && aapt add unaligned.apk classes.dex >/dev/null)
zipalign -f 4 build/unaligned.apk "$APK"

# A throwaway local key. Reinstalling over an app signed with another key fails, so keep it.
[ -f "$KEYSTORE" ] || keytool -genkeypair -keystore "$KEYSTORE" -storetype PKCS12 \
    -storepass android -alias debug -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=Android Debug" 2>/dev/null
apksigner sign --ks "$KEYSTORE" --ks-pass pass:android "$APK"
apksigner verify "$APK"
echo "built $PWD/$APK ($(stat -c %s "$APK") bytes)"
