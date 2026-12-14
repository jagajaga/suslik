# SPDX-License-Identifier: AGPL-3.0-only
# The checks CI runs (.github/workflows/), one target each. See docs/DEVELOPMENT.md.
.PHONY: ci lint test test-clean guard compose go go-proof suslik setup-page e2e e2e-full export lock pins licenses reuse
ci: lint test compose

lint:        ; scripts/dev lint
test:        ; scripts/dev test
guard:       ; scripts/dev guard
test-clean:  ; scripts/dev test-clean
compose:     ; scripts/dev compose
go:          ; scripts/dev go
go-proof:    ; scripts/dev go-proof
suslik:      ; scripts/dev suslik
setup-page:  ; scripts/dev setup-page
e2e:         ; scripts/dev e2e
e2e-full:    ; scripts/dev e2e full
lock:        ; scripts/dev lock
pins:        ; python3 scripts/pins.py list
export:      ; @test -n "$(DEST)" || { echo "usage: make export DEST=/path/that/does/not/exist"; exit 2; }; scripts/dev export "$(DEST)"
licenses:    ; python3 scripts/third-party-licenses.py
reuse:       ; scripts/dev reuse
