#!/bin/bash
#Sets project build version
set -e

CONFIG_FILE="core/__init__.py"

SHA=$(./release_version.sh sha "${SOURCE_COMMIT:-}")

echo "Setting build version to $SHA in $CONFIG_FILE"

sed -i "s/dev/$SHA/" $CONFIG_FILE

DATE=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)

echo "Setting build date to $DATE in $CONFIG_FILE"

sed -i "s/^API_BUILD_DATE = None$/API_BUILD_DATE = '$DATE'/" $CONFIG_FILE

# without the line above to stamp, a build would report its file's date as its release date
grep -q "^API_BUILD_DATE = '" $CONFIG_FILE || { echo "API_BUILD_DATE not stamped in $CONFIG_FILE"; exit 1; }
