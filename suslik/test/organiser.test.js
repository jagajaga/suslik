// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import { openDb, Store } from '../src/db.js';
import { Folders } from '../src/folders.js';
import * as organiser from '../src/organiser.js';
import { guards } from './organiser-guards.js';

const m = { ...organiser, Folders, openDb, Store };
for (const [name, guard] of Object.entries(guards)) test(name, () => guard(m));
