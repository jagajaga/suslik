# SPDX-License-Identifier: AGPL-3.0-only
# The edge (public-edge, and desk-edge on an experimental instance): stock Caddy plus the rate limiter the asker site's
# one fixed limit needs (docs/CIRCLES.md §9.1). Built from go.mod and go.sum of this directory with -mod=readonly, so
# every module is the version and hash pinned there; the builder and the runtime are pinned by digest.
FROM caddy:2.11.9-builder@sha256:409a9e515de42fb07fda78ac23b0c37f75d6a039858c399cad3de5c1c97eeeeb AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY main.go ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags "-s -w" -o /out/caddy . \
    && /out/caddy list-modules | grep -qx http.handlers.rate_limit

FROM caddy:2.11.9@sha256:ba5419d52b77fc3e52d78418342ed27f009d9d36dbae790d12a5dfbbde1b4ab7
COPY --from=build /out/caddy /usr/bin/caddy
