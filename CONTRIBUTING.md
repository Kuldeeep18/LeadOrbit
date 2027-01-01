# Contributing to LeadOrbit

Thank you for your interest in contributing to LeadOrbit! 🚀

We welcome contributions of all sizes, including bug fixes, documentation improvements, feature enhancements, testing, and UI updates.

---

## Contribution Rules (Star → Issue → PR → Merge)

**Follow this workflow for every contribution: ⭐ Star the repository → Open a new issue yourself (or claim an existing one) → Raise a PR (`Closes #<issue-number>`) → Get merged.**

1. **Star & Fork the Repository:** ⭐ Star [`Kuldeeep18/LeadOrbit`](https://github.com/Kuldeeep18/LeadOrbit) on GitHub and fork it to your account. **Stargazers receive priority assignment and quick merging** on PRs!
2. **Create a New Issue (or Claim an Existing One):**
   * **Create your own issue → submit a PR:** Spotted a genuine bug, missing test, documentation gap, or useful improvement not already covered? **Open a new issue yourself** using the Bug Report or Feature Request template (no duplicate or trivial spam issues), make sure you've **⭐ starred the repo**, and **submit a Pull Request right away** referencing `Closes #<issue-number>`. You don't need to wait for `/assign` when you authored the issue yourself.
   * **Claim an existing issue:** Browse open unassigned issues and comment `/assign` (optionally with your short implementation plan). You'll be assigned (max **one assigned open issue at a time**); if you haven't starred yet, we'll remind you to kindly ⭐ star the repo for quick merging and priority assignment (**stargazers have priority** if an issue is requested before a PR is opened).
   * **24-hour (1-day) issue hold limit:** If an assigned issue is held for more than **24 hours** without opening a linked Pull Request (`Closes #<issue-number>`), the automation automatically unassigns it or reassigns it to another waiting contributor.
   * **Linked issue required:** Pull Requests without a linked open issue (`Closes #<issue-number>`) will not be merged.
3. **Raise a Pull Request:** Branch from `main`, test your changes locally, push to your fork, and open a Pull Request linking `Closes #<issue-number>`.
4. **Get Merged:**
   * Purely automated or AI-dumped PRs are not accepted. Contributors must test changes locally, understand every line they submit, and pass all CI checks before getting merged.
   * **Max 2 PRs per day:** To ensure steady, high-quality reviews and fair participation, at most **2 Pull Requests per contributor can be merged per day** (UTC). Extra eligible PRs wait automatically until the next day.

---

## Getting Started

### 1. Fork the Repository

Fork the repository to your GitHub account.

### 2. Clone Your Fork

```bash
git clone https://github.com/<your-username>/LeadOrbit.git
cd LeadOrbit
```

### 3. Create a Virtual Environment

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS/Linux
source .venv/bin/activate
```

### 4. Install Dependencies

```bash
pip install -r requirements.txt
```

### 5. Configure Environment Variables

Copy the example environment file and fill in your values:

```bash
cp backend/.env.example backend/.env
```

Then edit `backend/.env` and add the required values (Google OAuth, Celery, Gemini API, etc.) as described in the file comments.

### 6. Run Database Migrations

```bash
python backend/manage.py migrate
```

### 7. Start the Backend

```bash
cd backend
python manage.py runserver 8000
```

### 8. Start the Frontend

Open a second terminal:

```bash
cd frontend
python -m http.server 8080
```

Visit:

```text
http://127.0.0.1:8080/login.html
```

---

## Branch Naming Convention

Please create a dedicated branch for every contribution.

Examples:

```text
feature/32-contributing-guide
fix/45-login-error
docs/20-readme-update
```

Avoid committing directly to the `main` branch.

---

## Commit Message Guidelines

This project follows Conventional Commits.

Examples:

```text
feat: add campaign filtering feature
fix: resolve authentication bug
docs: add contributing guide
refactor: improve API structure
test: add campaign unit tests
```

---

## Running Tests

Run backend tests before submitting a pull request.

```bash
cd backend
python manage.py test
```

Ensure all tests pass successfully.

---

## Code Style Guidelines

### Python

* Follow PEP 8 standards
* Use meaningful variable and function names
* Keep functions small and maintainable
* Add comments where necessary

### JavaScript

* Use ES Modules
* Use descriptive naming
* Keep code modular and readable
* Maintain consistent formatting

---

## Pull Request Workflow

1. **Star** ⭐ [`Kuldeeep18/LeadOrbit`](https://github.com/Kuldeeep18/LeadOrbit) and fork the repository on GitHub
2. **Create a new issue** (for a genuine new bug, feature, test, or docs improvement) **or claim an existing open issue** (`/assign`)
3. Create a new branch from `main` (e.g., `fix/135-duplicate-title-tags`)
4. Make your changes cleanly and test them locally
5. Commit using conventional commits
6. Push your branch to your fork
7. **Raise a Pull Request**, fill out the PR template, and link your issue (`Closes #<issue-number>`)
8. **Get merged** once your star, linked issue, and all CI checks pass (up to 2 merged PRs per day UTC)

> ⚠️ **Important:** Every PR must reference an open issue (`Closes #<issue-number>`). You can **create your own new issue, star the repo, and submit your PR right away**, or claim an existing open issue via `/assign` — unlinked PRs without a matching open issue will not be merged.

Example:

```text
Closes #32
```

---

## Documentation Contributions

Documentation improvements are always welcome.

When updating documentation:

* Keep instructions beginner-friendly
* Use clear headings
* Include examples where possible
* Ensure commands are accurate

---

## Code of Conduct

Please be respectful and professional when interacting with maintainers and contributors.

We expect all contributors to foster a welcoming and collaborative environment for everyone.

---

Thank you for helping improve LeadOrbit! 🎉
