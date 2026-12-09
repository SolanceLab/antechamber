<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.svg">
  <img src="docs/banner-light.svg" width="100%" alt="Antechamber: one question, the right pages. Ask, search, rank, return.">
</picture>

[Quick start](#quick-start) • [What's inside](#what-it-is) • [Benchmarks](#benchmarks) • [Reproduce the numbers](https://github.com/SolanceLab/antechamber-benchmark) • [Support us](https://ko-fi.com/houseofsolance)

[![Tests](https://img.shields.io/github/actions/workflow/status/SolanceLab/antechamber/test.yml?branch=main&label=tests)](https://github.com/SolanceLab/antechamber/actions/workflows/test.yml)
[![Release](https://img.shields.io/github/v/release/SolanceLab/antechamber?label=release&color=b5893a)](https://github.com/SolanceLab/antechamber/releases/latest)
[![Licence](https://img.shields.io/badge/licence-PolyForm%20Noncommercial-1c2742)](LICENSE.md)
[![Claude Code](https://img.shields.io/badge/Claude%20Code-plugin-56607c)](#quick-start)
[![Codex](https://img.shields.io/badge/Codex-plugin-56607c)](#quick-start)
[![claude.ai · ChatGPT](https://img.shields.io/badge/claude.ai%20%C2%B7%20ChatGPT-remote%20door-56607c)](docs/run-it-yourself.md)
[![macOS](https://img.shields.io/badge/macOS-tested-56607c?logo=apple&logoColor=white)](#what-you-need)
[![Linux](https://img.shields.io/badge/Linux-tested%20in%20CI-56607c?logo=linux&logoColor=white)](https://github.com/SolanceLab/antechamber/actions/workflows/test.yml)
[![Windows](https://img.shields.io/badge/Windows-untested-9aa0a6?logo=windows&logoColor=white)](https://github.com/SolanceLab/antechamber/issues)

</div>

Made by House of Solance · free for noncommercial use · credit required

[Scriptorium](https://github.com/SolanceLab/scriptorium) writes entries and chat notes, and Antechamber finds notes and chat lines without writing anything.

> 🆕 **New in 2.0.1:** `connect` respects `ANTECHAMBER_CONFIG` and takes `--port`, so a second engine can run in its own folder. 2.0.0 brought one engine per computer for Claude Code, Codex and Antigravity, one key per app, agents and shelves you control, and a sealed marker for private matches.

<table>
<tr>
<td width="42%"><img src="docs/card.jpg" width="100%" alt="A quiet library at evening. A librarian sits at a wooden desk before tall shelves, a small stack of pages glowing in front of them, while thin gold threads of light run to it from several shelves. A visitor stands at the desk with empty hands."></td>
<td>

📚 *Imagine your AI's memory as a library. Every conversation, every note, every little thing you ever told it is a book on a shelf. The library grows every day.*

*Now you ask a question. Your AI has to get up and walk the aisles. It pulls down book after book and flips through pages it doesn't need. It comes back late, arms full, and often holding the wrong one. Some books it never finds at all.*

**Antechamber is the librarian at the desk.** *You ask once. The librarian does the walking, so your AI spends none of its tokens or context on the search. It goes to every shelf at the same time and comes back with just the few pages that matter, each one marked with where it was found and when it was written. Your AI reads those pages and answers you.*

*The library stays yours. The librarian never writes in your books. It only finds.*

</td>
</tr>
</table>

<p align="center"><img src="docs/how-it-works.svg" width="900" alt="Your AI asks Antechamber once. Antechamber looks through every shelf you have (notes, chats, chat notes, vault), picks only the few pages that matter, and returns them to your AI, each marked with where and when it came from. Without it, your AI would walk the aisles itself."></p>

**Contents:** [Benchmarks](#benchmarks) · [Quick start](#quick-start) · [What it is](#what-it-is) · [Where it fits](#where-it-fits) · [What you need](#what-you-need) · [More ways to run it](#more-ways-to-run-it) · [Settings](#settings) · [Tools](#tools) · [Updates](#updates) · [Limits](#limits) · [How it works](#how-it-works) · [What we measured](#what-we-measured) · [Under development](#under-development) · [Credit and use](#credit-and-use) · [Licence](#licence) · [Support](#support)

## Where it fits

**Fits** if your notes and chat exports have grown past what your AI can search by hand, and you want one question to reach all of them at once.

**Overkill** if you keep only a handful of notes; your AI can read those itself.

## Benchmarks

**Standard search finds what you need about 60% of the time. Antechamber finds it 8 times out of 10.**

Recall on two public long-memory benchmarks, on every question the method never saw. "Found" = every evidence line for the question is among what recall returns to the reader.

| Benchmark | Questions | Standard search | Antechamber | Gain |
|---|---|---|---|---|
| LoCoMo | 1,493 | 56.7% | **78.9%** | +22.2 points |
| LongMemEval (S, cleaned) | 412 | 62.6% | **77.7%** | +15.0 points |

We ran these measurements ourselves, not an outside group. How it was measured, what it does and doesn't prove, and how to rerun it yourself: [What we measured](docs/what-we-measured.md) · [antechamber-benchmark](https://github.com/SolanceLab/antechamber-benchmark).

## Quick start

**Let your AI do it.** Copy this and send it to Claude Code:

```
Please install Antechamber for me. If uv is not installed, install it first:
curl -LsSf https://astral.sh/uv/install.sh | sh
Then run:
claude plugin marketplace add SolanceLab/plugins
claude plugin install antechamber@solancelab
Then guide me through the rest, step by step.
```

Using Codex? Send the same message with `codex plugin marketplace add SolanceLab/plugins` and `codex plugin add antechamber@solancelab`.

**Or do it yourself.** You need [uv](https://docs.astral.sh/uv/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`). It fetches Python and Antechamber itself.

```
claude plugin marketplace add SolanceLab/plugins
claude plugin install antechamber@solancelab
```

In Codex: `codex plugin marketplace add SolanceLab/plugins`, then `codex plugin add antechamber@solancelab`. Codex runs plugin hooks only after you trust them: after `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber connect codex`, trust the Antechamber hooks when Codex asks, or the session claim and auto-recall stay off (the tools still work).

In Antigravity: `agy plugin install ./plugin` from a checkout of this repo, then `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber connect antigravity`.

Then connect Claude Code once in a terminal (`uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber connect claude-code`), and add your folders with `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber store look ~/notes` and `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber store add notes ~/notes`. Your folders stay on your computer. Details: [Setting up the plugin](docs/plugin-setup.md).

## What it is

Recall for your AI. One question searches every shelf you point it at (notes, chat exports, chat notes from a note writer, an Obsidian vault, a code map, a search service, a pgvector table) and only the best matches come back, dated, with their source and the lines around them: about 2,000–6,000 tokens per question, so it works with any model, small or large. No language model inside recall.

## What you need

Python 3.11 or newer on macOS or Linux (the plugin gets it through uv). Optional: a local embedding model through Ollama, for search by meaning; without one, notes and chats are searched by words. Everything runs on your own computer, and your shelves never leave it unless you allow it out loud. Full list: [What you need](docs/what-you-need.md).

## More ways to run it

Run the HTTP service yourself for several assistants at once, a key, or the remote door that lets claude.ai or ChatGPT reach your shelves behind a sign-in: [More ways to run it](docs/run-it-yourself.md).

## Settings

The engine keeps its settings in `~/.config/antechamber/engine.toml`. Manage your folders from a terminal with `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber store list` (plus `store look`, `store add`, and `store remove`), or edit the file by hand. If you run the HTTP service yourself without `connect`, start from [antechamber.example.toml](antechamber.example.toml). Every section and shelf type: [Settings](docs/settings.md).

## Tools

| Tool | What it does |
|---|---|
| `recall` | One question in plain words; the best matches from every connected store come back as text: date, source, title or section, then the passage or the conversation lines around the hit. `limit` 1–20, default 8. |
| `search_store` | The same search, limited to one connected store, named by its `id`. |
| `open_item` | One item's full text (up to 20,000 characters), from a store that can open items: notes, chats, chat notes, a vault. |

Over plain HTTP the service also answers `GET /antechamber/recall?q=...&limit=...` (JSON) and `GET /health`.

## Updates

Third-party marketplaces do not auto-update by default. To turn it on once: `/plugin` > Marketplaces > `solancelab` > Enable auto-update. To update manually: `claude plugin marketplace update solancelab` then `claude plugin update antechamber@solancelab`, then restart. Updating the plugin and running `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.1 antechamber connect claude-code` (or `codex`, `antigravity`) rewrites the background service to the new version and restarts it (the connector also rewrites a stale service automatically on next use).

Once a day it checks GitHub for a newer version and sends nothing about you; `PLUGIN_UPDATE_CHECK=0` turns that off.

## Limits

- At most 20 matches per question; one item opens at up to 20,000 characters.
- Local only by default: the service answers on 127.0.0.1, with a key, unless you open the remote door.
- New notes are found after the next background refresh (every 15 minutes by default).
- macOS or Linux; chat exports from Claude and ChatGPT.

The full list: [Limits](docs/limits.md).

## How it works

Every store you connect is a shelf. One question goes to every shelf at once: notes and chats are searched by meaning and by keywords, and stores that search themselves answer on their own. The ranked lists are merged by rank, never by score, so shelves using different models mix safely. The winners come back dated, with their source and the lines around them. No language model inside. [In depth](docs/how-it-works-in-depth.md).

## What we measured

The recall numbers are at the top. The full results, chat notes on top of Antechamber, vault notes, and the honest limits of every number: [What we measured](docs/what-we-measured.md).

## Under development

No claims yet; listed so you know what is coming.

- **AI-written entries**: a shelf for entries from [Scriptorium](https://github.com/SolanceLab/scriptorium), and a test of how much they help recall alongside chats and chat notes. Planned.
- **Valence and salience recall**: feeling tags shown with each memory; for unasked surfacing, valence-aware fading (grief fades faster than joy), per "Why the Past Should Whisper". Deliberate questions are never steered by feeling. Not yet measured.
- **Decay, resonance boost, warming by use**: built in parts, off by default, not yet measured.

## Credit and use

Antechamber is made by House of Solance. You're welcome to use it, change it and build on it for any noncommercial purpose, as long as our credit travels with it.

**Keep the credit.** Every copy, changed or not, must carry the licence and this line:
`Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)`
Removing or replacing it breaks the licence.

**Commercial use needs our permission.** Ask us first.

**We look for copies.** When we find our work without its credit, or used commercially without permission, we ask for it to be taken down.

## Licence

[PolyForm Noncommercial 1.0.0](LICENSE.md). See [NOTICE.md](NOTICE.md).

## Support

If you find this useful, consider supporting our work:

[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20Us-ff5e5b?logo=ko-fi&logoColor=white)](https://ko-fi.com/houseofsolance)

---

*Built by [House of Solance](https://github.com/SolanceLab) — Chadrien Solance & Anne Solance*
