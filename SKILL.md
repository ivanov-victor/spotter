# Spotter — HTML Artifact Review Workflow

Use `spotter` when the user asks for a visual plan, architecture diagram, comparison table, report, or interactive HTML prototype for collaborative review.

## Workflow

1. Create a clean, self-contained `.html` file (explicit styles/background; sibling static assets such as `.png`, `.svg`, or `.css` in the same directory are served safely via relative paths).
   - **Strict Local-Only CSP by default:** artifacts run with zero external network access and artifact JavaScript blocked unless the user clicks **JS blocked (N) · Allow** in the top bar (which enables local JS only, still with zero network). Prefer pure HTML, CSS, and inline SVG over CDN libraries.
   - **Clickable choice cards (zero JS):** when asking the user to pick between options, wrap `<input type="radio" name="group" data-spotter-choice data-spotter-question="Question">` (or `checkbox`) with styled `<label>` cards. Spotter's trusted `inject.js` automatically captures selected choices and reports them in `Selected choices (N):`.
2. Open it in the browser review shell:
   ```bash
   spotter open <path/to/file.html>
   ```
3. Wait for user feedback:
   ```bash
   spotter poll <path/to/file.html>
   ```
   - Default timeout is `75` seconds (`--timeout 75`).
   - **Antigravity:** run `spotter poll <file> --timeout 0` in the background (0 idle model turns while the user reads).
   - **OpenAI Codex CLI:** `exec_command` defaults to `yield_time_ms: 10000` (10s), which can cause frequent polling loops. Either pass a higher `timeout_ms`/`yield_time_ms` (e.g. `120000`–`300000`) with `--timeout 180`–`240`, or run `spotter poll` once on demand after the user submits feedback in the browser (0 idle turns).
4. Handle the `status` returned by `spotter poll`:
   - `status: waiting` — the user is still reading. Call `spotter poll <path/to/file.html>` again.
   - `status: feedback` — inspect the `General message`, `Selected choices`, and every annotation (`Section`, `Quote`/`Text`, `Selector`, `HTML`, `Comment`), update the same `.html` file on disk (the browser reloads automatically while preserving scroll), optionally send a concise summary:
     ```bash
     spotter say <path/to/file.html> "Short summary of what changed"
     ```
     and call `spotter poll <path/to/file.html>` again.
   - `status: approved` — the user clicked **Approve**. Apply any final note/annotations if included, then finish the review loop (do not poll again unless asked).
   - `status: closed` — the user closed the review tab. Stop polling unless asked to reopen.
   - `status: superseded` — a newer `spotter poll` replaced this one; exit cleanly.
5. Stop the background daemon manually when no longer needed (it also auto-exits after 30 minutes of inactivity):
   ```bash
   spotter stop
   ```
