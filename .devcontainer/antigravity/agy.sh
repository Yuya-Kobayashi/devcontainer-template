#!/bin/sh
# Installed as /usr/local/bin/agy. Starts Antigravity with the root-owned rules
# from settings.json, and gives the Gemini API key to Antigravity alone:
# Antigravity takes the key only from an environment variable.
set -eu

program="$HOME/.local/share/antigravity/antigravity"
key_file="$HOME/.gemini/api-key"

if [ ! -x "$program" ]; then
  echo "agy: Antigravity is not installed. Run .devcontainer/post-create.sh again." >&2
  exit 1
fi
if [ -z "${GEMINI_API_KEY:-}" ]; then
  if [ -s "$key_file" ]; then
    GEMINI_API_KEY=$(tr -d '[:space:]' <"$key_file")
    export GEMINI_API_KEY
  else
    echo "agy: no Gemini API key; see 'Gemini API key' in .devcontainer/README.md" >&2
  fi
fi
exec "$program" --settings /usr/local/lib/devc/antigravity-settings.json "$@"
