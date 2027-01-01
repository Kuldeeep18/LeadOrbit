# Merging & Contribution Rules (Winter of Code Social 2026)

This document is the single source of truth for all contribution, starring, issue-claiming, labeling, and merging rules across all four repositories under `Kuldeeep18`:

- **LeadOrbit** (`main`)
- **Smart-Link-Intelligence** (`dev`)
- **gitcompare** (`master`)
- **fullstack-audit-skill** (`main`)

---

## 1. Repository Starring & Stargazer Priority

- **LeadOrbit priority assignment rule:** Contributors who **have starred** the repository receive **priority assignment** and **quick merging** (they win waiting queues and can take priority over an active hold held by a non-stargazer who has not opened a linked PR yet). If a contributor who has not starred yet requests `/assign` on an unassigned open issue in LeadOrbit, send them a polite nudge (*"Kindly ⭐ star the repo for quick merging and priority assignment"*) and still assign the issue cleanly.
- **Other repositories & PR checks:** Contributors are expected to **star the repository** before assignment (on repos enforcing a hard star gate) or PR merging; if a contributor opens a PR without starring first, post a **gentle reminder comment** asking them to star the repository for quick merging.
- **Re-check after starring:** If a contributor stars the repository *after* seeing the reminder, their PR must be re-evaluated and **never permanently ignored**.
- **Verification note (API accuracy):** Always check live paginated stargazers via:
  ```bash
  gh api --paginate repos/Kuldeeep18/<repo>/stargazers --jq ".[].login"
  ```
  Compare usernames case-insensitively. Do **not** rely on cached endpoints or `users/<user>/starred/...`.

---

## 2. Issue-First Workflow & Claim Rules

- **Open or claim an issue first:** Every PR must reference a valid open issue (for example `Closes #<issue-number>` in the PR description).
- **How to claim:** Comment `/assign`, `/claim`, or a clear assignment request on an unassigned open issue (after starring the repo).
- **1 issue at a time (auto-switch on reassign):** A contributor may hold at most **1 open assigned issue** per repository at a time. If you request assignment (`/assign`, `/claim`, etc.) on another open **unassigned** issue while already assigned to one with **no open linked PR**, your earlier assignment is automatically **cancelled** and switched to the new issue. (If you already have an open linked PR for your current issue, keep finishing it first; general comments or requests on already-assigned issues do not cancel your current assignment.)
- **24-hour (1-day) hold limit:** If an assigned issue stays open for **24 hours** with no open linked PR from the assignee, the assignee is unassigned so another contributor can pick it up.
- **No hijacking:** Do not open a PR for an issue already assigned to someone else.

---

## 3. WOCS Pre-Merge Labeling Rule (Critical)

> **Labels MUST be added BEFORE the PR is merged.**
> The Winter of Code Social leaderboard reads a PR's labels **at the exact moment it is merged**. Adding labels after merging does **not** count and does **not** retroactively award points.

Every eligible WOCS PR must have **`wocs`** and **exactly one** lowercase level label:

| Exact Label | Difficulty | Points | Scope |
|---|---|---|---|
| `wocs` | Required | — | Identifies the PR as a Winter of Code Social 2026 contribution |
| `level 1` | Beginner | 2 pts | Docs, typo fixes, small fixes |
| `level 2` | Intermediate | 5 pts | Bug fixes, tests, small features |
| `level 3` | Advanced | 11 pts | Major features, refactors, architecture work |

**Strict naming rules:**
- Use **exact lowercase names with a single space**: `wocs`, `level 1`, `level 2`, `level 3`.
- **Do NOT use** variants like `WOCS`, `Wocs`, `LEVEL 1`, `level1`, `Level-2`, `L3`, or double spaces — they are **not** counted.
- **Do NOT add multiple level labels** on the same PR (only one of `level 1`, `level 2`, or `level 3`).
- **Match real scope:** Never inflate difficulty levels. If a repo also participates in another program, the PR still requires `wocs`.
- **Best practice:** Add `wocs` and the appropriate `level X` label when assigning the issue, and double-check them on the PR right before merging.

---

## 4. PR Quality, Conflicts & CI Checks

- **Complete description:** Fill out the PR template with a meaningful summary (at least 15 characters) and testing notes.
- **No drafts or blocking labels:** Do not merge draft PRs or PRs labeled `hold`, `do-not-merge`, `wip`, or `needs-human-review`.
- **Clean branch:** PR must be mergeable with no merge conflicts against the repository's target branch.
- **All required checks passing:** Wait for CI checks (tests, lint, build, and **`WOCS Pre-Merge Label Check`**) to pass. For first-time fork contributors, approve the CI workflow run first.
- **Never merge failing CI or broken code.**

---

## 5. Daily Merge Cap

- Maximum **2 merged PRs per contributor per UTC day** per repository.
- Additional PRs from the same contributor that pass all checks stay queued for the next UTC day.

---

## 6. Human Review & WOCS 2026 Guidelines

- **Human maintainer review required:** Per WOCS 2026 guidelines, every WOCS PR must be reviewed by a human maintainer — **auto-merge does not count** on the leaderboard.
- **Conflict of interest:** Do not review or merge PRs from close friends, family, or team members without a second reviewer.
- **Approved repositories only:** Verify every repository is registered/approved via the WOCS Project Admins form and has its active `pull_request` webhook delivering `200 OK`.
- **Secrets safety:** Never commit or publicly post webhook URLs, tokens, or credentials in any repository file, issue, PR, or comment.

---

## 7. Post-Merge Verification

- Confirm the linked issue is **closed** (especially in `Smart-Link-Intelligence`, where PRs merge into `dev` and GitHub does not auto-close issues targeting a non-default branch).
- **Missed a label?** Starting December 26, if a PR is accidentally merged without required labels, email Team Code Social within **7 days** of the merge with the PR link(s).

---

## 8. Pre-Merge Quick Checklist

- [ ] Contributor has **starred** the repository (verified via paginated `stargazers` API).
- [ ] PR links a valid open issue assigned to the author (`Closes #<n>`), respecting 1-issue-at-a-time & 24h hold rules.
- [ ] PR is **not** a draft and has **no** blocking labels (`hold`, `do-not-merge`, `wip`, `needs-human-review`).
- [ ] Description is complete, diff reviewed by a human maintainer, and no conflicts with the target branch.
- [ ] All required CI checks **pass**.
- [ ] Contributor has **fewer than 2 merged PRs today (UTC)** in this repository.
- [ ] Exact labels **`wocs`** + **single** **`level 1` / `level 2` / `level 3`** are applied **BEFORE** clicking Merge.
- [ ] **`WOCS Pre-Merge Label Check`** status check is green.
- [ ] After merging: verify the linked issue is closed.

---

## 9. Repository Enforcement Matrix

| Repository | Target Branch | Required CI Checks | Pre-Merge Label Gate Workflow | Community Automation |
|---|---|---|---|---|
| `Kuldeeep18/LeadOrbit` | `main` | `backend-tests`, `frontend-checks` | `.github/workflows/wocs-label-check.yml` | `.github/workflows/community_automation.yml` (stargazer priority, `/assign` with star nudge for non-stargazers, 24h hold, 2/day cap; **auto-merge disabled** — human maintainer review, labeling & merge) |
| `Kuldeeep18/Smart-Link-Intelligence` | `dev` | `CI` (`check (3.10)`, `check (3.13)`) | `.github/workflows/wocs-label-check.yml` | `.github/workflows/community-automation.yml` (`/assign`, 2/day cap; **auto-merge disabled** — human maintainer review, labeling & merge) |
| `Kuldeeep18/gitcompare` | `master` | `CI` (`Node 20`, `Node 22`) | `.github/workflows/wocs-label-check.yml` | Manual maintainer review & merge following this doc |
| `Kuldeeep18/fullstack-audit-skill` | `main` | `tests` (`pytest`) | `.github/workflows/wocs-label-check.yml` | Manual maintainer review & merge following this doc |
