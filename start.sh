#!/usr/bin/env bash
cd "$(dirname "$0")"
export PORT="${PORT:-8616}"
exec python server.py
