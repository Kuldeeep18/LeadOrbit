# LeadOrbit Agent Instructions

Read [MERGING_RULES.md](MERGING_RULES.md) before triaging issues, reviewing PRs, or merging.

## Repository Settings
- **Repository:** `Kuldeeep18/LeadOrbit`
- **Target branch:** `main`
- **Required CI checks:** `backend-tests`, `frontend-checks`, `Playwright (Chromium)`, and `WOCS Pre-Merge Label Check`
- **Automation:** `.github/workflows/community_automation.yml` handles star gate, `/assign`, auto-switch on reassign without an open PR, 24h stale hold release, and `ready-for-review` notices. **Bot auto-merge is disabled** (`LEADORBIT_AUTO_MERGE: "false"`); never re-enable auto-merge.

## Key Rules
- **Stargazer priority & assignment:** Always check live paginated stargazers (`gh api --paginate repos/Kuldeeep18/LeadOrbit/stargazers --jq ".[].login"`), case-insensitively. Stargazers get **priority assignment** and **quick merging** (priority in waiting queues, and priority over non-stargazer holds that have no open linked PR yet). If a non-stargazer requests assignment on an open unassigned issue, post a polite comment (*"Kindly ⭐ star the repo for quick merging and priority assignment"*) and assign the issue, while keeping stargazers as the priority tier.
- **Pre-merge WOCS labels:** Apply exact lowercase `wocs` + **exactly one** of `level 1`, `level 2`, or `level 3` **before** merging (never inflate difficulty or use variants like `WOCS`/`level1`).
- **Issue-first & holds:** 1 open assigned issue per contributor at a time; auto-switch if requesting another open unassigned issue without an open PR; release after 24h with no open linked PR.
- **Daily cap:** Maximum **2 merged PRs per contributor per UTC day** in this repository.
- **Code review checks:** Review full diffs for auth/RBAC (`IsEmailVerified`, `IsOrgManager`), SSRF, header injection, DB row locks held across external I/O, migrations, and XSS. Check `backend/backend/settings.py` before flagging model names.
- **Post-merge & safety:** Verify linked issues close. Never commit, print, or post secrets, tokens, or webhook URLs.
