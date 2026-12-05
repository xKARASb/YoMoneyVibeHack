#!/bin/sh
# Build the React admin into dist/. nginx serves that directory.
set -eu
cd "$(dirname "$0")/.."
npm install
npm run build
