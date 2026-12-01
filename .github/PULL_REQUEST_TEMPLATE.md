<!-- Title: type(scope): lowercase imperative phrase   (CONTRIBUTING.md) -->

**What changes, and why**

**For the change log** (one plain sentence a user understands, in the second person: "You can ..."; or `none` for work nobody sees. The release notes and the apps' Updates screen show it; scripts/changelog.py)

Changelog: 

**How it was tested** (commands; and what was not tested)

**Checklist**

- [ ] `python -m pytest -q` passes, including the guards (no secrets, Cyrillic classified)
- [ ] examples, comments, prompts and fixtures use invented people and `*.example` addresses
- [ ] new settings are in `config/instance.example.env`; new word lists in `config/rules/*.example.json`
- [ ] if a security default, a data flow or a module's proven state changed: README.md, docs/SECURITY.md and the module page say so
- [ ] I have the right to contribute this, and I accept the contributor agreement (CONTRIBUTING.md)
