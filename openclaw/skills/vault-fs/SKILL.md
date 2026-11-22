---
name: vault-fs
description: "Read and organize the user's Obsidian vault files — list, read, write, append, move, mkdir — for tasks like 'summarize / reorganize / clean up / edit my <notes>'. All operations are confined to the vault."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] },
      },
  }
---

# vault-fs

The file-agent for the user's Obsidian vault. Use it to **read and reorganize**
their notes — e.g. "summarize my Travel Notes", "reorganize my Quotes into
folders", "rename this note", "merge these two notes".

Every path is **confined to the vault** (the script rejects anything that tries
to escape it), so you cannot touch your own config/state or the host — and you
shouldn't try. Operate only on the user's notes.

## Commands

```bash
python3 {baseDir}/vault.py list ["<subfolder>"]        # browse (dirs end with /)
python3 {baseDir}/vault.py read "<path>"                # print a note
python3 {baseDir}/vault.py search TERM [TERM …]         # full-text search (raw markdown)
python3 {baseDir}/vault.py write "<path>" --content "…" # create/overwrite a note
python3 {baseDir}/vault.py append "<path>" --content "…"# add to a note
python3 {baseDir}/vault.py move "<src>" "<dst>"         # rename / relocate
python3 {baseDir}/vault.py mkdir "<folder>"             # new folder
```

Paths are relative to the vault root (e.g. `"Travel Notes/Berlin.md"`). For long
content, pipe it on stdin instead of `--content`.

**`search`** is a case-insensitive, OR-matched full-text grep over every note
(Gmail, Telegram, WhatsApp, your own notes). A file matching MORE of the terms
ranks higher, so pass several related terms at once. Options: `--source Gmail`
(restrict to a subtree), `--max N` (files, default 20), `--per-file N` (snippet
lines, default 5). Use it to find the exact note containing a name/brand/place
when you already know a keyword — it catches literal strings that semantic
search (graphiti) and the entity graph miss.

```bash
python3 {baseDir}/vault.py search musterhof munich boots --max 8
python3 {baseDir}/vault.py search "Erika-Mustermann-Weg" --source Gmail
```

## Safety rules (follow these)

- **Read before you rewrite.** To change a note, `read` it first, then `write`
  the full new content.
- **No silent overwrites.** `write`/`move` refuse to clobber an existing file;
  they need `--force`. Before using `--force` on a note that has real content,
  **confirm with the user** what you're replacing.
- **Bold with safe, reversible organizing** (creating folders, moving notes);
  **careful with destructive edits** (overwriting/merging) — confirm first.
- To *find* information across notes: use `search` for an exact keyword,
  name, brand, or place (literal full-text, catches what semantic search
  misses); use graphiti semantic search for fuzzy recall; use
  `read` when you already know the file and need its exact text.
- If a command prints a `⚠️ vault-fs …` line, relay it; don't pretend it worked.
