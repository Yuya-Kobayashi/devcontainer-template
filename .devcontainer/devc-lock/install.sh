#!/bin/sh
# Build-time half of the devc-lock Feature. It runs as root after common-utils
# (`installsAfter`), so it can undo the sudo access that common-utils grants.
#
# devcontainer-feature.json does the rest:
# - `entrypoint` runs /usr/local/sbin/devc-lock as root on every container start,
#   including a plain `docker restart`, and exits if it fails, which stops the
#   container.
# - PATH puts the root-owned system directories first, there and in the image,
#   so that root's commands never come from a directory vscode can write to.
set -eu

install -o root -g root -m 0755 lock.sh /usr/local/sbin/devc-lock

rm -f /etc/sudoers.d/vscode "/etc/sudoers.d/${_REMOTE_USER:-vscode}"
