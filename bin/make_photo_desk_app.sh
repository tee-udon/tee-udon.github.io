#!/bin/zsh
# Make "Photo Desk.app" in ~/Applications: double-click it to open the photo
# desk. Run again if you move the repo or switch Ruby versions (the app
# remembers both, because apps don't read your shell settings).
set -e
repo=${0:A:h:h}
app="$HOME/Applications/Photo Desk.app"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

cat > "$tmp/run.sh" <<RUN
#!/bin/zsh
export PATH=${(q)PATH} GEM_HOME=${(q)GEM_HOME} GEM_PATH=${(q)GEM_PATH} LANG=en_US.UTF-8
cd ${(q)repo} || exit 1
mkdir -p .photo-desk
nohup python3 bin/photo_desk.py > .photo-desk/log.txt 2>&1 &
RUN

cat > "$tmp/main.applescript" <<RUN
set script_path to quoted form of (POSIX path of (path to resource "run.sh"))
try
	do shell script "/bin/zsh " & script_path
on error
	display dialog "Photo Desk can't find your site folder. Connect the T7 drive and try again." buttons {"OK"} default button 1 with icon caution with title "Photo Desk"
end try
RUN

python3 "$repo/bin/photo_desk_icon.py" "$tmp/icon.png"
mkdir -p "$HOME/Applications"
rm -rf "$app"
osacompile -o "$app" "$tmp/main.applescript"
cp "$tmp/run.sh" "$app/Contents/Resources/run.sh"
sips -s format icns "$tmp/icon.png" --out "$app/Contents/Resources/applet.icns" > /dev/null
rm -f "$app/Contents/Resources/Assets.car"
/usr/libexec/PlistBuddy -c "Delete :CFBundleIconName" "$app/Contents/Info.plist" 2>/dev/null || true
codesign --force --sign - "$app" 2>/dev/null
touch "$app"
echo "Made $app"
