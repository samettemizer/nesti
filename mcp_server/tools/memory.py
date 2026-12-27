"""mcp_server/tools/memory.py – hierarchical vector memory tools exposed over MCP.

Thin wrappers over the ``tool_memory_*`` functions in graph/tools.py:
Qdrant long-term document memory plus the Redis solution cache and episodic
memory.  Every result is already a plain dict / list of dicts, so the
``{"success": bool, ...}`` return passes through unchanged.
"""

from mcp_server.server import app
from graph.tools import (
    tool_memory_find_similar,
    tool_memory_forget_episodes,
    tool_memory_recall_failures,
    tool_memory_remember_failure,
    tool_memory_remember_solution,
    tool_memory_search_docs,
    tool_memory_status,
)


@app.tool()
def memory_search_docs(text: str, stack: str = "", limit: int = 6) -> dict:
    """
    Semantic search over the vendored Laravel / frontend-preset corpus indexed in
    Qdrant. The backend's stack ("php", or "rust" under NESTI_BACKEND=rust)
    narrows to its Laravel docs, the frontend preset's stack ("vue" for
    PrimeVue, "react" for Mantine) to frontend docs; any
    other value searches both stacks, interleaved rank by rank. Returns
    result: [{doc_title, doc_url, doc_path, source, stack, heading, text,
    score}]; [] when the memory layer is unavailable.
    """
    return tool_memory_search_docs(text, stack=stack, limit=limit)


@app.tool()
def memory_find_similar_issues(text: str, limit: int = 2) -> dict:
    """
    Find previously merged issues similar to text (Redis solution cache).
    Returns result: [{issue_id, subject, plan, mr_url, stack, similarity}]
    most similar first; rows below NESTI_SOLUTION_MIN_SCORE are dropped.
    """
    return tool_memory_find_similar(text, limit=limit)


@app.tool()
def memory_remember_solution(
    issue_id: int, subject: str, description: str, plan: str, stack: str, mr_url: str
) -> dict:
    """
    Store the plan that produced a merged issue in the solution cache, so
    later similar issues can reuse the approach. Returns result: {stored: bool}
    plus reason when not stored.
    """
    return tool_memory_remember_solution(issue_id, subject, description, plan, stack, mr_url)


@app.tool()
def memory_remember_failure(
    issue_id: int, run_id: str, attempt: int, layer: str, output: str
) -> dict:
    """
    Store one failed attempt of an issue (test layer name + its output) in
    episodic memory. run_id is a caller-chosen id (1-64 of A-Z a-z 0-9 _ -) of
    one attempt series. Returns result: {stored: bool} plus reason when not stored.
    """
    return tool_memory_remember_failure(issue_id, run_id, attempt, layer, output)


@app.tool()
def memory_recall_failures(
    issue_id: int, run_id: str, text: str, attempt: int, limit: int = 2
) -> dict:
    """
    Recall older failed attempts of an issue similar to text, from run_id's
    episodes of this client's project only. attempt is the attempt about to run;
    the attempt that just failed (attempt - 1) is excluded.
    Returns result: [{issue_id, attempt, layer, summary, similarity}].
    """
    return tool_memory_recall_failures(issue_id, run_id, text, attempt=attempt, limit=limit)


@app.tool()
def memory_forget_episodes(issue_id: int, run_id: str) -> dict:
    """
    Drop the episodic-memory rows of an issue's run_id in this client's project.
    Returns result: {deleted: int}.
    """
    return tool_memory_forget_episodes(issue_id, run_id)


@app.tool()
def memory_status() -> dict:
    """
    Report both memory tiers. Returns result: {qdrant: {available, url,
    collection, points, model, dim, error}, redis: {available, url, solutions,
    episodes, engine}}. Counts are null, never guessed, when unreadable.
    """
    return tool_memory_status()
