#!/usr/bin/env bash
# Build the native training kernel (optional; a pure-Python fallback exists).
set -euo pipefail
cd "$(dirname "$0")"
g++ -O3 -std=c++17 -fPIC -shared -pthread native.cpp -o libfit.so
echo "built roadnet/libfit.so"
