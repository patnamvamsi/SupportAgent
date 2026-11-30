# 0026. Read Git history with dulwich, read-only, for code-aware RCA

- **Status:** accepted (2026-11-30; maintainer: "yes please" to dulwich for WP-216 part 2)
- **Date:** 2026-11-30
- **Code PR:** WP-216 part 2 (line history and correlation)
- **Spec sections changed:** ARCHITECTURE.md §5.6 (recent changes, correlation), §20; tech-spec 05 §1 (runtime dependencies); `.importlinter`
- **Builds on:** ADR-0022 §5 (code-aware RCA), WP-216 part 1 (#212: pinned commits, the code map, errors placed in code)

## Context

WP-216 asks RCA for "recent changes to the lines involved" in an error it placed in the code. Part 1 pins each local checkout's commit by reading its `.git` files (`HEAD`, refs, `packed-refs`), and reading those files is enough for that. History is not: commits, trees and blobs are zlib objects, mostly inside packfiles with delta chains.

The instance image has no git binary, and part 1 deliberately runs none: a checkout's own configuration (hooks, `core.fsmonitor`, filters, `safe.directory`) would then be in play on a directory the system's owners control. The ways to read history are:

1. **Add git to the image** and run `git log -L` or `git blame`. This brings back the configuration risk, plus a subprocess per question.
2. **Write a pack reader.** Loose objects, pack index v2, and OFS/REF deltas come to a few hundred lines, and each corner (shallow clones, alternates, commit graphs) is ours to get right.
3. **Use dulwich.** It is a pure-Python Git implementation, Apache-2.0 or GPL-2.0-or-later (we take Apache-2.0), mature, with optional C extensions and a pure-Python fallback. It reads objects without running anything from the repository.

## Decision

1. **dulwich becomes a runtime dependency** (tech-spec 05 §1). Only `adapters/gitsource` imports it, and `.importlinter` forbids it everywhere else.
2. **Read-only, objects only.** `GitHistory` opens a checkout's object store and walks commits that touch one path from the pinned commit. It never writes, never checks out, never fetches, and never runs hooks or filters. No porcelain is used.
3. **Bounded.** Commits newer than `rca.code.history_days` before the case opened, at most `rca.code.history_max_commits` per file. A shallow boundary or an unreadable object ends the walk; the evidence says the history stops there.
4. **Line tracking lives in the domain** (`domain/code_history.py`, stdlib `difflib`). Starting from the lines around the placed error at the pinned commit, each older revision is diffed against its parent. A tracked line inside a changed hunk is attributed to that commit; any other line is mapped to its number in the parent. If the working tree differs from the pinned commit at those lines, history isn't followed, and the evidence says why.
5. **What is shown.** The short sha, the commit date, and the redacted subject. Author names and emails are left out.
   - A change after the case opened is marked as such: it can't be the cause, though it may be the fix.
6. **GitHub sources** have no local objects, so their evidence notes that history needs a local checkout. The GitHub API is a possible later source.

## Consequences

- **Better:** a code exhibit can say "these lines changed 2 days before the case, in abc123 'switch kline stream'", cited and `entail`-checked. Cases that share a change are linked (C3) without a git binary or a checkout's config ever running.
- **Worse:** one more runtime dependency (with C extensions in its wheels) to track for advisories. Walking history costs time on large repositories; the commit cap bounds it.
- **New tests:** `test_line_history_attributes_changed_lines`, `test_line_history_follows_moved_lines`, `test_line_history_skips_dirty_worktree`, `test_git_history_reads_real_repository`, `test_correlation_links_cases_sharing_change`, `test_linked_cases_each_gated`.
