#!/usr/bin/env python3
"""
GHE Explorer - read-only, live-proxied browser for a GitHub Enterprise
Server instance reachable with a PAT. Nothing is bulk-cloned to disk:
every page fetches orgs/repos/files from the GHE REST API on demand and
renders them. The token lives server-side only (env var), never sent to
the browser.

Usage:
    export GHE_HOST=github.yourcompany.com
    export GHE_TOKEN=ghp_xxx
    python3 app.py
    -> open http://127.0.0.1:5000
"""

import base64
import io
import mimetypes
import os
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import markdown as md_lib

import requests
from flask import Flask, Response, abort, render_template, request

GHE_HOST = os.environ.get("GHE_HOST", "").strip()
GHE_TOKEN = os.environ.get("GHE_TOKEN", "").strip()

if not GHE_HOST or not GHE_TOKEN:
    sys.exit("Set GHE_HOST and GHE_TOKEN environment variables before running.")

BASE_URL = f"https://{GHE_HOST}/api/v3"
WEB_URL = f"https://{GHE_HOST}"

session = requests.Session()
session.headers.update({
    "Authorization": f"token {GHE_TOKEN}",
    "Accept": "application/vnd.github+json",
})

app = Flask(__name__)

# Tiny TTL cache so clicking around doesn't refetch the same listing
# every time. Listings only - file content is always fetched live.
_CACHE = {}
_CACHE_TTL = 60


def cached_get(path, params=None):
    key = (path, tuple(sorted((params or {}).items())))
    now = time.time()
    hit = _CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1]
    resp = session.get(f"{BASE_URL}{path}", params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    _CACHE[key] = (now + _CACHE_TTL, data)
    return data


def get_all_pages(path, params=None):
    """Follow Link: rel=\"next\" headers to collect every page."""
    items = []
    url = f"{BASE_URL}{path}"
    page_params = dict(params or {})
    page_params.setdefault("per_page", 100)
    while url:
        resp = session.get(url, params=page_params, timeout=20)
        resp.raise_for_status()
        items.extend(resp.json())
        url = resp.links.get("next", {}).get("url")
        page_params = None  # next URL already has query params baked in
    return items


def safe_list(path, key, params=None):
    """Fetch a {total_count, key: [...]} style endpoint, degrading to
    an empty list with an error string instead of raising - these are
    supplementary panels, one failing (e.g. Actions disabled on a repo)
    shouldn't take the whole page down."""
    try:
        data = cached_get(path, params=params)
        return data.get(key, []), None
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        return [], f"unavailable ({code})"


@app.route("/")
def index():
    orgs = get_all_pages("/user/orgs")
    enriched = []
    for org in orgs:
        details = cached_get(f"/orgs/{org['login']}")
        enriched.append({
            "login": org["login"],
            "name": details.get("name") or org["login"],
            "description": details.get("description") or "",
            "public_repos": details.get("public_repos", 0),
            "private_repos": details.get("total_private_repos", 0),
            "members_count": details.get("members_count") or details.get("total_private_members", 0),
            "location": details.get("location") or "",
            "email": details.get("email") or "",
            "blog": details.get("blog") or "",
            "created_at": (details.get("created_at") or "")[:10],
            "avatar_url": details.get("avatar_url") or "",
        })
    return render_template("index.html", orgs=enriched, host=GHE_HOST)


@app.route("/org/<org>")
def org_view(org):
    details = cached_get(f"/orgs/{org}")
    repos = get_all_pages(f"/orgs/{org}/repos")
    repos.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
    # Try to fetch profile README from .github/profile/README.md
    profile_readme_html = None
    try:
        readme_data = cached_get(f"/repos/{org}/.github/contents/profile/README.md")
        if isinstance(readme_data, dict) and readme_data.get("content"):
            import base64 as _b64
            raw = _b64.b64decode(readme_data["content"]).decode("utf-8", errors="replace")
            profile_readme_html = md_lib.markdown(raw, extensions=["fenced_code", "tables", "nl2br"])
    except Exception:
        pass
    return render_template("org.html", org=org, repos=repos, details=details,
                           profile_readme_html=profile_readme_html,
                           host=GHE_HOST, active="repos")


@app.route("/org/<org>/members")
def org_members_view(org):
    details = cached_get(f"/orgs/{org}")
    members = get_all_pages(f"/orgs/{org}/members")
    members.sort(key=lambda m: m["login"].lower())
    return render_template("org_members.html", org=org, details=details,
                           members=members, host=GHE_HOST, active="members")


@app.route("/org/<org>/teams")
def org_teams_view(org):
    details = cached_get(f"/orgs/{org}")
    try:
        teams = get_all_pages(f"/orgs/{org}/teams")
    except requests.HTTPError:
        teams = []
    # Enrich each team with member count
    def _team_members(t):
        try:
            return len(get_all_pages(f"/teams/{t['id']}/members"))
        except Exception:
            return t.get("members_count", 0)
    with ThreadPoolExecutor(max_workers=6) as ex:
        counts = list(ex.map(_team_members, teams))
    for t, c in zip(teams, counts):
        t["_member_count"] = c
    teams.sort(key=lambda t: t["name"].lower())
    return render_template("org_teams.html", org=org, details=details,
                           teams=teams, host=GHE_HOST, active="teams")


@app.route("/org/<org>/security")
def org_security_view(org):
    try:
        no_2fa = get_all_pages(f"/orgs/{org}/members", params={"filter": "2fa_disabled"})
        no_2fa_error = None
    except requests.HTTPError as e:
        no_2fa, no_2fa_error = [], f"unavailable ({e.response.status_code if e.response is not None else '?'})"

    try:
        total_members = len(get_all_pages(f"/orgs/{org}/members"))
    except requests.HTTPError:
        total_members = None

    try:
        outside_collabs = get_all_pages(f"/orgs/{org}/outside_collaborators")
        outside_error = None
    except requests.HTTPError as e:
        outside_collabs, outside_error = [], f"unavailable ({e.response.status_code if e.response is not None else '?'})"

    org_secrets, secrets_error = safe_list(f"/orgs/{org}/actions/secrets", "secrets")
    org_vars, vars_error = safe_list(f"/orgs/{org}/actions/variables", "variables")

    return render_template(
        "org_security.html", org=org, host=GHE_HOST, active="security",
        no_2fa=no_2fa, no_2fa_error=no_2fa_error, total_members=total_members,
        outside_collabs=outside_collabs, outside_error=outside_error,
        org_secrets=org_secrets, secrets_error=secrets_error,
        org_vars=org_vars, vars_error=vars_error,
    )


def _repo_meta(owner, repo):
    """Return repo details + open PR/issue counts for nav badges (best-effort)."""
    try:
        details = cached_get(f"/repos/{owner}/{repo}")
    except requests.HTTPError:
        details = {}
    try:
        open_prs = cached_get(f"/repos/{owner}/{repo}/pulls",
                              params={"state": "open", "per_page": 1})
        pr_count = len(open_prs) if isinstance(open_prs, list) else 0
    except requests.HTTPError:
        pr_count = 0
    try:
        open_issues_data = cached_get(f"/repos/{owner}/{repo}",
                                      params={})
        issue_count = details.get("open_issues_count", 0)
    except requests.HTTPError:
        issue_count = 0
    return details, pr_count, issue_count


@app.route("/repo/<owner>/<repo>/")
@app.route("/repo/<owner>/<repo>/path/<path:subpath>")
def repo_view(owner, repo, subpath=""):
    ref = request.args.get("ref", "").strip() or None
    params = {"ref": ref} if ref else None
    try:
        data = cached_get(f"/repos/{owner}/{repo}/contents/{subpath}", params=params)
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)

    crumbs = [p for p in subpath.split("/") if p]
    details, pr_count, issue_count = _repo_meta(owner, repo)

    # default branch for branch picker
    default_branch = details.get("default_branch", "main")
    try:
        branches_raw = get_all_pages(f"/repos/{owner}/{repo}/branches")
        branch_names = [b["name"] for b in branches_raw]
    except requests.HTTPError:
        branch_names = [default_branch]

    if isinstance(data, list):
        data.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))

        # language bar
        try:
            langs = cached_get(f"/repos/{owner}/{repo}/languages")
            total_bytes = sum(langs.values()) or 1
            lang_bar = [{"name": k, "pct": round(v / total_bytes * 100, 1)}
                        for k, v in sorted(langs.items(), key=lambda x: -x[1])]
        except requests.HTTPError:
            lang_bar = []

        # README render (only at repo root)
        readme_html = None
        if not subpath:
            readme_entry = next(
                (e for e in data if e["name"].lower() in ("readme.md", "readme.rst", "readme")),
                None,
            )
            if readme_entry:
                try:
                    rdata = cached_get(f"/repos/{owner}/{repo}/contents/{readme_entry['path']}", params=params)
                    raw = base64.b64decode(rdata.get("content", ""))
                    text_src = raw.decode("utf-8", errors="replace")
                    readme_html = md_lib.markdown(
                        text_src,
                        extensions=["fenced_code", "tables", "nl2br"],
                    )
                except Exception:
                    pass

        return render_template(
            "repo.html", owner=owner, repo=repo, subpath=subpath,
            crumbs=crumbs, is_dir=True, entries=data, host=GHE_HOST,
            active="code", details=details, pr_count=pr_count,
            issue_count=issue_count, branch_names=branch_names,
            current_ref=ref or default_branch, default_branch=default_branch,
            lang_bar=lang_bar, readme_html=readme_html,
        )

    # single file
    content = data.get("content", "")
    raw_bytes = base64.b64decode(content) if content else b""
    too_large = len(raw_bytes) > 512_000
    text = None
    if not too_large:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = None
    blob_sha = data.get("sha", "")
    lines = text.split("\n") if text is not None else []
    line_nums = "\n".join(str(i) for i in range(1, len(lines) + 1))
    return render_template(
        "repo.html", owner=owner, repo=repo, subpath=subpath,
        crumbs=crumbs, is_dir=False, file_name=data.get("name", ""),
        size=data.get("size", 0), text=text, too_large=too_large,
        blob_sha=blob_sha, line_count=len(lines), line_nums=line_nums,
        host=GHE_HOST, active="code",
        details=details, pr_count=pr_count, issue_count=issue_count,
        branch_names=branch_names, current_ref=ref or default_branch,
        default_branch=default_branch,
    )


@app.route("/repo/<owner>/<repo>/branches")
def branches_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        branches = get_all_pages(f"/repos/{owner}/{repo}/branches")
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    default_branch = details.get("default_branch", "main")
    return render_template(
        "branches.html", owner=owner, repo=repo, branches=branches,
        default_branch=default_branch, host=GHE_HOST, active="branches",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/pulls")
def pulls_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    state = request.args.get("state", "open")
    page = max(1, int(request.args.get("page", 1)))
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/pulls",
            params={"state": state, "per_page": 25, "page": page}, timeout=20,
        )
        resp.raise_for_status()
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    pulls = resp.json()
    has_next = "next" in resp.links
    return render_template(
        "pulls.html", owner=owner, repo=repo, pulls=pulls, state=state,
        page=page, has_next=has_next, host=GHE_HOST, active="pulls",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/issues")
def issues_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    state = request.args.get("state", "open")
    page = max(1, int(request.args.get("page", 1)))
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/issues",
            params={"state": state, "per_page": 25, "page": page}, timeout=20,
        )
        resp.raise_for_status()
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    # exclude PRs from issues endpoint
    issues = [i for i in resp.json() if "pull_request" not in i]
    has_next = "next" in resp.links
    return render_template(
        "issues.html", owner=owner, repo=repo, issues=issues, state=state,
        page=page, has_next=has_next, host=GHE_HOST, active="issues",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


def _render_md(text):
    """Render markdown to HTML, proxying any GHE-hosted images through Flask."""
    if not text:
        return ""
    import re as _re, urllib.parse as _up
    html = md_lib.markdown(text, extensions=["fenced_code", "tables", "nl2br"])
    # Rewrite <img src="https://<GHE_HOST>/..."> → /img-proxy?url=...
    ghe_prefix = f"https://{GHE_HOST}/"
    def _rewrite(m):
        src = m.group(1)
        if src.startswith(ghe_prefix):
            return f'src="/img-proxy?url={_up.quote(src, safe="")}"'
        return m.group(0)
    html = _re.sub(r'src="(https?://[^"]+)"', _rewrite, html)
    return html


@app.route("/repo/<owner>/<repo>/pull/<int:number>")
def pull_detail_view(owner, repo, number):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        pr = session.get(f"{BASE_URL}/repos/{owner}/{repo}/pulls/{number}", timeout=15).json()
    except Exception:
        abort(404)

    try:
        comments_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/issues/{number}/comments",
            params={"per_page": 100}, timeout=15,
        )
        comments = comments_resp.json() if comments_resp.ok else []
    except Exception:
        comments = []

    try:
        files_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/pulls/{number}/files",
            params={"per_page": 100}, timeout=15,
        )
        files = files_resp.json() if files_resp.ok else []
    except Exception:
        files = []

    # Inline review comments (line-level), grouped by file path
    try:
        review_comments_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/pulls/{number}/comments",
            params={"per_page": 100}, timeout=15,
        )
        review_comments = review_comments_resp.json() if review_comments_resp.ok else []
    except Exception:
        review_comments = []

    # Reviews (approved / changes-requested / commented)
    try:
        reviews_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/pulls/{number}/reviews",
            params={"per_page": 100}, timeout=15,
        )
        reviews = reviews_resp.json() if reviews_resp.ok else []
    except Exception:
        reviews = []

    # Group inline comments by filename for rendering alongside diffs
    from collections import defaultdict
    inline_by_file = defaultdict(list)
    for rc in review_comments:
        rc["body_html"] = _render_md(rc.get("body") or "")
        inline_by_file[rc["path"]].append(rc)

    pr["body_html"] = _render_md(pr.get("body") or "")
    for c in comments:
        c["body_html"] = _render_md(c.get("body") or "")
    for r in reviews:
        r["body_html"] = _render_md(r.get("body") or "")

    # CI check-runs for the PR head SHA
    head_sha = pr.get("head", {}).get("sha", "")
    try:
        cr_data = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/commits/{head_sha}/check-runs",
            params={"per_page": 30}, timeout=15,
        ) if head_sha else None
        check_runs = cr_data.json().get("check_runs", []) if cr_data and cr_data.ok else []
    except Exception:
        check_runs = []

    return render_template(
        "pull_detail.html", owner=owner, repo=repo, pr=pr, number=number,
        comments=comments, files=files, reviews=reviews,
        inline_by_file=inline_by_file, check_runs=check_runs,
        host=GHE_HOST, active="pulls",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/issues/<int:number>")
def issue_detail_view(owner, repo, number):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        issue = session.get(f"{BASE_URL}/repos/{owner}/{repo}/issues/{number}", timeout=15).json()
    except Exception:
        abort(404)

    try:
        comments_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/issues/{number}/comments",
            params={"per_page": 100}, timeout=15,
        )
        comments = comments_resp.json() if comments_resp.ok else []
    except Exception:
        comments = []

    # Timeline events (labeled, closed, assigned, referenced…)
    try:
        events_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/issues/{number}/events",
            params={"per_page": 100}, timeout=15,
        )
        events = events_resp.json() if events_resp.ok else []
    except Exception:
        events = []

    issue["body_html"] = _render_md(issue.get("body") or "")
    for c in comments:
        c["body_html"] = _render_md(c.get("body") or "")

    return render_template(
        "issue_detail.html", owner=owner, repo=repo, issue=issue, number=number,
        comments=comments, events=events, host=GHE_HOST, active="issues",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/commits")
def commits_view(owner, repo):
    page = max(1, int(request.args.get("page", 1)))
    ref = request.args.get("ref", "").strip() or None
    details, pr_count, issue_count = _repo_meta(owner, repo)
    params = {"per_page": 30, "page": page}
    if ref:
        params["sha"] = ref
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/commits",
            params=params, timeout=20,
        )
        resp.raise_for_status()
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    commits = resp.json()
    has_next = "next" in resp.links
    return render_template(
        "commits.html", owner=owner, repo=repo, commits=commits,
        page=page, has_next=has_next, host=GHE_HOST, active="commits",
        details=details, pr_count=pr_count, issue_count=issue_count,
        current_ref=ref or details.get("default_branch", "main"),
    )


@app.route("/repo/<owner>/<repo>/commit/<sha>")
def commit_view(owner, repo, sha):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        data = cached_get(f"/repos/{owner}/{repo}/commits/{sha}")
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)

    try:
        cr_data = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/commits/{sha}/check-runs",
            params={"per_page": 30}, timeout=15,
        )
        check_runs = cr_data.json().get("check_runs", []) if cr_data.ok else []
    except Exception:
        check_runs = []

    try:
        st_data = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/commits/{sha}/statuses",
            params={"per_page": 30}, timeout=15,
        )
        statuses = st_data.json() if st_data.ok else []
    except Exception:
        statuses = []

    return render_template(
        "commit.html", owner=owner, repo=repo, commit=data,
        check_runs=check_runs, statuses=statuses,
        host=GHE_HOST, active="commits",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/secrets")
def repo_secrets_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    secrets, secrets_error = safe_list(f"/repos/{owner}/{repo}/actions/secrets", "secrets")
    variables, vars_error = safe_list(f"/repos/{owner}/{repo}/actions/variables", "variables")
    return render_template(
        "repo_secrets.html", owner=owner, repo=repo, host=GHE_HOST, active="secrets",
        secrets=secrets, secrets_error=secrets_error,
        variables=variables, vars_error=vars_error,
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/releases")
def releases_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    page = max(1, int(request.args.get("page", 1)))
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/releases",
            params={"per_page": 20, "page": page}, timeout=20,
        )
        resp.raise_for_status()
        releases = resp.json()
    except requests.HTTPError:
        releases = []
    has_next = "next" in resp.links if 'resp' in dir() else False
    return render_template(
        "releases.html", owner=owner, repo=repo, releases=releases,
        page=page, has_next=has_next, host=GHE_HOST, active="releases",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/contributors")
def contributors_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        contributors = get_all_pages(f"/repos/{owner}/{repo}/contributors")
    except requests.HTTPError:
        contributors = []
    return render_template(
        "contributors.html", owner=owner, repo=repo, contributors=contributors,
        host=GHE_HOST, active="contributors",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/runs")
def runs_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    page = max(1, int(request.args.get("page", 1)))
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/actions/runs",
            params={"per_page": 20, "page": page}, timeout=20,
        )
        resp.raise_for_status()
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    runs = resp.json().get("workflow_runs", [])
    has_next = "next" in resp.links
    return render_template(
        "runs.html", owner=owner, repo=repo, runs=runs,
        page=page, has_next=has_next, host=GHE_HOST, active="runs",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/runs/<int:run_id>")
def run_logs_view(owner, repo, run_id):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        run_resp = session.get(f"{BASE_URL}/repos/{owner}/{repo}/actions/runs/{run_id}", timeout=20)
        run_resp.raise_for_status()
        run = run_resp.json()
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)

    log_files, error = [], None
    try:
        logs_resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/actions/runs/{run_id}/logs", timeout=30,
        )
        logs_resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(logs_resp.content)) as zf:
            for name in sorted(zf.namelist()):
                if not name.endswith(".txt"):
                    continue
                raw = zf.read(name)
                truncated = len(raw) > 300_000
                text = raw[:300_000].decode("utf-8", errors="replace")
                log_files.append({"name": name, "text": text, "truncated": truncated, "size": len(raw)})
    except requests.HTTPError as e:
        error = f"logs unavailable ({e.response.status_code if e.response is not None else '?'}) - often means log retention expired"
    except zipfile.BadZipFile:
        error = "logs response wasn't a valid zip (run may still be in progress)"

    return render_template(
        "run_logs.html", owner=owner, repo=repo, run=run, log_files=log_files,
        error=error, host=GHE_HOST, active="runs",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/raw/<path:filepath>")
def raw_view(owner, repo, filepath):
    try:
        data = cached_get(f"/repos/{owner}/{repo}/contents/{filepath}")
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    if isinstance(data, list) or "content" not in data:
        abort(404)
    raw_bytes = base64.b64decode(data["content"])
    content_type = mimetypes.guess_type(data.get("name", ""))[0] or "application/octet-stream"
    return Response(raw_bytes, mimetype=content_type)


@app.route("/recent")
def recent_commits_view():
    orgs = [o["login"] for o in get_all_pages("/user/orgs")]

    repo_pool = []
    for org in orgs:
        try:
            repos = cached_get(f"/orgs/{org}/repos",
                               params={"sort": "pushed", "direction": "desc", "per_page": 8})
            if isinstance(repos, list):
                repo_pool.extend(repos[:5])
        except requests.HTTPError:
            pass

    repo_pool.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
    repo_pool = repo_pool[:25]

    def fetch_latest(repo):
        owner = repo["owner"]["login"]
        name = repo["name"]
        try:
            resp = session.get(
                f"{BASE_URL}/repos/{owner}/{name}/commits",
                params={"per_page": 1}, timeout=10,
            )
            resp.raise_for_status()
            commits = resp.json()
            return repo, commits[0] if commits else None
        except Exception:
            return repo, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = list(pool.map(fetch_latest, repo_pool))

    rows = [{"repo": r, "commit": c} for r, c in fetched]
    return render_template("recent_commits.html", rows=rows, host=GHE_HOST)


@app.route("/search")
def search():
    q = request.args.get("q", "").strip()
    org = request.args.get("org", "").strip()
    stype = request.args.get("type", "code")  # code | repos | issues | users
    results, error = [], None
    if q:
        query = f"{q} org:{org}" if org else q
        endpoint_map = {
            "code":   ("/search/code",         {"q": query, "per_page": 30}),
            "repos":  ("/search/repositories", {"q": query, "per_page": 30}),
            "issues": ("/search/issues",        {"q": query, "per_page": 30}),
            "users":  ("/search/users",         {"q": q,     "per_page": 30}),
        }
        endpoint, params = endpoint_map.get(stype, endpoint_map["code"])
        try:
            data = cached_get(endpoint, params=params)
            results = data.get("items", [])
        except requests.HTTPError as e:
            error = f"Search unavailable ({e.response.status_code if e.response is not None else 'error'})"
    return render_template("search.html", q=q, org=org, results=results,
                           error=error, stype=stype, host=GHE_HOST)


@app.route("/repo/<owner>/<repo>/milestones")
def milestones_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    state = request.args.get("state", "open")
    try:
        milestones = get_all_pages(f"/repos/{owner}/{repo}/milestones",
                                   params={"state": state, "per_page": 30})
    except requests.HTTPError:
        milestones = []
    return render_template("milestones.html", owner=owner, repo=repo,
                           milestones=milestones, state=state, host=GHE_HOST,
                           active="issues", details=details,
                           pr_count=pr_count, issue_count=issue_count)


@app.route("/repo/<owner>/<repo>/labels")
def labels_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        labels = get_all_pages(f"/repos/{owner}/{repo}/labels")
    except requests.HTTPError:
        labels = []
    return render_template("labels.html", owner=owner, repo=repo,
                           labels=labels, host=GHE_HOST, active="issues",
                           details=details, pr_count=pr_count, issue_count=issue_count)


@app.route("/repo/<owner>/<repo>/forks")
def forks_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        forks = get_all_pages(f"/repos/{owner}/{repo}/forks")
    except requests.HTTPError:
        forks = []
    return render_template("forks.html", owner=owner, repo=repo,
                           forks=forks, host=GHE_HOST, active="code",
                           details=details, pr_count=pr_count, issue_count=issue_count)


@app.route("/repo/<owner>/<repo>/watchers")
def watchers_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        watchers = get_all_pages(f"/repos/{owner}/{repo}/subscribers")
    except requests.HTTPError:
        watchers = []
    return render_template("watchers.html", owner=owner, repo=repo,
                           watchers=watchers, host=GHE_HOST, active="code",
                           details=details, pr_count=pr_count, issue_count=issue_count)


@app.route("/repo/<owner>/<repo>/compare")
def compare_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    base = request.args.get("base", details.get("default_branch", "main"))
    head = request.args.get("head", "")
    comparison, compare_error = None, None
    files = []
    commits = []
    if head:
        try:
            resp = session.get(
                f"{BASE_URL}/repos/{owner}/{repo}/compare/{base}...{head}",
                timeout=20,
            )
            resp.raise_for_status()
            comparison = resp.json()
            files   = comparison.get("files", [])
            commits = comparison.get("commits", [])
        except requests.HTTPError as e:
            compare_error = f"Could not compare ({e.response.status_code if e.response else 'error'})"
    try:
        branches = [b["name"] for b in get_all_pages(f"/repos/{owner}/{repo}/branches")]
    except Exception:
        branches = []
    return render_template("compare.html", owner=owner, repo=repo,
                           base=base, head=head, comparison=comparison,
                           files=files, commits=commits, branches=branches,
                           compare_error=compare_error, host=GHE_HOST, active="code",
                           details=details, pr_count=pr_count, issue_count=issue_count)


@app.route("/repo/<owner>/<repo>/insights")
def insights_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)

    def _stats(endpoint):
        try:
            resp = session.get(f"{BASE_URL}{endpoint}", timeout=20)
            if resp.status_code == 202:
                return None  # still computing on GHE side
            resp.raise_for_status()
            return resp.json()
        except Exception:
            return None

    commit_act   = _stats(f"/repos/{owner}/{repo}/stats/commit_activity")
    code_freq    = _stats(f"/repos/{owner}/{repo}/stats/code_frequency")
    contributors = _stats(f"/repos/{owner}/{repo}/stats/contributors")
    still_computing = (commit_act is None and code_freq is None and contributors is None)

    # Sort contributors by total commits desc
    if contributors:
        contributors = sorted(contributors, key=lambda x: x.get("total", 0), reverse=True)[:10]

    return render_template(
        "insights.html", owner=owner, repo=repo,
        host=GHE_HOST, active="insights",
        details=details, pr_count=pr_count, issue_count=issue_count,
        commit_act=commit_act, code_freq=code_freq,
        contributors=contributors, still_computing=still_computing,
    )


@app.route("/repo/<owner>/<repo>/tags")
def tags_view(owner, repo):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    page = max(1, int(request.args.get("page", 1)))
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/tags",
            params={"per_page": 30, "page": page}, timeout=15,
        )
        tags = resp.json() if resp.ok else []
        has_next = len(tags) == 30
    except Exception:
        tags, has_next = [], False
    return render_template(
        "tags.html", owner=owner, repo=repo,
        host=GHE_HOST, active="tags",
        details=details, pr_count=pr_count, issue_count=issue_count,
        tags=tags, page=page, has_next=has_next,
    )


@app.route("/repo/<owner>/<repo>/archive/<ref>")
def archive_view(owner, repo, ref):
    """Proxy a zipball download through the authenticated session."""
    url = f"{BASE_URL}/repos/{owner}/{repo}/zipball/{ref}"
    try:
        resp = session.get(url, timeout=60, allow_redirects=True, stream=True)
        resp.raise_for_status()
    except Exception:
        abort(502)
    fname = f"{repo}-{ref}.zip"
    return Response(
        resp.iter_content(chunk_size=65536),
        content_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


_AVATAR_COLORS = [
    "#1f6feb", "#388bfd", "#3fb950", "#58a6ff",
    "#a371f7", "#d29922", "#f85149", "#79c0ff",
    "#56d364", "#ffa657",
]

@app.route("/users/<login>")
def user_profile_view(login):
    user = cached_get(f"/users/{login}")
    if not isinstance(user, dict) or "login" not in user:
        abort(404)

    # Personal repos (usually 0 on GHE — all work is in org repos)
    try:
        repos = get_all_pages(f"/users/{login}/repos",
                              params={"sort": "pushed", "per_page": 100})
    except Exception:
        repos = []

    # Org memberships
    try:
        orgs = get_all_pages(f"/users/{login}/orgs")
    except Exception:
        orgs = []

    # Recent activity — surfaces org repos this user has actually worked in
    try:
        events_resp = session.get(
            f"{BASE_URL}/users/{login}/events",
            params={"per_page": 30}, timeout=15,
        )
        events = events_resp.json() if events_resp.ok else []
    except Exception:
        events = []

    # Deduplicate repos seen via push/PR events
    seen_repos = {}
    for ev in events:
        rname = ev.get("repo", {}).get("name", "")
        if rname and rname not in seen_repos:
            seen_repos[rname] = ev.get("created_at", "")
    contrib_repos = [{"full_name": k, "pushed_at": v} for k, v in seen_repos.items()][:10]

    return render_template("user_profile.html", user=user, repos=repos,
                           orgs=orgs, events=events[:20],
                           contrib_repos=contrib_repos, host=GHE_HOST)


@app.route("/repo/<owner>/<repo>/blame/<ref>/<path:filepath>")
def blame_view(owner, repo, ref, filepath):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    blame = []
    blame_error = None
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/blame/{filepath}",
            params={"ref": ref}, timeout=20,
        )
        if resp.status_code == 404:
            blame_error = "Blame is not available via the REST API on this GHE instance."
        else:
            resp.raise_for_status()
            data = resp.json()
            blame = data if isinstance(data, list) else []
    except requests.HTTPError as e:
        blame_error = f"Could not load blame data ({e.response.status_code if e.response else 'error'})."
    return render_template(
        "blame.html", owner=owner, repo=repo, ref=ref, filepath=filepath,
        blame=blame, blame_error=blame_error, host=GHE_HOST, active="code",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/commits/<ref>/<path:filepath>")
def file_history_view(owner, repo, ref, filepath):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    page = max(1, int(request.args.get("page", 1)))
    try:
        resp = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/commits",
            params={"sha": ref, "path": filepath, "per_page": 30, "page": page},
            timeout=20,
        )
        resp.raise_for_status()
        commits = resp.json()
    except requests.HTTPError as e:
        abort(e.response.status_code if e.response is not None else 502)
    has_next = "next" in resp.links
    return render_template(
        "file_history.html", owner=owner, repo=repo, ref=ref, filepath=filepath,
        commits=commits, page=page, has_next=has_next, host=GHE_HOST, active="code",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/repo/<owner>/<repo>/releases/tag/<tagname>")
def release_detail_view(owner, repo, tagname):
    details, pr_count, issue_count = _repo_meta(owner, repo)
    try:
        rel = session.get(
            f"{BASE_URL}/repos/{owner}/{repo}/releases/tags/{tagname}",
            timeout=15,
        ).json()
    except Exception:
        abort(404)
    rel["body_html"] = _render_md(rel.get("body") or "")
    return render_template(
        "release_detail.html", owner=owner, repo=repo, rel=rel,
        host=GHE_HOST, active="releases",
        details=details, pr_count=pr_count, issue_count=issue_count,
    )


@app.route("/img-proxy")
def img_proxy():
    """
    Proxy GHE-hosted images.
    GHE web endpoints (/blob/.../file?raw=true) need a browser session;
    we convert them to REST API /contents/ calls that accept a PAT.
    """
    import re as _re, base64 as _b64
    url = request.args.get("url", "")
    if not url.startswith(f"https://{GHE_HOST}/"):
        abort(400)

    # Pattern: https://<host>/<owner>/<repo>/blob/<ref>/<path>?raw=true
    m = _re.match(
        r"https://[^/]+/([^/]+)/([^/]+)/blob/([^/]+)/(.+?)(?:\?.*)?$", url
    )
    if m:
        owner_, repo_, ref_, fpath = m.group(1), m.group(2), m.group(3), m.group(4)
        try:
            data = cached_get(f"/repos/{owner_}/{repo_}/contents/{fpath}",
                              params={"ref": ref_})
            if not isinstance(data, dict) or "content" not in data:
                abort(404)
            raw_bytes = _b64.b64decode(data["content"])
            ext = fpath.rsplit(".", 1)[-1].lower() if "." in fpath else ""
            ct_map = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                      "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}
            ct = ct_map.get(ext, "image/jpeg")
            return Response(raw_bytes, content_type=ct,
                            headers={"Cache-Control": "public, max-age=3600"})
        except Exception:
            abort(502)

    # Fallback: direct proxy (e.g. user-attachment CDN URLs)
    try:
        resp = session.get(url, timeout=20)
        resp.raise_for_status()
        ct = resp.headers.get("Content-Type", "image/jpeg")
        if not ct.startswith("image/"):
            abort(415)
        return Response(resp.content, content_type=ct,
                        headers={"Cache-Control": "public, max-age=3600"})
    except requests.RequestException:
        abort(502)


@app.route("/avatar")
def avatar_proxy():
    """
    GHE /avatars/u/<id> requires a browser session cookie, not a PAT.
    Generate a deterministic SVG letter avatar from the login instead.
    """
    login = request.args.get("login", "?")
    size = int(request.args.get("s", "64"))
    # Pick a stable color from the login's hash
    color = _AVATAR_COLORS[hash(login) % len(_AVATAR_COLORS)]
    initials = (login[0] if login else "?").upper()
    font = size * 0.42
    half = size / 2
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}">'
        f'<rect width="{size}" height="{size}" rx="{size//2}" fill="{color}"/>'
        f'<text x="{half}" y="{half}" dy=".35em" text-anchor="middle" '
        f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" '
        f'font-size="{font:.1f}" font-weight="600" fill="#fff">{initials}</text>'
        f'</svg>'
    )
    return Response(svg, content_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


if __name__ == "__main__":
    print(f"GHE Explorer -> http://127.0.0.1:5000  (proxying {WEB_URL}, read-only, nothing cloned)")
    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False, threaded=True)
