#!/bin/sh
# Build the widget and put the package archive into an application's vendor/ folder.
# Usage: sdk/vendor.sh /path/to/application
set -eu
app="${1:?Usage: vendor.sh /path/to/application}"
cd "$(dirname "$0")"
npm install --ignore-scripts
npm run build
archive="$(npm pack --silent)"
mkdir -p "$app/vendor"
mv "$archive" "$app/vendor/"
(cd "$app" && npm install --save-dev "./vendor/$archive")
echo "Installed $archive into $app"
