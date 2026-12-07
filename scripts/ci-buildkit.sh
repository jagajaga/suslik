#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The BuildKit daemon the CI build server keeps for the from-scratch install test (install.yml), so a
# pull request's install rebuilds only the image layers it changed instead of every image from nothing
# (about 3 min on a pull request, 6 on main, most of the job).
#
#   scripts/ci-buildkit.sh ensure     start it if it is not running; print E2E_BUILDKIT=tcp://IP:PORT and
#                                     E2E_NETWORK=NAME (for $GITHUB_ENV: scripts/e2e-install-test.sh)
#
# One daemon for every runner on the box, on a network of its own (only the install tests' nested daemons
# join it, by name), so no other container on the shared Docker daemon can reach it. Its cache is bounded
# by BuildKit's own garbage collection (KEEP_MB), and it may use at most CPUS cores and MEMORY of the box,
# in the runners' slice (CGROUP_PARENT), below what the other tenants need. The name carries a hash of its settings: a change here starts a new
# daemon next to the old one, and the old one is stopped once no job can still use it (older than
# STALE_HOURS, longer than any install job may run); its volume is left for the owner to remove (named in
# the log). Nothing is ever removed or pruned here. Docker Hub is read through the box's own mirror
# (BuildKit goes to Docker Hub itself when the mirror does not answer).
set -euo pipefail

IMAGE="moby/buildkit:v0.35.1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"
NETWORK=suslik-ci-buildkit
PORT=1234
KEEP_MB=40000
CPUS=8
MEMORY=12g
STALE_HOURS=3
# The runners' own slice on the box (its CPU weight and memory cap), not beside the box's other tenants.
CGROUP_PARENT=ghr.slice
# The box's long-lived Docker Hub cache, on the default bridge's gateway (install.yml uses it too).
MIRROR_PORT=5050

cmd="${1:-}"
[ "$cmd" = ensure ] || { echo "usage: $0 ensure" >&2; exit 2; }

gw="$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}' 2>/dev/null || true)"
mirror="${gw:+$gw:$MIRROR_PORT}"
config="[worker.oci]
  gc = true
  gckeepstorage = $KEEP_MB
[worker.containerd]
  enabled = false"
if [ -n "$mirror" ]; then
  config="$config
[registry.\"docker.io\"]
  mirrors = [\"$mirror\"]
[registry.\"$mirror\"]
  http = true"
fi
hash="$(printf '%s\n' "$IMAGE" "$CPUS" "$MEMORY" "$CGROUP_PARENT" "$config" | sha256sum | cut -c1-10)"
name="suslik-ci-buildkit-$hash"

docker network inspect "$NETWORK" >/dev/null 2>&1 || docker network create "$NETWORK" >/dev/null 2>&1 \
  || docker network inspect "$NETWORK" >/dev/null   # another job made it first

# Running daemons of other settings no job can still be using (their exact name prefix): stopped, kept.
now="$(date +%s)"
for old in $(docker ps --filter "name=^suslik-ci-buildkit-" --format '{{.Names}}'); do
  [ "$old" = "$name" ] && continue
  started="$(date -d "$(docker inspect -f '{{.Created}}' "$old")" +%s 2>/dev/null || echo "$now")"
  if [ $((now - started)) -gt $((STALE_HOURS * 3600)) ]; then
    docker stop "$old" >/dev/null 2>&1 || true
    echo "ci-buildkit: stopped $old (its settings changed); its cache volume $old-state is left to remove by hand" >&2
  fi
done

if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != true ]; then
  if docker container inspect "$name" >/dev/null 2>&1; then
    docker start "$name" >/dev/null 2>&1 || true
  else
    # A job of another runner may be starting it at the same moment: then this `run` fails on the name.
    docker run -d --label suslik.ci=builder --name "$name" --privileged --restart unless-stopped --network "$NETWORK" \
      --cgroup-parent "$CGROUP_PARENT" --cpus "$CPUS" --memory "$MEMORY" -v "$name-state:/var/lib/buildkit" \
      -e "BUILDKITD_CONFIG=$config" --entrypoint sh "$IMAGE" \
      -c 'mkdir -p /etc/buildkit && printf "%s\n" "$BUILDKITD_CONFIG" > /etc/buildkit/buildkitd.toml && exec buildkitd --addr tcp://0.0.0.0:'"$PORT" \
      >/dev/null 2>&1 || echo "ci-buildkit: $name is being started by another job" >&2
  fi
fi
for _ in $(seq 1 60); do
  docker exec "$name" buildctl --addr "tcp://127.0.0.1:$PORT" debug workers >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$name" buildctl --addr "tcp://127.0.0.1:$PORT" debug workers >/dev/null \
  || { docker logs --tail 30 "$name" >&2; echo "ci-buildkit: $name does not answer" >&2; exit 1; }
ip="$(docker inspect -f "{{(index .NetworkSettings.Networks \"$NETWORK\").IPAddress}}" "$name")"
echo "ci-buildkit: $name ready; cache $(docker exec "$name" buildctl --addr "tcp://127.0.0.1:$PORT" du 2>/dev/null | awk '/^Total:/ {print $2}' || echo '?')" >&2
echo "E2E_BUILDKIT=tcp://$ip:$PORT"
echo "E2E_NETWORK=$NETWORK"
