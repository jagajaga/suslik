// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import { openDb, Store } from '../src/db.js';
import * as folders from '../src/folders.js';
import { guards } from './folder-suggest-guards.js';

const m = { ...folders, openDb, Store };
for (const [name, guard] of Object.entries(guards)) test(name, () => guard(m));
