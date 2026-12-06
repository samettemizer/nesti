"""mcp_server/tools/issues.py – GitLab or GitHub issue tools exposed over MCP.

Each tool is a thin wrapper around the corresponding function in
``graph/tools.py``; the docstring becomes the tool description visible to
Claude, and the ``{"success": bool, ...}`` return contract passes through
unchanged.
"""

from mcp_server.server import app
from graph.tools import (
    tool_issue_create,
    tool_issue_get,
    tool_issue_handoff,
    tool_issue_list_pending,
    tool_issue_notes,
    tool_issue_resolve,
    tool_issue_set_status,
)


@app.tool()
def issue_get(issue_id: int) -> dict:
    """
    Fetch a single issue by its project-scoped iid (GitHub: issue number).
    Returns id, subject, description, state, labels, and web_url.
    """
    return tool_issue_get(issue_id)


@app.tool()
def issue_list_pending() -> dict:
    """
    List the pending issues in the client's GitLab or GitHub project, oldest first.
    Pending means the issue is open, carries the opt-in label (GITLAB_ISSUE_LABEL /
    NESTI_GITHUB_ISSUE_LABEL) and
    carries neither the "<label>::in-progress" lock nor the "<label>::pause"
    hold.
    """
    return tool_issue_list_pending()


@app.tool()
def issue_set_status(issue_id: int, status: str, note: str = "") -> dict:
    """
    Move a GitLab or GitHub issue through the intake lifecycle.
    status must be one of: "new", "in_progress", "closed", "paused"
    Neither forge has an in-progress or paused state, so the mapping is by label:
    "in_progress" adds the "<label>::in-progress" lock label (only while the
    issue is pending), "closed" closes the issue, "new" removes the lock label
    to return the issue to the pending pool (refused for a paused issue), and
    "paused" adds the "<label>::pause" hold label
    (refused for a closed or opted-out issue).
    Optionally add a note to the issue.
    """
    return tool_issue_set_status(issue_id, status, note)


@app.tool()
def issue_create(title: str, description: str) -> dict:
    """
    Create one GitLab or GitHub issue WITHOUT any label, so Nesti ignores it until it is
    handed off. Title and description must be non-blank.
    Returns id, web_url and labels (empty).

    Issue-writing contract (Nesti reads the whole text as free prose):
    - Write in English.
    - Title starts with a verb and states the outcome.
    - Description in plain prose: the problem or desired behaviour, with
      concrete expected values and edge cases stated as sentences.
    - Name the files, routes or pages involved (this steers the scope); on a
      domain-split backend, name the owning domain to avoid the domain question.
    - For one-sided work say "No backend changes." or "No frontend changes.",
      or add one line naming the side, e.g. `Scope: backend` (backend,
      frontend or fullstack).
    - Do not list test commands or per-layer test lines; Nesti writes the tests.
    - One issue = one MR/PR-sized change.
    """
    return tool_issue_create(title, description)


@app.tool()
def issue_resolve(issue_id: int, model: str) -> dict:
    """
    Close an open issue that does not carry the opt-in label, after posting
    exactly the comment "omp-developer / model: <model>". model is one
    non-blank line of at most 200 characters. When the comment cannot be
    posted the issue stays open and success is false. Refused for a closed
    issue or one already handed to Nesti.
    """
    return tool_issue_resolve(issue_id, model)


@app.tool()
def issue_handoff(issue_id: int, report: str) -> dict:
    """
    Transfer an open, unlabelled issue to Nesti: append
    "## Third attempt (OMP team, advised) — rejected" followed by the report to
    the description and add the opt-in label, verified by
    read-back. Nesti owns the issue afterwards. Write the report in the same
    plain-English style as the issue_create issue-writing contract.
    """
    return tool_issue_handoff(issue_id, report)


@app.tool()
def issue_notes(issue_id: int) -> dict:
    """
    List the non-system notes (GitHub: comments) of an issue, oldest first, as
    {id, author, author_id, created_at, body, trusted}; on GitHub only OWNER,
    MEMBER and COLLABORATOR authors are trusted.
    """
    return tool_issue_notes(issue_id)
