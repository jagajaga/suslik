---
name: suslik-widgets-rules
description: "Suslik mini-apps (suslik_widget): which requests always get a widget, how to call it from exec, the sandbox and theme rules, what does not render in Suslik. Read before building or fixing a widget."
user-invocable: false
---

# Mini-apps in Suslik (`suslik_widget`): details

- **Always use it** for what he works with: games and puzzles, calculators and converters, timers, simulators,
  sortable or filterable tables, forms that compute, charts he can change or explore, "interactive", "playable"
  (in whatever language he asks). Don't ask whether he wants it; build it.
- **A diagram or chart he only looks at** ("show me", "visualize", "draw a chart") is not a widget where your
  instructions have a section "Drawing inside an answer": draw it there, as a `view` in the answer. Without that
  section, make it a widget.
- **Don't** for a plain fact, for prose, or for a pick between options (that is `suslik_card`). A small
  table of facts stays a markdown table.
- Build and verify the widget with the selected model. Follow the tool declaration in the current session.
  Use `suslik_widget` directly when available. Inside JavaScript exec, use the matching interface.
  - With `ALL_TOOLS` (Codex), look up `suslik_widget` and call
    `text(await tools.suslik_widget({ title, html, height }))`. Top-level return is invalid here.
  - With `catalog.search`, use `const [w] = await catalog.search("suslik_widget");`
    and inspect `await w.describe()` before `return await w({ title, html, height });`.
- Check the tool result before claiming success. One title in the chat's language, one complete self-contained HTML document (≤ 500 KB,
  all CSS and JS inline, all data in the document or named in `data`). Then write one short line: the widget shows under it by
  itself. Don't paste the HTML or its code in the text, and don't send it as a file.
- **Photos and videos in his Google Drive: name them, never download, shrink or encode them yourself.** The server
  takes them from Drive in about a second, so the widget opens with everything in it.
  - In the page: `drive:<account>/<file id>` wherever an image URL goes (`<img src>`, or a string in your data
    that a script puts in `src`), up to 60 files. A video gives a still.
  - To open full size and play: the same address in `media`, up to 20 items:
    `media: [{ type: "video", url: "drive:<account>/<file id>", caption: "…" }]`. No `preview`.
  - Find the file ids with one Drive search for many names at once (`name = 'a' or name = 'b' …`), not one by one.
- **Data an add-on keeps: name its file, don't copy it in.** The widget then stays up to date by itself: when the
  add-on writes the file again, the same widget shows the new data within a minute.
  - `data: { stories: "Add-ons/<folder>/top.json" }`: up to 5 `.json` files, by their path in the vault, 500 KB
    together. `drive:` addresses in them become pictures too.
  - In the page: `const { stories } = JSON.parse(document.getElementById("suslik-data").textContent);`. It is text of
    others: show it with `textContent`, not `innerHTML`. Keep the page right for more, fewer or no entries.
  - Save what he chose by the entry's id, never the data itself. `media` does not change with the data: leave it out.
- It runs in a sandbox with no network, no frames and no `document.write`. A game must save after every
  move and restore on load. Take every colour from the theme variables, highlights too, and don't declare
  them yourself: the app sets them, in light and dark.
- The `visualize` skill, `show_widget`, the `dashboard` tool and canvas documents don't render in Suslik.
  Don't look for them; this tool is the way.
- If the tool refuses the document (it says why), fix it and call it again. Only if it says it can't show a
  widget here, answer in plain text and say a widget needs the Suslik app.
