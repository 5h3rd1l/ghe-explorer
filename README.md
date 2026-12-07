# GHE Explorer

A read-only, GitHub-like web UI for any GitHub Enterprise Server (GHE) or GitHub.com instance. Fetches everything live from the REST API — nothing is cloned to disk. Your token stays server-side and is never sent to the browser.

![Python](https://img.shields.io/badge/python-3.9%2B-blue) ![Flask](https://img.shields.io/badge/flask-3.x-lightgrey) ![License](https://img.shields.io/badge/license-MIT-green)

## When to use this

The main use case is **during a penetration test or security assessment** when you've recovered a GitHub or GHE Personal Access Token (PAT) from somewhere — a leaked `.env` file, a CI/CD log, a Docker build layer, Loki logs, a misconfigured secrets manager, a public S3 bucket, etc. — and you want to understand what that token actually has access to without manually scripting API calls.

Drop the token in, open the browser, and you get a full GitHub-like interface: browse every org and repo the token can read, inspect source code, pull request history, CI runs, secrets lists, contributor graphs, and more. Everything is read-only. The token never leaves your machine.

Useful for:
- **Pentesters** — quickly map blast radius of a found PAT before writing it up
- **Red teamers** — explore a GHE instance during an authorized engagement
- **Defenders / blue team** — verify what a suspected-compromised token could have seen
- **Developers** — browse a private GHE instance without leaving the terminal environment

> **Authorization required.** Only use this against instances you are authorized to access. A PAT found during an engagement is in scope for that engagement only.

## Features

- Browse orgs, repos, files, commits, branches, tags
- Pull request detail view with inline review comments and CI check-runs
- Issue list and detail
- Code search across the instance
- Contributor insights with Chart.js visualisations
- User profile pages with recent activity
- Image proxy — renders images embedded in PR/issue bodies (fetched server-side via the API)
- File blame, raw view, line-anchor links (`#L42`)
- Download ZIP for any ref
- Keyboard shortcuts (`?` to list)
- Timestamps in configurable timezone (default: Arabia Standard Time — change in `base.html`)

## Requirements

```
Python 3.9+
pip install flask requests markdown
```

Or:

```bash
pip install -r requirements.txt
```

## Setup

```bash
export GHE_HOST=github.yourcompany.com   # or github.com
export GHE_TOKEN=ghp_yourtoken
python3 app.py
```

Open **http://127.0.0.1:5000**

### Background (persistent)

```bash
export GHE_HOST=github.yourcompany.com
export GHE_TOKEN=ghp_yourtoken
./run.sh
# stop: kill $(cat ghe-explorer.pid)
```

## Token scopes needed

| Scope | Why |
|---|---|
| `repo` | Read private repos, contents, PRs, issues |
| `read:org` | List orgs and their repos |
| `read:user` | User profile pages |

A fine-grained PAT with **Contents (read)**, **Pull requests (read)**, **Issues (read)** works for most pages.

Classic PATs: `repo` + `read:org` + `read:user` covers everything.

## Works with

- GitHub Enterprise Server 3.x (tested on 3.21)
- GitHub.com (`GHE_HOST=github.com`)

## Notes

- The server caches API responses for 60 seconds in-process to stay under rate limits.
- Large files (>1 MB) are shown as "too large — use Raw".
- The GHE blame REST endpoint returns 404 on some GHE versions; the UI falls back gracefully.
- Runs on `127.0.0.1:5000` by default — not exposed to the network.

## License

MIT
