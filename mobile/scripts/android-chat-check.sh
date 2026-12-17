set -e
node scripts/mock-server.js > /tmp/mock.log 2>&1 &
adb install -r android/app/build/outputs/apk/release/app-release.apk
adb shell pm grant app.aanya.mobile android.permission.POST_NOTIFICATIONS || true
adb shell settings put secure show_ime_with_hard_keyboard 1
code=0; python3 scripts/android-chat-check.py || code=$?
cp /tmp/mock.log shots/server.log
adb logcat -d -t 3000 > shots/logcat.txt
exit $code
