#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""garmin-sync/sync.py: kept so an old stackless timer (garmin-sync.timer) and anything that calls it keep
working. The sync itself now runs in the connector sandbox (connectors/catalog/garmin/adapter.py); this is the same
entry as scripts/garmin-sync.sh and takes the same lock the old sync did (scripts/garmin_run.py)."""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "config"), os.path.join(REPO, "scripts")]
import instance_settings  # noqa: E402

os.environ.setdefault("GARMIN_DATA_DIR", os.path.join(instance_settings.openclaw_home(REPO), "garmin"))

import garmin_run  # noqa: E402

if __name__ == "__main__":
    sys.exit(garmin_run.main())
