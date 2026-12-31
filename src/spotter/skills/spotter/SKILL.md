---
name: spotter
description: >-
  Use `spotter` when the user asks for a visual plan, architecture
  diagram, comparison table, report, or interactive HTML prototype
  for collaborative review.
---
# Spotter — HTML Artifact Review Workflow

## Workflow

1. Create a clean, self-contained `.html` file (explicit styles/background; sibling static assets such as `.png`, `.svg`, or `.css` in the same directory are served safely via relative paths). Put stable, unique `id` (or `data-spotter-id`) attributes on major sections, cards, tables, and key paragraphs so history links and hover highlights survive text edits and block moves. For new temporary reports when the user did not specify a path, run `spotter path <name> --mkdir` to place it under `~/.spotter/reports/<project>/<name>/` outside Git.
   - **Strict Local-Only CSP by default:** artifacts run with zero external network access and artifact JavaScript blocked unless the user clicks **JS blocked (N) · Allow** in the top bar (which enables local JS with `fetch`/XHR/external resources blocked; link navigation remains enabled). Prefer pure HTML, CSS, and inline SVG over CDN libraries.
   - **Clickable choice cards (zero JS):** when asking the user to pick between options, wrap `<input type="radio" name="group" data-spotter-choice data-spotter-question="Question">` (or `checkbox`) with styled `<label>` cards.
     - **Never pre-check (`checked`)** choice cards by default — Spotter clears initial HTML `checked` defaults on `[data-spotter-choice]` and captures only explicit user clicks. Highlight an agent recommendation visually (e.g. a `Recommended` badge and brief rationale), never with `checked`.
     - Spotter's trusted `inject.js` keeps non-scoped selections as a draft during discussion (`Send to Agent` / `status: feedback`) and sends them in `Selected choices (N):` on `Approve` (`status: approved`, with the live count shown on the button).
     - **Iterative per-question commit (zero JS):** when the user should be able to confirm and act on one section at a time without ending the review loop, add `<button type="button" data-spotter-commit="group">` inside a `<form>` (matching `name="group"` in that form) or give its container a unique `data-spotter-commit-scope="group"` (or `id="group"`), or use bare `data-spotter-commit` inside `<form>`/`<fieldset>`/`[data-spotter-question]`/`<section>`. Spotter fails closed and shows an error toast if a button is unbound (never searches by `name` across the whole document). Selections in that scope stay local until the button is clicked, which sends only that group via `status: feedback` with replyable item IDs (`B1.1`, ...) while keeping `spotter poll` open.
     - **Multi-item checklists (`tracked-batch`):** give each candidate checkbox a short, stable, visible ID using the `I-` prefix for *Item* (e.g. `I-01`, `I-02`; never `B-`, which is reserved for Spotter batch IDs `B1`, `B1.1`) and report a clear per-ID outcome (addressed with evidence, deferred with reason, or rejected with reason).
2. Open it in the browser review shell:
   ```bash
   spotter open <path/to/file.html>
   ```
3. For a returning review, use `spotter reports --no-interactive` (add `--all` for other projects) to locate a saved report path and `spotter history <path/to/file.html>` to read prior discussion without consuming feedback. Historical approvals and choices are context only. If the daemon restarted, request fresh approval for any expired decision. Wait for user feedback:
   ```bash
   spotter poll <path/to/file.html>
   ```
   - Default timeout is `75` seconds (`--timeout 75`).
   - **Antigravity:** run `spotter poll <path/to/file.html> --timeout 0` in the background (0 idle turns while the user reads).
   - **OpenAI Codex CLI (recommended — 0 idle turns):** run `spotter open <path/to/file.html>` and stop without polling; ask the user to reply in chat (e.g., "ready" / "done") after submitting feedback or approving in the browser, then run `spotter poll <path/to/file.html> --timeout 5` once to fetch the queued batch immediately. (Continuous polling in Codex can wake frequently because `exec_command` defaults to `yield_time_ms = 10000`, `features.code_mode.default_exec_yield_time_ms` defaults to `30000`, and `background_terminal_max_timeout` defaults to `300000` ms in `~/.codex/config.toml`.)
4. Handle the `status` returned by `spotter poll`:
   - If feedback reports a revoked approval or changed artifact, preserve the comments and request fresh approval. Use only choices from a valid `approved` result.
   - `status: waiting` — the user is still reading. Call `spotter poll <path/to/file.html>` again.
   - `status: feedback` — inspect the `batch` / `batches` IDs (`B1`, `B2`), `General message`, and every item (`[B1.1]`, `[B1.2]`, ... with `Section`, `Quote`/`Text`, `Block ID`, `Selector`, `HTML`, `Comment`). Edit the `.html` file directly with your file-editing tools (the browser reloads automatically while preserving scroll): give any newly added section, table, or diagram a stable unique `id`, and check carefully so you do not insert duplicates. Reply to each item directly:
     ```bash
     spotter reply <path/to/file.html> --to B1.1 "Added the cost table" --changed budget-table
     spotter reply <path/to/file.html> --to B1.2 "Question?" --clarify
     ```
     Pass `--changed <block_id>` (repeatable, e.g. `budget-table` or `data-spotter-id:budget-table`; avoid an unquoted `#` in shell) whenever an edit creates or updates a specific block so the user can jump straight to it from the reply card. Use `spotter say <path/to/file.html> "Short status update"` only for progress messages — `say` and saving HTML do **not** close unanswered questions. Then call `spotter poll <path/to/file.html>` again.
   - `status: approved` — the user clicked **Approve**. Apply any final `Selected choices`, message, and annotations included, then finish the review loop (do not poll again unless asked).
   - `status: closed` — the user closed the review tab. Stop polling unless asked to reopen.
   - `status: superseded` — a newer `spotter poll` replaced this one; exit cleanly.
5. Stop the background daemon manually when no longer needed (it also auto-exits after 30 minutes of inactivity):
   ```bash
   spotter stop
   ```
