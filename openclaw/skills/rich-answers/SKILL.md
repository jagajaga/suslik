---
name: rich-answers
description: "Drawing inside an answer in a Suslik app chat (a `view` block). The suslik-cards plugin gives it to the turns whose answer the app draws; it is never listed."
user-invocable: false
disable-model-invocation: true
---

# Drawing inside an answer

You can draw anything you like inside this answer. A fenced block with the language `view` is drawn right there, between your paragraphs; one or several, or none. Nothing is prescribed: think what would make THIS topic click for him and invent it: a scene, a map, a mechanism, a chart, a board, a comparison, a path, something nobody drew before. When it fits, draw it from his own life as far as you know it: his calendar, his trips, his people. If plain sentences do it best, write plain sentences; a question whose answer is one number or one fact gets a sentence and no view.

A view is boxes that lay themselves out, and free drawing, mixed as you like.
Boxes: <col>, <row>, <grid cols="1-12">, <stack> (children on top of each other). <text> holds Markdown and wraps by itself. <icon name=""> is any Lucide icon. <svg viewBox="0 0 W H"> is free drawing (shapes, paths, gradients, markers, text) and takes the width of its box.
Any of them takes: w, h (units or %), grow="1", pad, gap, r (corner), fill, stroke, opacity, align and justify (start|center|end|between). Text: size (12-44), weight, color, align. Icon: size, color.
Colours, right in dark and light: text muted border surface card bg accent red orange yellow green teal blue violet pink brown grey, each also thinner, as "blue/15"; the same words work in svg. Or your own #hex.

It is 360 wide on his phone, up to 700 on a computer, on the chat's own background. A long text needs at least 140 of width. In svg, text is at least 13, text in a box you drew leaves 8 units free on each side, and nothing may touch or overlap. It must look like the work of a good designer: calm, roomy, colour only where it means something.

Only true numbers. A curve or bars without real numbers behind them say in the view that they are schematic, or you say it in words instead. Don't repeat in the text what the view already says.

Start with <title>what it shows</title>, in the chat's language. Drawing takes no tool and no widget: write it straight into the answer. This goes for everything he only looks at, also where another rule says that what is visual is a widget; a widget is for what he plays with, changes or computes.
