# Spotter — HTML Artifact Review Workflow

Use `spotter` when the user asks for a visual plan, architecture diagram, comparison table, report, or interactive HTML prototype for collaborative review.

## Workflow

1. Create a clean, self-contained `.html` file (with explicit styles/background; sibling static assets such as `.png`, `.svg`, or `.css` in the same directory are also served safely via relative paths).
2. Open it in the browser review shell:
   ```bash
   spotter open <path/to/file.html>
   ```
3. Wait for user feedback:
   ```bash
   spotter poll <path/to/file.html>
   ```
   - Default timeout is `75` seconds (`--timeout 75`). Use `--timeout 0` to wait indefinitely when running in a background-capable shell.
4. Handle the `status` returned by `spotter poll`:
   - `status: waiting` — the user is still reading. Call `spotter poll <path/to/file.html>` again.
   - `status: feedback` — inspect the `General message` and every annotation (`Section`, `Quote`/`Text`, `Selector`, `HTML`, `Comment`), update the same `.html` file on disk (the browser reloads automatically while preserving scroll), optionally send a concise summary:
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
