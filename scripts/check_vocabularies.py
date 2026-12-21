# SPDX-License-Identifier: AGPL-3.0-only
"""No hand-written vocabularies in the code: no word lists, stopword sets, keyword-to-intent
maps, diminutive or kinship dictionaries, junk-name regexes, ending tables or transliteration
tables. The owner's rule, without exception (docs/NO_VOCABULARIES.md says why and what replaces
them: the embedder, the graph's own names and aliases, the LLM, the structure the data carries,
and maintained libraries for transliteration and dates).

How it finds them: by structure, not with a vocabulary of its own. It parses every Python file
(ast) and every JavaScript file (tree-sitter) of the tree and looks at

  - literal collections: a set, list, tuple or dict literal (Python), an array or object literal
    (JavaScript), and a string literal split into words (`"a b c".split()`), nested ones counted
    together with the outermost;
  - regular expressions: every string or regex literal whose pattern parses into alternations,
    counting the literal word that starts each alternative;
  - character tables: a string literal that lists characters rather than spelling anything, i.e.
    at least MIN_TABLE_LETTERS letters, no whitespace and no character twice (a keyboard layout
    such as "qwertyuiop[]asdf…", an alphabet handed to a letter-for-letter
    mapping). No word or identifier has sixteen different letters and no repeat. An encoding's
    digits (base32, base64: digits among them, in code-point order) are not a table of letters.

A collection or a pattern is a vocabulary when it holds at least MIN_WORDS word-like strings:
letters only (any script; an inner hyphen, apostrophe or space allowed), not an identifier
(no underscore, digit, camelCase or dot). Dict and object keys count only when their value is
a constant (a mapping of words to words or numbers), never when it is code or a structure.

What is legitimately such a collection (interface strings shown to the user, names a protocol
or an export format defines, settings read from config) is allowed by exact file and symbol in
ALLOWED below, each with its reason. A symbol is the name the collection is assigned to, or the
function or class it sits in; `<module>` for an anonymous one at the top level.

  python3 scripts/check_vocabularies.py            check the tree (exit 1 on a finding)
  python3 scripts/check_vocabularies.py --all      also print what ALLOWED lets through
  python3 scripts/check_vocabularies.py FILE...    check these files only
  python3 scripts/check_vocabularies.py --root DIR  check another checkout
"""
from __future__ import annotations

import ast
import functools
import json
import os
import re
import subprocess
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

# The word-like test is shared with the connector definition loader, which refuses word lists in
# definitions by the same rule (connectors/engine/wordlike.py).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from connectors.engine.wordlike import MIN_WORDS, wordlike  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MIN_TABLE_LETTERS = 16

# Allowed by exact (file, symbol): what a reader must know to see it is not a vocabulary.
ALLOWED: dict[tuple[str, str], str] = {
    ("scripts/check_vocabularies.py", "ALLOWED"): "this allowlist: files, symbols and their reasons",
    ("scripts/stack-init.py", "CIRCLES_BASE_DIRS"): "file-system names: the circles directories of every installation (phases 1 and 5), their modes and whether they are backed up",
    ("suslik/src/circles-proxy.js", "EVENT_TITLES"): "interface text: the Inbox title of each desk-core event kind",
    ("suslik/scripts/features.py", "DIRECT_RE"): "the HTTP methods and the two direct origins a feature's direct call may name",
    ("suslik/src/contours.js", "WORDS"): "interface text: the words of the Contours screens, by key",
    ("suslik/src/contours.js", "texts"): "interface text: a page's sentence per state (the state ids are the API's)",
    ("suslik/src/contours.js", "answer"): "the API's ids of the owner's answers to the review",
    ("graph-tools/contours.py", "<module>"): "the protocol ids of why an item is unsorted (never shown; the gateway words them)",
    ("graph-tools/contours.py", "tally.per"): "the JSON field names of the per-contour counts",
    ("graph-tools/contour_label.py", "PROPOSE_SCHEMA"): "a JSON schema: its keywords and the answer's field names",
    ("graph-tools/trip_detect.py", "SCHEMA"): "a JSON schema: its keywords and the answer's field names",
    ("graph-tools/contour_seal.py", "Sealer._pass.stats"): "the JSON field names of a sealing pass's counts",
    ("graph-tools/sealed_copy.py", "run_pass.stats"): "the pass's report counters: names its JSON output defines, not "
                                                      "words matched against text",
    ("suslik/src/task-profiles.js", "PROFILES"): "the protocol ids of the task lines (docs/CIRCLES.md §12b), never shown",
    ("suslik/src/task-profiles.js", "WORDS"): "interface text: the words of the task-profile screen, by key",
    ("frontdesk/proto.py", "CHAINS"): "protocol ids: the names of the four signed chains (frontdesk/PROTOCOL.md)",
    ("frontdesk/proto.py", "COMPONENTS"): "protocol ids: the components whose keys sign (frontdesk/PROTOCOL.md)",
    ("frontdesk/proto.py", "ENV_KEYS"): "a wire format's field names: the signed envelope",
    ("frontdesk/proto.py", "PAGE_KEYS"): "a wire format's field names: the decision page leaf (PROTOCOL.md §3)",
    ("frontdesk/proto.py", "GENESIS_KEYS"): "a wire format's field names: the genesis bundle",
    ("frontdesk/proto.py", "BIND_FIELDS"): "field names of the bound answer object (frontdesk/PROTOCOL.md §10)",
    ("frontdesk/plural.py", "FORMS"): "protocol ids: CLDR's plural category names per language (plural_vectors.json)",
    ("frontdesk/llmproxy.py", "SIG_KEYS"): "a wire format's field names: the proofs desk-llm-proxy takes for a text",
    ("frontdesk/llmproxy.py", "DRAFT_KEYS"): "a wire format's field names: a draft request's body (PROTOCOL.md §12)",
    ("frontdesk/llmproxy.py", "FRAME_KEYS"): "a wire format's field names: a peer's MLS frame (federation's frame.rs)",
    ("frontdesk/llmproxy.py", "Proxy._write_draft.res"): "a wire format's field names: the signed draft (PROTOCOL.md §9)",
    ("frontdesk/llmproxy.py", "router.draft"): "protocol ids: the proxy's refusal codes, each with its HTTP status (PROTOCOL.md §12)",
    ("frontdesk/llmproxy.py", "Proxy.signed_heads"): "protocol ids: the two release signers and their heads' directories",
    ("frontdesk/llmproxy.py", "DAY_STATE"): "protocol ids: a day row's states (PROTOCOL.md §9), each as the facts say it",
    ("frontdesk/llm.py", "ROUTES"): "a wire format's field names: what desk-llm forwards on each route (PROTOCOL.md §12)",
    ("frontdesk/draft_schema.py", "FIELDS"): "a wire format's field names: the writer's output (PROTOCOL.md §9)",
    ("frontdesk/draft_schema.py", "SIGNED_FIELDS"): "a wire format's field names: the signed draft (PROTOCOL.md §9)",
    ("frontdesk/draft_schema.py", "json_schema"): "a wire format: the writer's output as a JSON schema",
    ("frontdesk/draft_schema.py", "check"): "a wire format's field names: the writer's output (PROTOCOL.md §9)",
    ("frontdesk/core.py", "SETTINGS"): "settings read from config: desk-core's env names and key files, with what each is for (COMPOSE-NOTES.md)",
    ("frontdesk/circles_setup.py", "SETTINGS"): "settings read from config: circles-setup's env names and key file, with what each is for (COMPOSE-NOTES.md)",
    ("frontdesk/llm.py", "SETTINGS"): "settings read from config: desk-llm's env names and key files, with what each is for (COMPOSE-NOTES.md)",
    ("frontdesk/llmproxy.py", "SETTINGS"): "settings read from config: desk-llm-proxy's env names and key files, with what each is for (COMPOSE-NOTES.md)",
    ("frontdesk/genesis.py", "BLOB_KEYS"): "a wire format's field names: the recovery blob (PROTOCOL.md §6)",
    ("frontdesk/chains.py", "RECORD_KEYS"): "a wire format's field names: a chain record",
    ("frontdesk/chains.py", "_parse_record"): "a wire format's field names: a change leaf",
    ("frontdesk/make_vectors.py", "dcbor_vectors.bad_cbor"): "test vectors: invented values and why each is refused",
    ("frontdesk/make_vectors.py", "keys_vectors"): "test vectors: the labels of invented keys",
    ("frontdesk/make_vectors.py", "envelope_vectors.to"): "test vectors: a wire format's field names and invented ids",
    ("frontdesk/make_vectors.py", "component_vectors.obj"): "test vectors: a wire format's field names and protocol ids",
    ("frontdesk/make_vectors.py", "asker_vectors.ask"): "test vectors: the canonical ask's field names, invented values",
    ("frontdesk/canonical.py", "_AUGMENT"): "UTS #39 §5.1's augmented script sets (Han, Hiragana, Katakana, Hangul, Bopomofo), as the standard defines them",
    ("frontdesk/make_release_vectors.py", "CANONICAL_PASSES"): "test vectors: invented texts, language tags and why each passes",
    ("frontdesk/release_vectors.py", "day_objs.pattern"): "test vectors: an invented week's day states (protocol ids)",
    ("frontdesk/ticks.py", "vectors.refusals"): "test vectors: invented choices' field names and why each is refused",
    ("frontdesk/release_vectors.py", "day_objs.segs"): "test vectors: an invented day's segment states (protocol ids)",
    ("frontdesk/release_vectors.py", "ASK"): "test vectors: the canonical ask's field names, invented values",
    ("frontdesk/release_vectors.py", "hisdays_vectors.entry"): "test vectors: a his-days part's field names, invented dates",
    ("frontdesk/release_vectors.py", "ASK_TOKYO"): "test vectors: the Tokyo ask's field names, invented values",
    ("frontdesk/release_vectors.py", "his_days_cases.cases"): "test vectors: an Adjust's field names, invented dates",
    ("frontdesk/release_vectors.py", "his_days_cases.tokyo"): "test vectors: an invented day's segment states (protocol ids)",
    ("frontdesk/release_vectors.py", "sender_vectors"): "test vectors: an invented policy's intent and precision ids",
    ("frontdesk/release_vectors.py", "sender_vectors.asks"): "test vectors: a parse's field names and intent ids",
    ("frontdesk/release_vectors.py", "sender_vectors.item.dec"): "a wire format's field names: the decision on the outbound item",
    ("frontdesk/release_world.py", "World.commit_in_batch.to"): "a wire format's field names: an invented decision's recipient",
    ("frontdesk/release_world.py", "COMPONENTS"): "protocol ids: the components whose keys the invented owner enrols",
    ("frontdesk/daysign.py", "Interval.__slots__"): "a class's attribute names",
    ("frontdesk/desk_digest.py", "KINDS"): "protocol ids: the kinds of digest question (PROTOCOL.md §9)",
    ("frontdesk/core_decide.py", "UNDOABLE"): "the states of a decision that an undo is taken in",
    ("frontdesk/core_decide.py", "flag_content"): "a wire format's field names: what a flags statement says (PROTOCOL.md §10)",
    ("frontdesk/core_decide.py", "OUTBOUND_KEYS"): "a wire format's field names: desk-core's outbound items (frontdesk/PROTOCOL.md §10)",
    ("frontdesk/core_decide.py", "_decide_one.need"): "a wire format's field names: the decision.sender leaf",
    ("frontdesk/core_decide.py", "_decide_one"): "a wire format's field names: the decision.sender leaf's optional fields",
    ("frontdesk/core_decide.py", "digest"): "protocol ids: the digest directories and the components that write them",
    ("frontdesk/core_desk.py", "Desk.verify_envelope"): "a wire format's field names: the signed envelope and a change leaf",
    ("frontdesk/core_fold.py", "_release.w"): "a wire format's field names: the policy.widen body",
    ("frontdesk/core_ops.py", "CONTENT_FIELDS"): "a wire format's field names: the body fields that name a content row",
    ("frontdesk/job_status.py", "<module>"): "protocol ids: how a scheduled job stands in GET /v1/circles/state (API.md)",
    ("frontdesk/core_readers.py", "READERS"): "protocol ids: the components that keep marks, and the chains each reads",
    ("frontdesk/core_readers.py", "<module>"): "protocol ids: where a reader can stand in GET /v1/circles/state (API.md)",
    ("frontdesk/dirty.py", "CHAINS"): "protocol ids: the four chains, in a file that imports nothing of the desk",
    ("frontdesk/core_routes.py", "owner_router.digest"): "protocol ids: the digest's line ids and their count fields",
    ("frontdesk/fdhttp.py", "serve.H._do"): "a wire format's field names: the error answer {error, code}",
    ("frontdesk/parse_schema.py", "fallback"): "a wire format's field names: the parse's closed schema (§6.3)",
    ("frontdesk/parse_schema.py", "check"): "a wire format's field names: the parse's closed schema (§6.3)",
    ("frontdesk/parse_schema.py", "json_schema.part"): "JSON Schema keywords and the parse's field names (§6.3)",
    ("frontdesk/render.py", "INTENTS"): "protocol ids: the parser's closed intent schema (docs/CIRCLES.md §6.3)",
    ("frontdesk/sender.py", "ROW_SIGNER"): "protocol ids: which component signs which row kind (frontdesk/PROTOCOL.md §9)",
    ("frontdesk/sender.py", "PART_KEYS"): "a wire format's field names: a part of the parse (§6.3)",
    ("frontdesk/sender.py", "HISDAYS_PART"): "a wire format's field names: a part of the his-days statement (PROTOCOL.md §9)",
    ("frontdesk/sender.py", "resolve_parts"): "a wire format's field names: the owner's Adjust of a part",
    ("frontdesk/sender.py", "check_decision"): "a wire format's field names: the decision on the outbound item",
    ("connectors/engine/addon.py", "proof.result"): "the add-on proof report's JSON field names",
    ("connectors/engine/definition.py", "ADDON_NOT_WITH"): "schema field names an add-on may not have beside its addon block",
    ("suslik/src/connector-def.js", "ADDON_NOT_WITH"): "schema field names an add-on may not have beside its addon block",
    ("scripts/connectors_registry.py", "Registry.prove.got"): "the add-on proof report's JSON field names",
    ("scripts/connectors_run.py", "proof.result"): "the add-on proof report's JSON field names",
    ("scripts/ci-quarantine.py", "REQUIRED"): "the fields every entry of tests/quarantine.yml has (the list's schema)",
    ("scripts/ci-flakes.py", "EVIDENCE"): "the kinds of evidence a flaky-test candidate is ranked by, printed as its label (interface text)",
    ("site/arch.mjs", "BOXES"): "the landing page's architecture drawing: box ids and the labels it shows (interface text)",
    ("site/arch.mjs", "EDGES"): "the landing page's architecture drawing: box ids, line kinds and the labels it shows (interface text)",
    ("site/arch.mjs", "ZONES"): "the landing page's architecture drawing: zone ids and titles it shows (interface text)",
    ("site/arch.mjs", "DETAILS"): "the landing page's architecture drawing: the details panel's text (interface text)",
    ("site/arch.mjs", "KIND_WORD"): "the landing page's architecture drawing: line kinds and the words shown for them (interface text)",
    ("site/arch.mjs", "LAYERS"): "the landing page's architecture drawing: layer ids and titles it shows (interface text)",
    ("site/arch.mjs", "BETWEEN"): "the landing page's architecture drawing: layer ids and the labels between them (interface text)",
    ("site/arch.mjs", "COL"): "the landing page's architecture drawing: grid column ids and their positions",
    ("site/arch.mjs", "KIND_LABEL"): "the landing page's architecture drawing: box kinds and the words shown for them (interface text)",
    ("scripts/backup.py", "RESTIC_DIRS"): "restic's repository layout: the format's own fixed folder names",
    ("scripts/ci-changes.py", "FAST_KEEP"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/check_vocabularies.py", "_PY_CONSUMERS"): "Python function names a table may be handed to",
    ("scripts/check_vocabularies.py", "_PY_RE_FUNCS"): "the names of Python's re functions",
    ("scripts/check_vocabularies.py", "_js_const"): "tree-sitter's JavaScript node types",
    ("scripts/check_vocabularies.py", "scan_js.visit.kind"): "tree-sitter's JavaScript node types",
    ("gmail-importer/gmail_backup.py", "IMG_EXT"): "file extensions, MIME types or file-system names",
    ("gmail-importer/gmail_backup.py", "_Html2Md.SKIP"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("gmail-importer/gmail_backup.py", "_Html2Md.BLOCK"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("gmail-importer/gmail_backup.py", "SENDER_KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("gmail-importer/gmail_backup.py", "THREAD_KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("gmail-importer/gmail_backup.py", "THREAD_VERDICTS"): "field, kind or command ids of this code's own data, with the reason shown to the user",
    ("graph-tools/engine.py", "Engine._scope_namespaces"): "graph namespace prefixes",
    ("scripts/memory_import.py", "LEGACY_SOURCES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/memory-import.js", "STATES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/ai.js", "IMPORT_AI_NAMES"): "interface text shown to the user (i18n output)",
    ("setup/src/ai-step.js", "control.options"): "interface text shown to the user (i18n output)",
    ("graph-tools/engine.py", "Engine.VIEW_MODES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/google-actions/gactions.py", "ROLES"): "names a protocol defines: the Drive API's permission roles",
    ("openclaw/skills/google-actions/gactions.py", "WRITE_ARGS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/google-actions/gactions.py", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/evidence.py", "STRONG_KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/graph_view.py", "STRINGS"): "interface text shown to the user (i18n output)",
    ("graph-tools/graph_view.py", "PAGE_KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/graph_view.py", "_MONTHS"): "interface text shown to the user (i18n output)",
    ("graph-tools/graphs_api.py", "VIEWS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/graphs_api.py", "Graphs._meetings"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/graphs_api.py", "LEGACY_CATALOG"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/network.py", "<module>"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graph-tools/people_link.py", "PeopleLink.resolve"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graphiti-feeder/gmail_feeder.py", "SENDER_TIERS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("graphiti/memgraph/graphiti_memgraph/driver.py", "RANGE_INDEXES"): "Memgraph schema: labels and properties",
    ("graphiti/memgraph/graphiti_memgraph/driver.py", "EDGE_INDEXES"): "Memgraph schema: labels and properties",
    ("graphiti/memgraph/graphiti_memgraph/text_index.py", "TEXT_INDEXES"): "file extensions, MIME types or file-system names",
    ("graphiti/memgraph/graphiti_memgraph/driver.py", "MemgraphDriver._ddl"): "Memgraph's own error messages, to retry a lock conflict",
    ("graphiti/memgraph/graphiti_memgraph/search.py", "TEXT_FIELDS"): "file extensions, MIME types or file-system names",
    ("openclaw/skills/garmin/garmin_monitor.py", "build_ai_context"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/gmail/gmail.py", "main.meta"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("openclaw/skills/gmail/gmail.py", "SEARCH_HEADERS"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("openclaw/skills/google-actions/sidecar.py", "FIELDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/google-actions/sidecar.py", "gmail_call"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people.py", "SOURCES"): "interface text shown to the user (i18n output)",
    ("openclaw/skills/people-registry/people_notes.py", "MANAGED"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_notes.py", "SOURCE_LABEL"): "interface text shown to the user (i18n output)",
    ("openclaw/skills/people-registry/people_notes.py", "YAML_WORDS"): "YAML 1.1's boolean literals, quoted so a note keeps its value",
    ("openclaw/skills/people-registry/people_notes.py", "Sync.__init__.s"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_notes.py", "Sync.read_back"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_notes.py", "Sync.project.new_written"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_registry.py", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_registry.py", "Registry.merge"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_registry.py", "Registry.find"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_registry.py", "Registry.find_not_person"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_registry.py", "NOT_PERSON_KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/people-registry/people_seed.py", "seed.n"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/proactive/proactive.py", "LABEL"): "interface text shown to the user (i18n output)",
    ("openclaw/skills/proactive/proactive_config.py", "FEATURES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/proactive/proactive_config.py", "DAYS"): "the config's own day and time-unit values",
    ("openclaw/skills/proactive/proactive_config.py", "DEFAULTS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/promises/promises.py", "source.kind"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/promises/promises.py", "main.status"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/promises/promises_store.py", "SCHEMA"): "SQL schema of the promises store",
    ("openclaw/skills/rag-query/query.py", "VALID_MODES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/connectors_registry.py", "Registry.said.event"): "the liveness job's own event ids, said in the owner's words",
    ("scripts/module_doctor.py", "ACTIONS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/module_doctor.py", "FIELD_RE"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/modcare.py", "pending_by_module"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/self-admin/selfadmin.py", "VERBS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/self-admin/selfadmin.py", "OPTIONS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/self-admin/selfadmin.py", "main"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("openclaw/skills/telegram-chats/tgchats.py", "main"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("proactive/common.py", "DAYS_INDEX"): "the config's own day and time-unit values",
    ("proactive/common.py", "INBOX_TITLES"): "interface text shown to the user (i18n output)",
    ("proactive/context.py", "CONTEXT_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("proactive/promises_sync.py", "MEETING_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("proactive/promises_sync.py", "CHAT_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("scripts/audit/collect.py", "collect_meta"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/audit/ledger.py", "KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/audit/scan.py", "IMAGE_MAGIC"): "image format names by magic number",
    ("scripts/audit/scan.py", "EXIF_TAGS"): "EXIF tag names",
    ("scripts/backup_copies.py", "KINDS"): "field, kind or command ids of this code's own data (a copy's kinds: rclone backend names, flags and the title shown)",
    ("scripts/backup_copies.py", "ADOPTED_TITLES"): "interface text shown to the user (the title shown for an adopted remote, keyed by rclone's own backend type ids)",
    ("scripts/copies_page.py", "ORDINALS"): "interface text shown to the user (\"Second copy\", \"Third copy\")",
    ("scripts/copies_page.py", "Copies.view.login"): "JSON-schema and field names (CopyLogin.input, docs/API.md)",
    ("scripts/copies_page.py", "Copies._check"): "field, kind or command ids of this code's own data (the mirror guard's states, scripts/backup.py)",
    ("suslik/src/extensions.js", "COPY_STATES"): "field, kind or command ids of this code's own data (a copy's states, JSON enum)",
    ("suslik/src/extensions.js", "COPY_ACTIONS"): "field, kind or command ids of this code's own data (a copy's actions, JSON enum)",
    ("scripts/backup_page.py", "MIRROR_STATES"): "field, kind or command ids of this code's own data (the second copy's states, JSON enum)",
    ("suslik/src/extensions.js", "MIRROR_STATES"): "field, kind or command ids of this code's own data (the second copy's states, JSON enum)",
    ("scripts/backup.py", "COUNT_QUERIES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/backup.py", "LEGACY_PARTS"): "service and layout ids with their paths, until each service is described (shrink-only)",
    ("scripts/backup.py", "EXTRA_KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/backup.py", "MISSING_IN_THIS_SQLITE"): "SQLite's own error messages for a missing extension",
    ("scripts/changelog.py", "SECTIONS"): "conventional-commit types and their release-note headings",
    ("scripts/changelog.py", "USER_SECTIONS"): "the change log's API keys (docs/API.md Release) and its headings shown to the user",
    ("scripts/changelog.py", "USER_HIDDEN_TYPES"): "conventional-commit types that change nothing a user sees",
    ("scripts/ci-changes.py", "VISUAL_SCREENS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/ci-changes.py", "main"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/docs_check.py", "CHECKED"): "file extensions, MIME types or file-system names",
    ("scripts/graph_reembed.py", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/graph_reembed.py", "main"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/healthcheck.py", "EXPECTED_CONTAINERS"): "service, module, package or step ids",
    ("scripts/healthcheck.py", "FRESHNESS_H"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/healthcheck.py", "KEY_MODULE"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/healthcheck.py", "WA_PROBLEM"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/import-export.py", "TG_KIND"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/import-export.py", "TG_HTML_LABEL"): "interface text shown to the user (i18n output)",
    ("scripts/installer.py", "SECRET_NAME"): "the naming convention of this project's own secret settings",
    ("scripts/installer.py", "AI_PROVIDERS"): "service, module, package or step ids",
    ("scripts/installer.py", "MODULES"): "service, module, package or step ids",
    ("scripts/installer.py", "ON_DEMAND"): "service, module, package or step ids",
    ("scripts/installer.py", "STATES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/installer.py", "Asker.yes"): "the answers file's boolean values",
    ("scripts/setup_terminal.py", "KEY_GROUPS"): "interface text shown to the user (the setup page's keys.js groups, in the terminal)",
    ("scripts/setup_terminal.py", "STEP_WORDS"): "interface text shown to the user, by the setup's step ids",
    ("scripts/setup_terminal.py", "Term.yes"): "the terminal's yes/no answers (the installer's Asker.yes takes the same)",
    ("scripts/setup_terminal.py", "ask_backups.options"): "interface text shown to the user, by backup destination ids",
    ("scripts/setup_terminal.py", "ask_import_cap.by"): "interface text shown to the user (the setup page's IMPORT_AI_NAMES)",
    ("scripts/installer.py", "module_login"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/installer.py", "doctor_core"): "service, module, package or step ids",
    ("scripts/jobs.py", "DOW"): "the config's own day and time-unit values",
    ("scripts/jobs.py", "SPAN_UNITS"): "the config's own day and time-unit values",
    ("scripts/jobs.py", "KNOWN"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/maps_timeline.py", "analyze.P"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/maps_timeline.py", "analyze.tot"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/maps_upload.py", "merge.stats"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/mcp-probe.py", "CALLS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/mcp-probe.py", "main.init"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("docs/examples/owner-modules/linkedin/image/jobs/relogin.py", "probe"): "the MCP initialize handshake's protocol fields",
    ("scripts/pins.py", "compose_services"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/pins.py", "pinned_versions"): "service, module, package or step ids",
    ("scripts/render-openclaw.py", "EXEC_MODES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/salience.py", "CATEGORY_WEIGHT"): "the product's own fact categories and their weights",
    ("scripts/ai_models.py", "PROVIDERS"): "service, module, package or step ids",
    ("scripts/ai_models.py", "usable"): "the fields of a provider API's request",
    ("scripts/setup_boot.py", "STEPS"): "service, module, package or step ids",
    ("scripts/backup_dest.py", "NAMES"): "interface text shown to the user (i18n output)",
    ("scripts/backup_dest.py", "rclone_section.provider"): "service, module, package or step ids",
    ("stack/setup/status.py", "BACKUP_STATES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("stack/setup/status.py", "SetupDir.note_backup"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/extensions.js", "DEST_PROVIDERS"): "service, module, package or step ids",
    ("setup/src/backups.js", "HETZNER_LOCATIONS"): "interface text shown to the user (i18n output)",
    ("setup/src/backups.js", "SPACES_REGIONS"): "interface text shown to the user (i18n output)",
    ("setup/src/backups.js", "BACKUP_HOW"): "interface text shown to the user (i18n output)",
    ("setup/src/backups.js", "BACKUP_AUTO"): "interface text shown to the user (i18n output)",
    ("scripts/backup_dest.py", "LABELS"): "interface text shown to the user (i18n output)",
    ("scripts/backup_dest.py", "SHOWN_FIELDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/wire.js", "BOX_OPS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/setup_boot.py", "Boot.assistant.provider"): "service, module, package or step ids",
    ("scripts/stack-init.py", "SCOPES"): "service, module, package or step ids",
    ("scripts/stack-init.py", "SCOPE_SERVICES"): "service, module, package or step ids",
    ("scripts/stack-init.py", "main"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/subscription_signin.py", "CLAUDE"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/subscription_signin.py", "CHATGPT"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/third-party-licenses.py", "PYPI"): "service, module, package or step ids",
    ("scripts/third-party-licenses.py", "PROGRAMS"): "service, module, package or step ids",
    ("scripts/third-party-licenses.py", "DEBIAN"): "service, module, package or step ids",
    ("scripts/third-party-licenses.py", "CRATES"): "service, module, package or step ids",
    ("scripts/third-party-licenses.py", "COPYLEFT"): "SPDX licence identifiers",
    ("scripts/update-check.py", "components"): "service, module, package or step ids",
    ("scripts/update-check.py", "components.own"): "service, module, package or step ids",
    ("scripts/update-check.py", "ALERTING_SEVERITIES"): "GitHub advisory severity levels",
    ("scripts/update-check.py", "SEVERITY_RANK"): "GitHub advisory severity levels",
    ("scripts/whatsapp-render.py", "IMG_EXT"): "file extensions, MIME types or file-system names",
    ("scripts/whatsapp-render.py", "AUD_EXT"): "file extensions, MIME types or file-system names",
    ("secrets-panel/app.py", "PAY_FIELDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("secrets-panel/app.py", "Handler.selfadmin_get.chosen"): "interface text shown to the user (i18n output)",
    ("secrets-panel/app.py", "GOOGLE_SCOPES"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("secrets-panel/app.py", "InternalHandler.do_GET"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/appops.py", "_card.card"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/appops.py", "view.pay"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/appops.py", "view.w"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/appops.py", "publish_devices.items"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/cdpfill.py", "INSPECT"): "JavaScript identifiers of the page helper",
    ("selfadmin/cdpfill.py", "CLICK"): "JavaScript identifiers of the page helper",
    ("selfadmin/cdpfill.py", "PRESSABLE"): "JavaScript identifiers of the page helper",
    ("selfadmin/cdpfill.py", "FIND"): "HTML autocomplete tokens and input types (the HTML standard)",
    ("selfadmin/cdpfill.py", "op_pay_fill"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/codeprop.py", "DENY"): "path rules with the descriptions shown to the owner",
    ("selfadmin/codeprop.py", "patch_paths.m"): "git diff's own rename/copy headers",
    ("selfadmin/codeprop.py", "v_propose"): "git diff's own markers",
    ("selfadmin/execute.py", "v_logs.unit"): "the config's own day and time-unit values",
    ("selfadmin/ops.py", "DECISION_KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/ops.py", "Ops.write_result.out"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/payments.py", "BRANDS"): "card networks of the card-number prefix table, shown to the owner",
    ("selfadmin/payments.py", "REPLY_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("selfadmin/payments.py", "FIELDS_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("selfadmin/payments.py", "OUTCOME_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("selfadmin/payments.py", "_finish"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/payments.py", "CONFIRM_SCHEMA_BASE"): "JSON schema of a model's structured output or a tool's parameters",
    ("selfadmin/payments.py", "SETTINGS_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("selfadmin/payments.py", "publish.log"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/payrecords.py", "FINAL"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/payrecords.py", "CLOSE_AS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/selfupdate.py", "SKIP_DIRS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/selfupdate.py", "UPDATE_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("selfadmin/selfupdate.py", "public_status.out"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/selfupdate.py", "report"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/verbs.py", "TOP_KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("selfadmin/verbs.py", "COMMIT_SUBJECT"): "conventional-commit types",
    ("selfadmin/verbs.py", "MODULES_SWITCHABLE"): "service, module, package or step ids",
    ("selfadmin/verbs.py", "SERVICES_RESTARTABLE"): "service, module, package or step ids",
    ("setup/build.mjs", "EXPORT"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/build.mjs", "TOP_NAME"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "ALLOWED_TAGS"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "SVG_TAGS"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "BAD_ATTRS"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "URL_PARTS"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "KEYWORDS"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "BLOCK_AFTER"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/check-network.mjs", "HTML_TAGS"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("setup/e2e/mock/providers.mjs", "PROVIDER_CORS"): "fixtures of the setup page's e2e mock",
    ("setup/e2e/mock/providers.mjs", "STEP_IDS"): "fixtures of the setup page's e2e mock",
    ("setup/e2e/mock/providers.mjs", "mockAll"): "fixtures of the setup page's e2e mock",
    ("setup/src/backups.js", "backupChoices"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/catalog.js", "NEAR"): "names a protocol defines: IANA time zone prefixes and the providers' region ids",
    ("setup/src/services.js", "SERVICE_STATES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/services.js", "SERVICE_GROUPS"): "interface text shown to the user (i18n output)",
    ("setup/src/services.js", "counts"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/server.js", "PAIR_QUERY"): "the gateway's own route paths",
    ("suslik/src/setup-notices.js", "CONNECT_IN_APP"): "interface text shown to the user (i18n output)",
    ("suslik/src/setup-notices.js", "BACKUPS_OFF"): "interface text shown to the user (i18n output)",
    ("setup/e2e/mock/providers.mjs", "createAnswer.error"): "fixtures of the setup page's e2e mock",
    ("setup/e2e/mock/providers.mjs", "mockAll.error"): "fixtures of the setup page's e2e mock",
    ("setup/e2e/mock/providers.mjs", "mockAll.action"): "fixtures of the setup page's e2e mock",
    ("suslik/src/setup-notices.js", "FEATURE_NAMES"): "interface text shown to the user (i18n output): an Inbox notice's feature names",
    ("setup/src/ai.js", "AI_CHOICES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/keys.js", "KEY_GROUPS"): "interface text shown to the user (i18n output): the More features step's groups and keys",
    ("scripts/sources.py", "DEFAULTS"): "a source's setting names and default values (docs/API.md Memory sources)",
    ("scripts/sources.py", "LEGACY_SPEC"): "the sources' ids, their jobs, lock and state files and namespace prefixes (config/jobs.toml, the graph's group_ids)",
    ("scripts/sources.py", "whatsapp_backup"): "a scope row's field names and its interface text (docs/API.md Memory sources)",
    ("scripts/sources.py", "delete_namespaces"): "the graph's node labels (graphiti's schema)",
    ("suslik/src/sources.js", "LEGACY_SPEC"): "the sources' ids, what each offers, and their interface text (docs/API.md Memory sources)",
    ("suslik/src/sources.js", "CONNECTION_TITLE"): "the Connections API's ids and their titles as connect.js shows them (interface text)",
    ("suslik/src/sources.js", "behindWhy.fix"): "a fix's action id and its button label (interface text)",
    ("suslik/src/sources.js", "stateOf"): "a fix's action id and its button label (interface text)",
    ("suslik/src/sources.js", "FEEDS"): "the API's enum of a source's feed state (docs/API.md Memory sources, State.feed)",
    ("scripts/sources.py", "plain_end"): "systemd's own Result values (systemd.exec), turned into interface text",
    ("suslik/src/connect.js", "SPEC"): "the Connections API's ids and field names (docs/API.md) and their interface text (i18n output)",
    ("suslik/src/connect.js", "LOGIN_STATES"): "a sign-in's states as the API names them (docs/API.md Connections)",
    ("suslik/src/action-outcome.js", "STATES"): "an action outcome's states as the API names them (docs/API.md Action outcomes)",
    ("scripts/action_outcome.py", "STATES"): "an action outcome's states as the API names them (docs/API.md Action outcomes)",
    ("suslik/meetings/server/app/jobs.py", "STAGE_REASONS"): "a recording's stage ids as the API names them (`stage`) and their interface text",
    ("suslik/src/action-outcome.js", "END_STATES"): "how a run ended, as the API names it (docs/API.md Action outcomes)",
    ("scripts/action_outcome.py", "END_STATES"): "how a run ended, as the API names it (docs/API.md Action outcomes)",
    ("scripts/connectors_more.py", "RESERVED"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("scripts/connectors_more.py", "probe_mcp"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("scripts/connectors_more.py", "More.state.c"): "the Connections API's ids and field names (docs/API.md) and their interface text (i18n output)",
    ("suslik/src/connect.js", "MORE_STATES"): "a connector's states as the API names them (docs/API.md More connectors)",
    ("suslik/src/connect.js", "addCustom"): "the custom MCP server's request fields as the API names them (docs/API.md More connectors)",
    ("suslik/src/connect.js", "GOOGLE_PATHS"): "the Google setup's step ids as the API names them (docs/API.md Google setup)",
    ("suslik/src/connect.js", "API_STATES"): "the live check's states as the API names them (docs/API.md Google setup)",
    ("suslik/src/connect.js", "GOOGLE_ANSWER_PAGES"): "interface text shown to the user (i18n output): the browser page after Link account",
    ("scripts/connector.py", "MODULES"): "the Connections API's ids (docs/API.md) and the installer's module names behind them",
    ("scripts/connector.py", "SIGNINS"): "the Connections API's ids that have a sign-in (docs/API.md)",
    ("scripts/connector.py", "KEYS"): "interface text shown to the user (i18n output): each key's label and description",
    ("scripts/connector.py", "Connector.RUN_REASONS"): "interface text shown to the user: why a run asked for now did not finish, by the scheduler's own result words and exit codes",
    ("scripts/connector.py", "Connector.IMPORT_JOBS"): "the scheduler's job names (config/jobs.toml) of each history import",
    ("suslik/src/memory-import.js", "DEFAULT_CAP"): "the memory import's default caps by the API's mode names (scripts/memory_import.py DEFAULT_CAP, DEFAULT_SHARE)",
    ("scripts/connector.py", "TITLES"): "interface text shown to the user (i18n output): each connection in a sentence",
    ("scripts/connector.py", "Connector.switch_now"): "the Telegram backup's data directories, as ./install module login telegram makes them",
    ("setup/src/keys.js", "KEY_GROUPS.keys"): "interface text shown to the user (i18n output): the keys of a More features group",
    ("setup/src/progress.js", "PROGRESS_LABELS"): "interface text shown to the user (i18n output)",
    ("setup/src/ai.js", "AI_KEY_HOW"): "interface text shown to the user (i18n output): where a key is made, click by click",
    ("setup/src/ai.js", "STEP_FIELDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/cloud.js", "CLOUD_TOKEN_HOW"): "interface text shown to the user (i18n output): where a provider token is made, click by click",
    ("setup/src/hero.js", "HERO_PATHS"): "interface text shown to the user (i18n output): the ways to run Suslik",
    ("setup/src/steps.js", "WIZARD_STEPS"): "interface text shown to the user (i18n output): the names on the step bar",
    ("setup/src/steps.js", "MEMORY_FIELDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/progress.js", "PROGRESS_TEXT"): "file extensions, MIME types or file-system names",
    ("setup/src/progress.js", "renderProgress"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/wire.js", "EVENT_TAGS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("setup/src/wire.js", "OPS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("stack/dockerproxy/proxy.py", "DENY_READS"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("stack/dockerproxy/proxy.py", "CONTAINER_VERBS"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("stack/setup/status.py", "STEP_IDS"): "service, module, package or step ids",
    ("suslik/meetings/server/app/fireflies.py", "Importer._poll.out"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/looks.py", "SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/meetings/server/app/main.py", "public_job.keys"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/main.py", "create_app.assign_lines.keys"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/match.py", "SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/meetings/server/app/people.py", "ALIAS_SOURCES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/people.py", "KIND_SOURCES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/people.py", "SOURCE_ORDER"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/people.py", "NOT_PERSON_KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/people.py", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/resumable.py", "META_KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/speakers.py", "line_target"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/meetings/server/app/suggest.py", "describe.head"): "confidence levels and the words shown for them",
    ("suslik/meetings/server/app/summarize.py", "SUMMARY_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/meetings/server/app/voice_tasks.py", "STEPS"): "service, module, package or step ids",
    ("suslik/meetings/server/tools/voice_eval.py", "main"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "OPTION"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "PARAMETERS.properties.kind"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "PARAMETERS.properties.media"): "JSON schema for interactive card media",
    ("suslik/src/interactive-media.js", "mediaURL"): "reserved local network suffixes excluded from external media URLs",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "PARAMETERS.properties.items"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "PARAMETERS.properties.fields"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/scripts/avatar-sheet.mjs", "TOPICS"): "sample inputs of a design script",
    ("suslik/scripts/features.py", "KEYS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/scripts/features.py", "TEST_PATHS"): "file extensions, MIME types or file-system names",
    ("suslik/scripts/features.py", "GW_RE"): "HTML and JavaScript grammar (tags, attributes, keywords): fastify's route methods",
    ("suslik/scripts/features.py", "TABLE_RE"): "HTML and JavaScript grammar (tags, attributes, keywords): fastify's route methods",
    ("suslik/scripts/features.py", "COMPUTED_RE"): "HTML and JavaScript grammar (tags, attributes, keywords): fastify's route methods",
    ("suslik/scripts/features.py", "PY_RE"): "HTTP, Gmail, Docker or OpenClaw protocol names: FastAPI's route decorators",
    ("suslik/scripts/features.py", "PY_ANY_RE"): "HTTP, Gmail, Docker or OpenClaw protocol names: FastAPI's route decorators",
    ("suslik/scripts/features.py", "TYPE_RE"): "Swift grammar: the keywords that declare a type",
    ("suslik/scripts/features.py", "APP"): "interface text shown to the user: the apps' names in the README table",
    ("suslik/src/activity.js", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/activity.js", "s"): "file extensions, MIME types or file-system names",
    ("suslik/src/activity.js", "noteName"): "file extensions, MIME types or file-system names",
    ("suslik/src/activity.js", "fallbackLabel"): "interface text shown to the user (i18n output)",
    ("suslik/src/background.js", "STATUS"): "interface text shown to the user (i18n output)",
    ("suslik/src/background.js", "DOC_EXT"): "file extensions, MIME types or file-system names",
    ("suslik/src/bridge.js", "ATTACHMENT_BLOCKS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/bridge.js", "isInternalRow"): "OpenClaw's own fixed English markers on system rows (its format)",
    ("suslik/src/bridge.js", "kinds"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "MESSAGE_READ_ACTIONS"): "OpenClaw tool and action identifiers in the scheduled approval policy",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "BROWSER_VIEW_ACTIONS"): "OpenClaw tool and action identifiers in the scheduled approval policy",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "EXECUTION_TOOLS"): "OpenClaw tool and action identifiers in the scheduled approval policy",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "AGENT_TOOLS"): "JSON schemas and descriptions of personal agent tools",
    ("suslik/src/agent-schedule.js", "days"): "agents/v1 Schedule.days enum indexed by UTC weekday",
    ("suslik/src/agent-runner.js", "card.options"): "button ids and labels for a single scheduled tool call",
    ("suslik/src/personal-agents.js", "allowed"): "agent lifecycle transitions by API operation and state",
    ("suslik/src/personal-agents.js", "editable"): "agents/v1 fields editable by the owner",
    ("suslik/src/personal-agents.js", "s.card.card.options"): "button ids and labels for a draft agent",
    ("suslik/src/personal-agents.js", "command.card.options"): "button ids and labels for a draft action",
    ("suslik/src/cards.js", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/cards.js", "FIELD_TYPES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/cards.js", "LIMITS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/chat-merge.js", "DIGEST_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/memory-gate.js", "SENSITIVE_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/chat-merge.js", "CONTINUE_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/chat-merge.js", "L_CONTINUE"): "interface text shown to the user (i18n output)",
    ("suslik/src/tidy.js", "VERIFY_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/tidy.js", "HINT_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "NEW_CHAT_PARAMETERS"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/openclaw-plugin/suslik-cards/index.js", "CLOSE_PARAMETERS"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/cards.js", "DEFAULT_SUBMIT"): "interface text shown to the user (i18n output)",
    ("suslik/src/chat-look.js", "CATEGORY_COLORS"): "interface text shown to the user (i18n output)",
    ("suslik/src/chat-look.js", "MAIN_LOOK"): "interface text shown to the user (i18n output)",
    ("suslik/src/circle-names.js", "SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/circle-names.js", "kind"): "interface text shown to the user (i18n output)",
    ("suslik/src/diagnostics.js", "FIELDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/dossier.js", "OUTPUT"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/dossier.js", "exclude"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/file-types.js", "FILE_TYPES"): "file extensions, MIME types or file-system names",
    ("suslik/src/file-types.js", "EXT"): "file extensions, MIME types or file-system names",
    ("suslik/src/file-types.js", "fileType"): "file extensions, MIME types or file-system names",
    ("suslik/src/files.js", "p"): "file extensions, MIME types or file-system names",
    ("suslik/src/find-text.js", "TYPE_LABELS"): "interface text shown to the user (i18n output)",
    ("suslik/src/find-text.js", "FIND_TYPES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/find.js", "NON_OWNER_TYPES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/find.js", "PRIOR_SHORT"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/find.js", "TEXT_EXT"): "file extensions, MIME types or file-system names",
    ("suslik/src/find.js", "ACTIONS"): "interface text shown to the user (i18n output)",
    ("suslik/src/folders.js", "ORGANISE_SCHEMA.properties.folders.items.properties.chats"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "ORGANISE_SCHEMA.properties.folders.items.required"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "TIDY_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "RETITLE_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "SIMILAR_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "ASSIGN_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "REVIEW_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/folders.js", "SAME_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/organiser.js", "BASE_BARS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/organiser.js", "KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/organiser.js", "ARCHIVE_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/organiser.js", "counts"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/organiser.js", "ADDED"): "SQL column names and definitions of this code's own tables",
    ("suslik/src/organiser.js", "LOOP_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/organiser.js", "cols"): "SQL column names of this code's own tables",
    ("suslik/src/organiser.js", "def"): "SQL column defaults of this code's own tables",
    ("suslik/src/archive-rules.js", "LEVEL_TEXT"): "interface text shown to the user (the levels' titles and lines)",
    ("suslik/src/archive-rules.js", "CLOCKS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/inbox.js", "TARGET"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/live.js", "event"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/live.js", "SPEAKER_NAME"): "the live protocol's speaker ids and their labels",
    ("suslik/src/meeting-context.js", "day"): "Intl.DateTimeFormat options",
    ("suslik/src/live-memory.js", "day"): "Intl.DateTimeFormat options",
    ("suslik/src/meetings-proxy.js", "PASS_REQUEST"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("suslik/src/meetings-proxy.js", "DROP_RESPONSE"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("suslik/src/mentions.js", "MENTION_TYPES"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/mentions.js", "REFS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/mentions.js", "want"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("suslik/src/naming.js", "SYSTEM_USER"): "OpenClaw's own fixed English markers on system rows (its format)",
    ("suslik/src/naming.js", "ICON_SCHEMA"): "JSON schema of a model's structured output or a tool's parameters",
    ("suslik/src/openclaw.js", "CLIENT"): "HTTP, Gmail, Docker or OpenClaw protocol names",
    ("suslik/src/secrets.js", "options"): "interface text shown to the user (i18n output)",
    ("suslik/src/telegram-format.js", "s"): "URL schemes",
    ("suslik/src/telegram-format.js", "visibleLength"): "HTML entity names",
    ("suslik/src/telegram-mirror.js", "postFile"): "file extensions, MIME types or file-system names",
    ("suslik/src/tts.js", "TTS_VOICES"): "interface text shown to the user (i18n output)",
    ("suslik/src/widgets.js", "EXTERNAL"): "file extensions, MIME types or file-system names",
    ("suslik/src/widgets.js", "checkScripts"): "HTML and JavaScript grammar (tags, attributes, keywords)",
    ("suslik/src/widgets.js", "LINK_PERMISSIONS"): "permission-policy feature names",
    ("suslik/src/workspace-docs.js", "LANG"): "file extensions, MIME types or file-system names",
    ("telegram-backup/bin/build-vault.py", "TYPE_DIR"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("telegram-backup/bin/build-vault.py", "TYPE_LABEL"): "interface text shown to the user (i18n output)",
    ("telegram-backup/bin/build-vault.py", "IMG_EXT"): "file extensions, MIME types or file-system names",
    ("telegram-backup/bin/build-vault.py", "AUD_EXT"): "file extensions, MIME types or file-system names",
    ("telegram-backup/bin/tg-html-import.py", "FOLDERS"): "folder names of Telegram's HTML export",
    ("telegram-backup/bin/tg-html-import.py", "KIND"): "folder names of Telegram's HTML export and media kinds",
    ("telegram-backup/bin/tg-html-import.py", "IMG"): "file extensions, MIME types or file-system names",
    ("telegram-backup/bin/tg-textlog-import.py", "EXT_MARK"): "file extensions, MIME types or file-system names",
    ("whatsapp-importer/wa_increments.py", "_MEDIA"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("whatsapp-importer/wa_increments.py", "Merger.__init__.stats"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("whatsapp-importer/wa_increments.py", "Merger._chat"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("whatsapp-importer/wa_increments.py", "_MEDIA_KINDS"): "field, kind or command ids of this code's own data (not natural-language matching)",
    ("scripts/stack-init.py", "CIRCLES_COMPONENTS"): "the front desk's component names, each its own key directory (compose service names)",
    ("scripts/experimental.py", "FRONT_DESK"): "the front desk's services in the order they start (compose service names)",
    ("scripts/stack-init.py", "CIRCLES_READERS"): "the front desk's component names that keep a mark (compose service names)",
    ("scripts/stack-init.py", "CIRCLES_BEARERS"): "file-system names: one bearer file per client and server pair (compose service names)",
    ("frontdesk/gate.py", "Gate.signed_heads"): "the signers' component names and the head directories they write (circles design §4)",
    ("frontdesk/gate.py", "ERRORS"): "the gate API's error codes and their HTTP statuses (frontdesk/PROTOCOL.md)",
    ("frontdesk/gate.py", "ROUTES"): "the gate API's routes, their access and handlers: the router (frontdesk/PROTOCOL.md §12)",
    ("frontdesk/proto.py", "BIND_FIELDS"): "field names of the bound answer object (frontdesk/PROTOCOL.md §12)",
    ("frontdesk/proto.py", "PAGE_KEYS"): "a wire format's field names: the decision page leaf (PROTOCOL.md §3)",
    ("frontdesk/release_world.py", "World.commit_in_batch.to"): "a wire format's field names: an invented decision's recipient",
    ("frontdesk/core_fold.py", "_release.w"): "a wire format's field names: the policy.widen body",
    ("frontdesk/core_ops.py", "CONTENT_FIELDS"): "a wire format's field names: the body fields that name a content row",
    ("stack/public/asker/lib.js", "BIND_FIELDS"): "field names of the bound answer object (frontdesk/PROTOCOL.md §12)",
    ("stack/public/asker/lib.js", "GENESIS_COMMITTED"): "field names of the committed genesis (frontdesk/PROTOCOL.md §4), checked against proto.genesis_committed",
    ("stack/public/asker/lib.js", "RECORD_COMMITTED"): "field names of a committed chain record (frontdesk/PROTOCOL.md §4), checked against chains.committed",
    ("stack/public/asker/lib.js", "PAGE_KEYS"): "field names of a decision.page leaf (frontdesk/PROTOCOL.md §3, proto.PAGE_KEYS)",
    ("stack/public/asker/app.js", "PANELS"): "the page's own element ids",
    ("stack/public/asker/words.js", "WORDS"): "interface text shown to the user (i18n output): the asker page's words",
}

# Fixtures and expected values of the test suites are inputs, not matchers.
TEST_PARTS = ("tests/", "test/", "/tests/", "/test/")
SKIP_PARTS = ("node_modules/", "/vendor/", "vendor/")

def char_table(s: str) -> list[str]:
    """The characters of `s` when it is a character table (see the module docstring), else []."""
    if len(s) < MIN_TABLE_LETTERS or any(c.isspace() for c in s) or len(set(s)) != len(s):
        return []
    if sum(c.isalpha() for c in s) < MIN_TABLE_LETTERS:
        return []
    ascending = sum(a < b for a, b in zip(s, s[1:]))
    if any(c.isdigit() for c in s) and ascending >= 0.8 * (len(s) - 1):
        return []  # an encoding's digits
    return list(s)


@dataclass
class Finding:
    path: str
    line: int
    symbol: str
    kind: str
    words: list[str]

    def __str__(self) -> str:
        sample = ", ".join(repr(w) for w in self.words[:6]) + (", …" if len(self.words) > 6 else "")
        unit = "characters" if self.kind == "character table" else "words"
        return f"{self.path}:{self.line}: {self.kind} `{self.symbol}` holds {len(self.words)} {unit}: {sample}"


# ── regular expressions ──────────────────────────────────────────────────────────────────────────
try:
    import re._parser as _sre_parse  # Python 3.11+
    import re._constants as _sre_c
except ImportError:  # pragma: no cover - Python 3.10
    import sre_parse as _sre_parse  # type: ignore[no-redef]
    import sre_constants as _sre_c  # type: ignore[no-redef]


def _leading_word(items) -> str:
    """The literal text an alternative starts with (letters only, in order)."""
    out = []
    for op, av in items:
        if op is _sre_c.LITERAL:
            ch = chr(av)
            if not (ch.isalpha() or ch in "-'’ "):
                break
            out.append(ch)
        elif op is _sre_c.AT:
            continue
        elif op is _sre_c.SUBPATTERN and not out:
            inner = _leading_word(av[-1])
            if not inner:
                break
            out.append(inner)
            break
        else:
            break
    return "".join(out).strip()


def regex_words(pattern: str) -> list[str]:
    """Word-like literal alternatives of every alternation in `pattern` (empty if not a regex)."""
    if "|" not in pattern:
        return []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = _sre_parse.parse(pattern)
    except Exception:  # noqa: BLE001 - not a Python-compatible pattern: split the top level
        return [w for w in (p.strip("()^$\\b?:") for p in pattern.split("|")) if wordlike(w) and len(w) >= 2]
    words: list[str] = []

    def walk(items):
        for op, av in items:
            if op is _sre_c.BRANCH:
                for alt in av[1]:
                    w = _leading_word(alt)
                    if len(w) >= 2 and wordlike(w, caps=True):
                        words.append(w)
                    walk(alt)
            elif op is _sre_c.SUBPATTERN:
                walk(av[-1])
            elif op in (_sre_c.MAX_REPEAT, _sre_c.MIN_REPEAT, getattr(_sre_c, "POSSESSIVE_REPEAT", None)):
                walk(av[-1])
            elif op in (_sre_c.ASSERT, _sre_c.ASSERT_NOT):
                walk(av[-1])
    walk(tree)
    return words


# ── Python ───────────────────────────────────────────────────────────────────────────────────────
# Calls a literal collection may be handed to and still be a table of words: building a set, a
# sorted tuple, an alternation joined from words, a prefix or suffix test. A collection handed to
# any other call is an argument list (argv, a payload), not a table.
_PY_CONSUMERS = {"set", "frozenset", "tuple", "list", "sorted", "dict", "join", "startswith", "endswith",
                 "any", "all", "fromkeys", "enumerate", "zip"}
_PY_RE_FUNCS = {"compile", "search", "match", "fullmatch", "sub", "subn", "split", "findall", "finditer"}
_PY_RE_MODULES = {"re", "regex"}


def _is_split_literal(node) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "split"
            and isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str))


def _py_const(node) -> bool:
    """A constant, or a collection of nothing but constants (any depth)."""
    if isinstance(node, ast.Constant) or _is_split_literal(node):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_py_const(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(k is not None and _py_const(k) and _py_const(v) for k, v in zip(node.keys, node.values))
    if isinstance(node, ast.UnaryOp):
        return _py_const(node.operand)
    return False


def _py_strings(node) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.append(node.value)
    elif _is_split_literal(node):
        sep = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
        out.extend(node.func.value.value.split(sep))
    elif isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        for e in node.elts:
            out.extend(_py_strings(e))
    elif isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values):
            out.extend(_py_strings(k))
            out.extend(_py_strings(v))
    return out


def _callee(call: ast.Call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _py_is_table(node) -> bool:
    """A literal collection of constants that is kept as data, not sent or spread into a call."""
    if not _py_const(node):
        return False
    parent = getattr(node, "_parent", None)
    if isinstance(parent, ast.keyword):
        return False
    if isinstance(parent, ast.Call) and node is not parent.func:
        return _callee(parent) in _PY_CONSUMERS
    if isinstance(parent, (ast.Return, ast.Yield, ast.Await)) and isinstance(node, ast.Dict):
        return False
    return True


def _re_call(node) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _PY_RE_FUNCS
            and isinstance(node.func.value, ast.Name) and node.func.value.id in _PY_RE_MODULES)


class _PyScan(ast.NodeVisitor):
    def __init__(self, path: str, js=None):
        self.js = js
        self.path = path
        self.scope: list[str] = []
        self.target: str | None = None
        self.findings: list[Finding] = []
        self._inside = 0

    def _symbol(self) -> str:
        return self.target or ".".join(self.scope) or "<module>"

    def _def(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _def

    def _assign(self, node, targets):
        names = [t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else None for t in targets]
        prev = self.target
        name = next((n for n in names if n), None)
        self.target = ".".join([*self.scope, name]) if name else None
        self.generic_visit(node)
        self.target = prev

    def visit_Assign(self, node):
        self._assign(node, node.targets)

    def visit_AnnAssign(self, node):
        self._assign(node, [node.target])

    def _collection(self, node, kind):
        if not self._inside and _py_is_table(node):
            words = [w.strip() for w in _py_strings(node) if wordlike(w)]
            if len(words) >= MIN_WORDS:
                self.findings.append(Finding(self.path, node.lineno, self._symbol(), kind, words))
            self._inside += 1
            self.generic_visit(node)
            self._inside -= 1
            return
        self.generic_visit(node)

    def visit_Set(self, node):
        self._collection(node, "set")

    def visit_List(self, node):
        self._collection(node, "list")

    def visit_Tuple(self, node):
        self._collection(node, "tuple")

    def visit_Dict(self, node):
        self._collection(node, "dict")

    def _regex(self, node: ast.Constant):
        words = regex_words(node.value)
        if len(words) >= MIN_WORDS:
            self.findings.append(Finding(self.path, node.lineno, self._symbol(), "regex", words))

    def visit_Call(self, node):
        if _is_split_literal(node):
            self._collection(node, "split string")
            return
        self.generic_visit(node)

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Constant):
            return  # a docstring
        self.generic_visit(node)

    def visit_JoinedStr(self, node):
        """An f-string used as a pattern (rf"(?:hi|hey|hello)\\s+({NAME})"): its constant parts, with
        each substitution standing in as one opaque group."""
        parent = getattr(node, "_parent", None)
        if isinstance(parent, ast.Call) and not _re_call(parent):
            return  # a message being built
        text = "".join(v.value if isinstance(v, ast.Constant) else "(?:x)" for v in node.values)
        if "|" in text:
            self._regex(ast.Constant(text, lineno=node.lineno))

    def visit_Constant(self, node):
        if isinstance(node.value, str) and char_table(node.value):
            self.findings.append(Finding(self.path, node.lineno, self._symbol(), "character table", char_table(node.value)))
            return
        if not isinstance(node.value, str) or "|" not in node.value and "function" not in node.value:
            return
        parent = getattr(node, "_parent", None)
        if isinstance(parent, ast.Call) and not _re_call(parent) and _callee(parent) not in _PY_CONSUMERS:
            return  # a message, a usage line, a format: printed, not matched
        if isinstance(parent, ast.Attribute) and parent.attr == "join":
            return  # the separator of "|".join(...): the joined collection is checked itself
        if node.value.lstrip().startswith("|"):
            return  # a Markdown table row
        if self.js is not None and len(node.value) > 40 and ("function" in node.value or "=>" in node.value):
            js_tree = self.js.parse(node.value.encode("utf-8"))
            if not js_tree.root_node.has_error:
                for f in scan_js(self.path, node.value, self.js):
                    self.findings.append(Finding(self.path, node.lineno + f.line - 1, self._symbol(), "embedded " + f.kind, f.words))
                return
        self._regex(node)


def scan_python(path: str, text: str, js=None) -> list[Finding]:
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError:
        return []
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            child._parent = parent  # type: ignore[attr-defined]
    s = _PyScan(path, js)
    s.visit(tree)
    return s.findings


# ── JavaScript ───────────────────────────────────────────────────────────────────────────────────
@functools.cache
def _js_parser():
    try:
        import tree_sitter
        import tree_sitter_javascript
    except ImportError:
        return None
    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_javascript.language()))


def _text(node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _js_menu(node, src: bytes) -> str | None:
    """The text of `menu('A', 'B')` (setup/src/paths.js: a menu path, interface text) with literal items, else None."""
    if node.type != "call_expression":
        return None
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is None or args is None or _text(fn, src) != "menu":
        return None
    items = [c for c in args.named_children if c.type != "comment"]
    if not items or any(c.type != "string" for c in items):
        return None
    return " \u25B8 ".join(_text(c, src)[1:-1] for c in items)


def _js_string(node, src: bytes) -> str | None:
    if node.type == "string":
        return _text(node, src)[1:-1]
    m = _js_menu(node, src)
    if m is not None:
        return m
    if node.type == "template_string":
        # literal text, or text around menu paths: `Open ${menu('Settings', 'Secrets')}.`
        out = _text(node, src)[1:-1]
        for c in node.children:
            if c.type == "template_substitution":
                inner = [k for k in c.named_children if k.type != "comment"]
                m = _js_menu(inner[0], src) if len(inner) == 1 else None
                if m is None:
                    return None
                out = out.replace(_text(c, src), m, 1)
        return out
    return None


def _js_split_literal(node, src) -> bool:
    if node.type != "call_expression":
        return False
    fn = node.child_by_field_name("function")
    if fn is None or fn.type != "member_expression":
        return False
    prop, obj = fn.child_by_field_name("property"), fn.child_by_field_name("object")
    return prop is not None and _text(prop, src) == "split" and obj is not None and _js_string(obj, src) is not None


def _js_const(node, src) -> bool:
    if node.type in ("string", "number", "true", "false", "null", "regex") or _js_split_literal(node, src):
        return True
    if node.type == "template_string":
        return _js_string(node, src) is not None
    if node.type == "unary_expression":
        return all(_js_const(c, src) for c in node.named_children)
    if node.type in ("array", "object"):
        kids = [c for c in node.named_children if c.type != "comment"]
        return all(_js_const(c, src) for c in kids)
    if node.type == "pair":
        v = node.child_by_field_name("value")
        return v is not None and _js_const(v, src)
    return False


def _js_strings(node, src) -> list[str]:
    out: list[str] = []
    s = _js_string(node, src)
    if s is not None:
        out.append(s)
    elif node.type == "array":
        for c in node.named_children:
            out.extend(_js_strings(c, src))
    elif node.type == "object":
        for c in node.named_children:
            if c.type != "pair":
                continue
            k, v = c.child_by_field_name("key"), c.child_by_field_name("value")
            if k is not None:
                ks = _js_string(k, src)
                out.append(ks if ks is not None else _text(k, src))
            if v is not None:
                out.extend(_js_strings(v, src))
    elif _js_split_literal(node, src):
        obj = node.child_by_field_name("function").child_by_field_name("object")
        out.extend(_js_string(obj, src).split())
    return out


def _js_is_table(node, src) -> bool:
    if not _js_const(node, src):
        return False
    parent = node.parent
    if parent is not None and parent.type == "arguments":
        call = parent.parent
        return call is not None and call.type == "new_expression"
    if parent is not None and parent.type == "return_statement" and node.type == "object":
        return False
    if parent is not None and parent.type == "arrow_function" and node.type == "object":
        return False
    return True


def _js_symbol(node, src) -> str:
    names = []
    n = node.parent
    while n is not None:
        if n.type == "variable_declarator":
            nm = n.child_by_field_name("name")
            if nm is not None and nm.type == "identifier":
                names.append(_text(nm, src))
                break
        if n.type in ("function_declaration", "method_definition", "class_declaration", "generator_function_declaration"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                names.append(_text(nm, src))
                break
        if n.type == "pair":
            k = n.child_by_field_name("key")
            if k is not None:
                names.append(_text(k, src).strip("'\""))
        if n.type == "assignment_expression":
            left = n.child_by_field_name("left")
            if left is not None:
                names.append(_text(left, src))
                break
        n = n.parent
    return ".".join(reversed(names)) or "<module>"


def _js_new_regexp(node, src) -> str | None:
    """The pattern string of `new RegExp("…")` / `RegExp("…")`."""
    if node.type not in ("new_expression", "call_expression"):
        return None
    fn = node.child_by_field_name("constructor") or node.child_by_field_name("function")
    if fn is None or _text(fn, src) != "RegExp":
        return None
    args = node.child_by_field_name("arguments")
    first = args.named_children[0] if args is not None and args.named_children else None
    return _js_string(first, src) if first is not None else None


def scan_js(path: str, text: str, parser) -> list[Finding]:
    src = text.encode("utf-8")
    tree = parser.parse(src)
    findings: list[Finding] = []

    def regex(node, pattern):
        words = regex_words(pattern)
        if len(words) >= MIN_WORDS:
            findings.append(Finding(path, node.start_point[0] + 1, _js_symbol(node, src), "regex", words))

    def visit(node, inside: bool):
        kind = {"array": "array", "object": "object"}.get(node.type)
        if _js_split_literal(node, src):
            kind = "split string"
        table = bool(kind) and not inside and _js_is_table(node, src)
        if table:
            words = [w.strip() for w in _js_strings(node, src) if wordlike(w)]
            if len(words) >= MIN_WORDS:
                findings.append(Finding(path, node.start_point[0] + 1, _js_symbol(node, src), kind, words))
        literal = _js_string(node, src)
        if literal is not None and char_table(literal):
            findings.append(Finding(path, node.start_point[0] + 1, _js_symbol(node, src), "character table", char_table(literal)))
        if node.type == "regex":
            pat = node.child_by_field_name("pattern")
            if pat is not None:
                regex(node, _text(pat, src))
        pattern = _js_new_regexp(node, src)
        if pattern is not None:
            regex(node, pattern)
        for c in node.children:
            visit(c, inside or table)
    visit(tree.root_node, False)
    return findings


# ── connector definitions ────────────────────────────────────────────────────────────────────────
@functools.cache
def _identifier_keys() -> frozenset[str]:
    """The property names connectors/schema.json marks `x-identifiers`: lists of hosts, scopes or collection
    ids, which are names a protocol defines and not words. Read from the schema, not written out here."""
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, sub in (node.get("properties") or {}).items():
                if isinstance(sub, dict) and sub.get("x-identifiers"):
                    found.add(key)
            for sub in node.values():
                walk(sub)
        elif isinstance(node, list):
            for sub in node:
                walk(sub)

    walk(json.loads((ROOT / "connectors" / "schema.json").read_text(encoding="utf-8")))
    return frozenset(found)


def is_definition(path: str) -> bool:
    return path.startswith("connectors/") and path.endswith("/connector.json")


def scan_definition(path: str, text: str) -> list[Finding]:
    """Any JSON array in a connector definition that holds MIN_WORDS word-like strings, except the arrays the
    schema marks as identifiers. Templates are prose and are not checked here, only arrays."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    skip = _identifier_keys()
    out: list[Finding] = []

    def walk(node, where: str, key: str) -> None:
        if isinstance(node, list):
            words = [x for x in node if isinstance(x, str) and wordlike(x)]
            if key not in skip and len(words) >= MIN_WORDS:
                out.append(Finding(path, 1, where, "word list", words))
            for i, item in enumerate(node):
                walk(item, f"{where}[{i}]", key)
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{where}.{k}" if where else k, k)

    walk(data, "", "")
    return out


# ── the tree ─────────────────────────────────────────────────────────────────────────────────────
def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [p for p in out.decode().split("\0") if p]


def is_test(path: str) -> bool:
    name = os.path.basename(path)
    return (path.startswith(TEST_PARTS) or any(p in path for p in TEST_PARTS[2:])
            or name.startswith("test_") or name.endswith(("_test.py", ".test.js", ".test.mjs", ".spec.js", ".spec.mjs")))


def scan(paths: list[str]) -> list[Finding]:
    js = _js_parser()
    if js is None:
        raise SystemExit("check_vocabularies: tree-sitter-javascript is not installed (requirements-dev.txt)")
    findings: list[Finding] = []
    for rel in paths:
        if is_test(rel) or any(p in rel for p in SKIP_PARTS):
            continue
        full = ROOT / rel
        if is_definition(rel) and not full.is_symlink():
            findings += scan_definition(rel, full.read_text(encoding="utf-8", errors="replace"))
            continue
        if full.is_symlink():
            continue  # a link to a tracked file inside the tree: the file is scanned at its own path
        if rel.endswith(".py"):
            findings += scan_python(rel, full.read_text(encoding="utf-8", errors="replace"), js)
        elif rel.endswith((".js", ".mjs", ".cjs")):
            findings += scan_js(rel, full.read_text(encoding="utf-8", errors="replace"), js)
    return findings


def main(argv: list[str]) -> int:
    global ROOT
    if "--root" in argv:
        i = argv.index("--root")
        ROOT = Path(argv[i + 1]).resolve()
        argv = argv[:i] + argv[i + 2:]
    show_all = "--all" in argv
    files = [a for a in argv if not a.startswith("--")] or tracked_files()
    findings = scan(files)
    bad = [f for f in findings if (f.path, f.symbol) not in ALLOWED]
    used = {(f.path, f.symbol) for f in findings}
    for f in findings:
        if show_all and (f.path, f.symbol) in ALLOWED:
            print(f"allowed: {f}  ({ALLOWED[(f.path, f.symbol)]})")
    for f in bad:
        print(f)
    stale = [k for k in ALLOWED if k not in used] if not argv or show_all and len(argv) == 1 else []
    for k in stale:
        print(f"{k[0]}: `{k[1]}` is allowed but holds no vocabulary any more: drop it from ALLOWED")
    if bad or stale:
        print(f"\n{len(bad)} vocabularies found. A hand-written list of words is never the answer: "
              "see docs/NO_VOCABULARIES.md for what replaces one.", file=sys.stderr)
        return 1
    print(f"vocabularies: none ({len(findings)} allowed collections)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
