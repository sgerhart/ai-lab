"""Execute allowlisted tools for the mini agent loop (IWO-005)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .agent_definitions import AgentDefinition, default_agent_definition_store
from .approvals import is_privileged, requires_approval
from .mcp_client import call_mcp_tool, capability_needs_approval, get_local_server, parse_mcp_tool_name
from .memory_vault import MemoryVault, VaultError
from .operator_files import DocumentLibrary, FilesError
from .presentations import PresentationError, PresentationLibrary
from .retrieval import default_retrieval_service, memory_search_tool, memory_write_tool
from .schedule_cron import CronError, parse_cron
from .skills_library import SkillError, SkillLibrary
from .web_lookup import WebLookupError, research_pages, web_search
from .research_reports import ReportError, ReportLibrary
from .tools import ToolContext, ToolError, compose_ps_read, git_diff, git_status, health_read, repo_read, repo_search
from .workspace_isolation import apply_patch, git_commit_isolated


@dataclass
class ToolRequest:
    name: str
    args: dict[str, Any]
    action_id: str


@dataclass
class ToolResult:
    name: str
    ok: bool
    observation: str
    denied: bool = False


def default_workspace() -> Path:
    return Path(__file__).resolve().parents[3]


def build_tool_context(*, bounded_scope: str = "") -> ToolContext:
    root = default_workspace()
    return ToolContext(
        workspace_root=root,
        artifact_root=root / "artifacts" / "agent-runs",
        bounded_scope=bounded_scope,
    )


def _refuse_privileged(name: str) -> str:
    raise ToolError(
        f"{name} is not executed by the mini agent loop "
        "(approval may be recorded; live privileged exec needs a dedicated IWO)"
    )


WRITE_TOOLS = frozenset(
    {
        "repo_write_bounded",
        "run_tests",
        "git_commit",
        "git_add",
        "git_push",
        "gh_pr_merge",
        "deploy",
        "apply_patch",
        "git_commit",
    }
)

_HANDLERS: dict[str, Callable[..., str]] = {
    "health_read": lambda ctx, **_a: health_read(),
    "compose_ps_read": lambda ctx, **_a: compose_ps_read(),
    "repo_read": lambda ctx, **a: repo_read(ctx, limit=int(a.get("limit", 50)), path=str(a.get("path") or "")),
    "repo_search": lambda ctx, **a: repo_search(ctx, str(a.get("query") or a.get("q") or ""), limit=int(a.get("limit", 20))),
    "git_status": lambda ctx, **_a: git_status(ctx),
    "git_diff": lambda ctx, **_a: git_diff(ctx),
    "apply_patch": lambda ctx, **a: apply_patch(ctx, str(a.get("patch") or "")),
    "git_commit": lambda ctx, **a: git_commit_isolated(ctx, str(a.get("message") or "")),
    "memory_search": lambda ctx, **a: memory_search_tool(
        str(a.get("query") or a.get("q") or ""),
        limit=int(a.get("limit", 5)),
        service=default_retrieval_service(),
    ),
    "vault_list": lambda ctx, **a: _vault_list(ctx, a),
    "vault_grep": lambda ctx, **a: _vault_grep(ctx, a),
    "vault_read": lambda ctx, **a: _vault_read(ctx, a),
    "files_list": lambda ctx, **a: _files_list(ctx, a),
    "files_grep": lambda ctx, **a: _files_grep(ctx, a),
    "files_read": lambda ctx, **a: _files_read(ctx, a),
    "web_search": lambda ctx, **a: _web_search(ctx, a),
    "nexus_search": lambda ctx, **a: _nexus_search(ctx, a),
    "research": lambda ctx, **a: _research(ctx, a),
    "report_list": lambda ctx, **a: _report_list(ctx, a),
    "report_read": lambda ctx, **a: _report_read(ctx, a),
    "report_write": lambda ctx, **a: _report_write(ctx, a),
    "vault_write": lambda ctx, **a: _vault_write(ctx, a),
    "schedule_create": lambda ctx, **a: _schedule_create(ctx, a),
    "schedule_list": lambda ctx, **a: _schedule_list(ctx, a),
    "schedule_cancel": lambda ctx, **a: _schedule_cancel(ctx, a),
    "presentation_write": lambda ctx, **a: _presentation_write(ctx, a),
    "presentation_read": lambda ctx, **a: _presentation_read(ctx, a),
    "presentation_list": lambda ctx, **a: _presentation_list(ctx, a),
    "skill_create": lambda ctx, **a: _skill_create(ctx, a),
    "skill_list": lambda ctx, **a: _skill_list(ctx, a),
    "skill_read": lambda ctx, **a: _skill_read(ctx, a),
    "consult_frontier": lambda ctx, **a: _consult_frontier(ctx, a),
    "gmail_mailbox_stats": lambda ctx, **a: _gmail_mailbox_stats(ctx, a),
    "gmail_search": lambda ctx, **a: _gmail_search(ctx, a),
    "gmail_read_thread": lambda ctx, **a: _gmail_read_thread(ctx, a),
    "gmail_list_unread": lambda ctx, **a: _gmail_list_unread(ctx, a),
    "gmail_create_draft": lambda ctx, **a: _gmail_create_draft(ctx, a),
    "gmail_trash_thread": lambda ctx, **a: _gmail_trash_thread(ctx, a),
    "gmail_trash_message": lambda ctx, **a: _gmail_trash_message(ctx, a),
    "gmail_archive_thread": lambda ctx, **a: _gmail_archive_thread(ctx, a),
    "gmail_batch_trash": lambda ctx, **a: _gmail_batch_trash(ctx, a),
    "gmail_batch_archive": lambda ctx, **a: _gmail_batch_archive(ctx, a),
    "gmail_burndown_sweep": lambda ctx, **a: _gmail_burndown_sweep(ctx, a),
    "memory_write": lambda ctx, **a: memory_write_tool(
        str(a.get("text") or ""),
        str(a.get("source") or ""),
        doc_id=(str(a["id"]) if a.get("id") else None),
        service=default_retrieval_service(),
    ),
    "git_push": lambda ctx, **_a: _refuse_privileged("git_push"),
    "deploy": lambda ctx, **_a: _refuse_privileged("deploy"),
    "gh_pr_merge": lambda ctx, **_a: _refuse_privileged("gh_pr_merge"),
}


def _vault_of(ctx: ToolContext) -> MemoryVault:
    return MemoryVault(ctx.vault_root)


def _bounded_limit(value: object, default: int, cap: int) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, cap))


def _vault_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return _vault_of(ctx).list_files(
            str(args.get("prefix") or args.get("path") or ""),
            limit=_bounded_limit(args.get("limit"), 200, 200),
        )
    except VaultError as exc:
        raise ToolError(str(exc)) from exc


def _vault_grep(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return _vault_of(ctx).grep(
            str(args.get("query") or args.get("q") or ""),
            limit=_bounded_limit(args.get("limit"), 8, 20),
        )
    except VaultError as exc:
        raise ToolError(str(exc)) from exc


def _vault_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return _vault_of(ctx).read(str(args.get("path") or args.get("file") or ""))
    except VaultError as exc:
        raise ToolError(str(exc)) from exc


def _files_of(ctx: ToolContext) -> DocumentLibrary:
    return DocumentLibrary(ctx.files_root)


def _files_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return _files_of(ctx).list_files(
            str(args.get("prefix") or args.get("path") or ""),
            limit=_bounded_limit(args.get("limit"), 200, 200),
        )
    except FilesError as exc:
        raise ToolError(str(exc)) from exc


def _files_grep(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return _files_of(ctx).grep(
            str(args.get("query") or args.get("q") or ""),
            limit=_bounded_limit(args.get("limit"), 8, 20),
        )
    except FilesError as exc:
        raise ToolError(str(exc)) from exc


def _files_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return _files_of(ctx).read(str(args.get("path") or args.get("file") or ""))
    except FilesError as exc:
        raise ToolError(str(exc)) from exc


def _nexus_search(ctx: ToolContext, args: dict[str, Any]) -> str:
    """Search the Knowledge Nexus shelf with deep excerpts. Read-only."""
    del ctx
    query = str(args.get("query") or args.get("q") or "").strip()
    book = str(args.get("book") or args.get("title") or args.get("path") or "").strip()
    chapter = args.get("chapter")
    toc = bool(args.get("toc"))

    if not query and not book and not toc:
        raise ToolError("nexus_search needs a question about the library.")
    if query and len(query) < 3 and not book:
        raise ToolError("nexus_search needs a question about the library.")

    from .nexus_library import books_for_query, suggest_books
    from .nexus_study import extract_book_context, format_book_title, resolve_book_file

    # 1. Target a specific book if requested
    if book:
        resolved = resolve_book_file(book)
        if not resolved:
            hits = suggest_books(book, limit=1)
            if hits and hits[0].get("path"):
                resolved = resolve_book_file(str(hits[0]["path"]))

        if resolved:
            title = format_book_title(resolved.name)
            subquery = query
            if toc:
                subquery = "table of contents"
            elif chapter:
                subquery = f"chapter {chapter} {query}".strip()
            elif not subquery:
                subquery = "table of contents"

            context = extract_book_context(str(resolved), subquery, max_chars=4000)
            if context:
                return f'Knowledge Nexus book: "{title}"\n{context}'
            return f'Found "{title}" in Knowledge Nexus, but no matching excerpts found for "{subquery}".'
        return f'No Nexus book, paper, or course matched "{book}".'

    # 2. General library query: search catalog and ground with deep excerpts
    catalog_block = books_for_query(query, limit=3)
    if not catalog_block:
        return "No Nexus book, paper, or course matched that question."

    hits = suggest_books(query, limit=2, snippet_chars=700)
    if hits and hits[0].get("path"):
        top_hit = hits[0]
        top_path = str(top_hit["path"])
        excerpts = extract_book_context(top_path, query, max_chars=2500)
        if excerpts and "The title matches" not in excerpts:
            catalog_block += f"\n\nDeep Excerpts from top match ({top_hit['title']}):\n{excerpts}"

    return catalog_block



def _web_search(ctx: ToolContext, args: dict[str, Any]) -> str:
    if args.get("url") or args.get("href"):
        return "web_search does not open a URL from the question. Ask in words."
    try:
        return web_search(
            str(args.get("query") or args.get("q") or ""),
            opener=ctx.web_opener,
            resolve=ctx.web_resolve,
        )
    except WebLookupError as exc:
        raise ToolError(str(exc)) from exc


def _research(ctx: ToolContext, args: dict[str, Any]) -> str:
    if args.get("url") or args.get("href"):
        return "research does not open a URL from the question. Ask in words."
    query = str(args.get("query") or args.get("q") or "")
    try:
        brief, sources = research_pages(
            query,
            opener=ctx.web_opener,
            resolve=ctx.web_resolve,
        )
    except WebLookupError as exc:
        raise ToolError(str(exc)) from exc
    if not sources:
        return brief
    try:
        rel = ReportLibrary().add_dossier(str(args.get("name") or query), query, sources)
    except ReportError as exc:
        raise ToolError(str(exc)) from exc
    return brief + f"\ndossier: {rel}"


def _report_list(_ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return ReportLibrary().list_reports(limit=_bounded_limit(args.get("limit"), 100, 200))
    except ReportError as exc:
        raise ToolError(str(exc)) from exc


def _report_read(_ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return ReportLibrary().read(
            str(args.get("name") or args.get("path") or args.get("file") or ""),
            offset=_bounded_limit(args.get("offset"), 0, 48_000) if args.get("offset") else 0,
        )
    except ReportError as exc:
        raise ToolError(str(exc)) from exc


def _report_write(_ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return ReportLibrary().write(
            str(args.get("name") or args.get("path") or ""),
            str(args.get("body") or args.get("text") or ""),
        )
    except ReportError as exc:
        raise ToolError(str(exc)) from exc


def _vault_write(ctx: ToolContext, args: dict[str, Any]) -> str:
    category = str(args.get("category") or "facts")
    title = str(args.get("title") or "Untitled Note")
    content = str(args.get("content") or args.get("text") or args.get("body") or "")
    entry_type = str(args.get("entry_type") or args.get("type") or category)
    if not content.strip():
        raise ToolError("content is required for vault_write")
    try:
        return _vault_of(ctx).write_entry(category, title, content, entry_type=entry_type)
    except VaultError as exc:
        raise ToolError(str(exc)) from exc


def _schedule_create(ctx: ToolContext, args: dict[str, Any]) -> str:
    title = str(args.get("title") or args.get("name") or "").strip()
    if not title:
        raise ToolError("title is required for schedule_create")
    cron = str(args.get("cron") or args.get("schedule_cron") or args.get("schedule") or "").strip()
    if not cron:
        raise ToolError(
            "cron expression is required for schedule_create (e.g. '0 9 * * *' for daily 9am, '0 9 * * 1' for Monday 9am)"
        )
    try:
        parse_cron(cron)
    except CronError as exc:
        raise ToolError(
            f"invalid cron expression '{cron}': {exc}. Expected 5 fields: minute hour dom month dow"
        ) from exc

    instructions = str(
        args.get("instructions") or args.get("prompt") or args.get("system_prompt") or ""
    ).strip()
    agent = str(args.get("agent") or "personal").strip()

    store = default_agent_definition_store()
    definition = AgentDefinition.new(
        title=title,
        agent=agent,
        system_prompt=instructions or title,
        schedule_cron=cron,
        tools=["memory", "web", "files", "reports"],
        studio={
            "purpose": "second-brain" if agent == "personal" else "build",
            "instructions": instructions,
            "cron": cron,
        },
    )
    store.put(definition)
    return (
        f"schedule_create success: Scheduled '{definition.title}' (id: {definition.id}) with cron '{cron}' "
        f"for agent '{definition.agent}'. The daemon scheduler on the Mac mini will execute this task automatically."
    )


def _schedule_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    store = default_agent_definition_store()
    defs = [
        d
        for d in store.list(limit=_bounded_limit(args.get("limit"), 50, 100))
        if (d.schedule_cron or "").strip()
    ]
    if not defs:
        return "schedule_list: No recurring scheduled tasks found."
    lines = [f"schedule_list hits={len(defs)}:"]
    for d in defs:
        lines.append(f"- '{d.title}' (id={d.id}): cron='{d.schedule_cron}' agent='{d.agent}'")
    return "\n".join(lines)


def _schedule_cancel(ctx: ToolContext, args: dict[str, Any]) -> str:
    target = str(args.get("id") or args.get("title") or args.get("name") or "").strip()
    if not target:
        raise ToolError("id or title is required for schedule_cancel")
    store = default_agent_definition_store()
    found = None
    for d in store.list(limit=200):
        if d.id == target or d.title.lower() == target.lower():
            found = d
            break
    if not found:
        return f"schedule_cancel: No scheduled task matching '{target}' found."
    found.schedule_cron = ""
    store.put(found)
    return f"schedule_cancel success: Cancelled schedule for task '{found.title}' (id: {found.id})."


def _presentation_write(_ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("name") or args.get("title") or "deck").strip()
    title = str(args.get("title") or name).strip()
    content = str(
        args.get("content")
        or args.get("slides")
        or args.get("slides_markdown")
        or args.get("markdown")
        or args.get("body")
        or ""
    ).strip()
    if not content:
        raise ToolError("content/slides required for presentation_write")
    try:
        return PresentationLibrary().write(name, title, content)
    except PresentationError as exc:
        raise ToolError(str(exc)) from exc


def _presentation_read(_ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("name") or args.get("title") or "").strip()
    if not name:
        raise ToolError("name required for presentation_read")
    try:
        return PresentationLibrary().read(name)
    except PresentationError as exc:
        raise ToolError(str(exc)) from exc


def _presentation_list(_ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return PresentationLibrary().list_presentations(
            limit=_bounded_limit(args.get("limit"), 50, 100)
        )
    except PresentationError as exc:
        raise ToolError(str(exc)) from exc


def _skill_create(_ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("name") or args.get("title") or "").strip()
    if not name:
        raise ToolError("name is required for skill_create")
    desc = str(args.get("description") or args.get("desc") or name).strip()
    steps = str(
        args.get("steps") or args.get("procedure") or args.get("instructions") or ""
    ).strip()
    if not steps:
        raise ToolError("steps or procedure required for skill_create")
    try:
        return SkillLibrary().create(name, desc, steps)
    except SkillError as exc:
        raise ToolError(str(exc)) from exc


def _skill_list(_ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        return SkillLibrary().list_skills(limit=_bounded_limit(args.get("limit"), 50, 100))
    except SkillError as exc:
        raise ToolError(str(exc)) from exc


def _skill_read(_ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("name") or args.get("skill") or "").strip()
    if not name:
        raise ToolError("name is required for skill_read")
    try:
        return SkillLibrary().read(name)
    except SkillError as exc:
        raise ToolError(str(exc)) from exc


def _consult_frontier(ctx: ToolContext, args: dict[str, Any]) -> str:
    task = str(args.get("task") or args.get("prompt") or "").strip()
    context = str(args.get("context") or args.get("data") or "").strip()
    backend = str(args.get("backend") or "").strip().lower()
    model = str(args.get("model") or "").strip()

    if not task:
        raise ToolError("task is required for consult_frontier")

    router = getattr(ctx, "model_router", None)
    if router is None:
        from .model_router import build_router_from_settings

        router = build_router_from_settings()

    providers = router.list_providers()
    enabled_cloud = [p for p in providers if p.get("enabled") and p.get("billing_class") == "usage_billed_api"]

    if not enabled_cloud:
        from .secrets_store import default_secret_store

        store = getattr(router, "secret_store", None) or default_secret_store()
        if not store.usage_billed_authorized():
            return "Frontier models are disabled until authorized on /secrets (ADR 0038). Using local synthesis."
        return "No cloud provider keys configured on /secrets. Please configure an OpenAI, Anthropic, or Gemini key."

    target_provider = None
    if backend:
        target_provider = next((p for p in enabled_cloud if p["id"] == backend), None)
    if not target_provider:
        for preferred in ["openai", "anthropic", "gemini"]:
            target_provider = next((p for p in enabled_cloud if p["id"] == preferred), None)
            if target_provider:
                break
    if not target_provider:
        target_provider = enabled_cloud[0]

    chosen_backend = target_provider["id"]
    chosen_model = model or (target_provider.get("models") or [""])[0]

    full_prompt = task
    if context:
        full_prompt = f"Context and data gathered locally by agent:\n{context}\n\nTask for frontier model:\n{task}"

    from .model_router import CompletionRequest

    try:
        resp = router.complete(
            CompletionRequest(
                model=chosen_model,
                prompt=full_prompt,
                backend=chosen_backend,
                system=(
                    "You are the frontier intelligence component of a hybrid AI agent workflow. "
                    "Analyze the local context gathered by the local agent and deliver high-level, "
                    "flawless strategic analysis, slide deck content, or executive synthesis."
                ),
            )
        )
        return (
            f"--- Frontier Consultation Result ({chosen_backend} :: {resp.model}) ---\n"
            f"{resp.text}\n"
            f"--- End Frontier Result ---"
        )
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Frontier consultation failed: {exc}") from exc


def _gmail_search(_ctx: ToolContext, args: dict[str, Any]) -> str:
    query = str(args.get("query") or args.get("q") or "").strip()
    limit = _bounded_limit(args.get("limit") or args.get("max_results"), 5, 20)
    from .gmail import GmailClient, format_threads_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        threads = client.search_threads(query=query, limit=limit)
        return format_threads_markdown(threads)
    except Exception as exc:
        return f"Gmail search error: {exc}"


def _gmail_read_thread(_ctx: ToolContext, args: dict[str, Any]) -> str:
    thread_id = str(args.get("thread_id") or args.get("id") or "").strip()
    if not thread_id:
        raise ToolError("gmail_read_thread requires a thread_id.")
    from .gmail import GmailClient, format_single_thread_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        thread = client.get_thread(thread_id)
        return format_single_thread_markdown(thread)
    except Exception as exc:
        return f"Gmail error reading thread {thread_id}: {exc}"


def _gmail_mailbox_stats(_ctx: ToolContext, _args: dict[str, Any]) -> str:
    from .gmail import GmailClient, format_mailbox_stats_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        stats = client.get_mailbox_stats()
        return format_mailbox_stats_markdown(stats)
    except Exception as exc:
        return f"Gmail mailbox stats error: {exc}"


def _gmail_list_unread(_ctx: ToolContext, args: dict[str, Any]) -> str:
    limit = _bounded_limit(args.get("limit") or args.get("max_results"), 5, 20)
    from .gmail import GmailClient, format_threads_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        threads = client.list_unread(limit=limit)
        return format_threads_markdown(threads)
    except Exception as exc:
        return f"Gmail list unread error: {exc}"


def _gmail_create_draft(_ctx: ToolContext, args: dict[str, Any]) -> str:
    to = str(args.get("to") or args.get("recipient") or "").strip()
    subject = str(args.get("subject") or "").strip()
    body = str(args.get("body") or args.get("content") or "").strip()
    if not to or not subject or not body:
        raise ToolError("gmail_create_draft requires 'to', 'subject', and 'body'.")
    from .gmail import GmailClient

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.create_draft(to=to, subject=subject, body=body)
        return (
            f"Draft created in Gmail successfully!\n"
            f"- **To**: {to}\n"
            f"- **Subject**: {subject}\n"
            f"- **Draft ID**: `{res.get('draft_id')}`\n"
            f"- **Status**: Saved in Gmail Drafts for Steven's approval. (Emails are never sent automatically)."
        )
    except Exception as exc:
        return f"Gmail create draft error: {exc}"


def _observer_mode_guard(tool_name: str) -> str | None:
    try:
        from .steward import get_autonomy_mode

        if get_autonomy_mode() == "observer":
            return (
                f"Blocked: `{tool_name}` is disabled because Steward is in Observer (read-only) mode. "
                "Switch to Co-Pilot or Guardian to permit mailbox changes."
            )
    except Exception:
        pass
    return None


def _gmail_trash_thread(_ctx: ToolContext, args: dict[str, Any]) -> str:
    if blocked := _observer_mode_guard("gmail_trash_thread"):
        return blocked
    thread_id = str(args.get("thread_id") or args.get("id") or "").strip()
    if not thread_id:
        raise ToolError("gmail_trash_thread requires a thread_id.")
    from .gmail import GmailClient

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.trash_thread(thread_id)
        return (
            f"Thread `{thread_id}` has been moved to Gmail Trash.\n"
            f"- **Status**: Trashed (recoverable for 30 days in Gmail Trash)\n"
            f"- **Thread ID**: `{res.get('thread_id')}`"
        )
    except Exception as exc:
        return f"Gmail error trashing thread {thread_id}: {exc}"


def _gmail_trash_message(_ctx: ToolContext, args: dict[str, Any]) -> str:
    if blocked := _observer_mode_guard("gmail_trash_message"):
        return blocked
    message_id = str(args.get("message_id") or args.get("id") or "").strip()
    if not message_id:
        raise ToolError("gmail_trash_message requires a message_id.")
    from .gmail import GmailClient

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.trash_message(message_id)
        return (
            f"Message `{message_id}` has been moved to Gmail Trash.\n"
            f"- **Status**: Trashed (recoverable for 30 days in Gmail Trash)\n"
            f"- **Message ID**: `{res.get('message_id')}`\n"
            f"- **Thread ID**: `{res.get('thread_id')}`"
        )
    except Exception as exc:
        return f"Gmail error trashing message {message_id}: {exc}"


def _gmail_archive_thread(_ctx: ToolContext, args: dict[str, Any]) -> str:
    if blocked := _observer_mode_guard("gmail_archive_thread"):
        return blocked
    thread_id = str(args.get("thread_id") or args.get("id") or "").strip()
    if not thread_id:
        raise ToolError("gmail_archive_thread requires a thread_id.")
    from .gmail import GmailClient

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.archive_thread(thread_id)
        return (
            f"Thread `{thread_id}` has been archived.\n"
            f"- **Status**: Archived (removed from Inbox, retained in All Mail)\n"
            f"- **Thread ID**: `{res.get('thread_id')}`"
        )
    except Exception as exc:
        return f"Gmail error archiving thread {thread_id}: {exc}"


def _gmail_batch_trash(_ctx: ToolContext, args: dict[str, Any]) -> str:
    if blocked := _observer_mode_guard("gmail_batch_trash"):
        return blocked
    query = str(args.get("query") or args.get("q") or "").strip()
    if not query:
        raise ToolError("gmail_batch_trash requires a search query (e.g. 'from:notifications@github.com' or 'is:unread category:promotions').")
    limit = _bounded_limit(args.get("limit") or args.get("max_threads"), 25, 250)
    from .gmail import GmailClient, format_batch_result_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.batch_trash_threads(query=query, limit=limit)
        return format_batch_result_markdown(res, action="trashed")
    except Exception as exc:
        return f"Gmail batch trash error for '{query}': {exc}"


def _gmail_batch_archive(_ctx: ToolContext, args: dict[str, Any]) -> str:
    if blocked := _observer_mode_guard("gmail_batch_archive"):
        return blocked
    query = str(args.get("query") or args.get("q") or "").strip()
    if not query:
        raise ToolError("gmail_batch_archive requires a search query (e.g. 'is:unread category:promotions').")
    limit = _bounded_limit(args.get("limit") or args.get("max_threads"), 25, 250)
    from .gmail import GmailClient, format_batch_result_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.batch_archive_threads(query=query, limit=limit)
        return format_batch_result_markdown(res, action="archived")
    except Exception as exc:
        return f"Gmail batch archive error for '{query}': {exc}"


def _gmail_burndown_sweep(_ctx: ToolContext, args: dict[str, Any]) -> str:
    if blocked := _observer_mode_guard("gmail_burndown_sweep"):
        return blocked
    target_unread = int(args.get("target_unread", 500))
    max_batches = int(args.get("max_batches", 5))
    batch_size = int(args.get("batch_size", 500))
    from .gmail import GmailClient, format_burndown_result_markdown

    client = GmailClient()
    if not client.has_token():
        return "Gmail is not authorized yet. Run `./scripts/auth-gmail.sh` on the control plane to connect your Google account."
    try:
        res = client.burndown_sweep(target_unread=target_unread, max_batches=max_batches, batch_size=batch_size)
        return format_burndown_result_markdown(res)
    except Exception as exc:
        return f"Gmail autonomous burndown sweep error: {exc}"



def execute_allowed_tool(
    name: str,
    args: dict[str, Any],
    *,
    allowed_tools: list[str],
    approved_tools: set[str],
    ctx: ToolContext | None = None,
) -> ToolResult:
    effective_allowed = list(allowed_tools)
    if name in approved_tools and name not in effective_allowed:
        effective_allowed.append(name)
    if name not in effective_allowed:
        if name in WRITE_TOOLS:
            return ToolResult(
                name=name,
                ok=False,
                observation=f"write tool denied in read-only harness: {name}",
                denied=True,
            )
        return ToolResult(name=name, ok=False, observation=f"tool not allowed: {name}", denied=True)
    if requires_approval(name, effective_allowed, approved_tools):
        return ToolResult(
            name=name,
            ok=False,
            observation=f"tool requires approval: {name}",
            denied=True,
        )
    mcp = parse_mcp_tool_name(name)
    if mcp is not None:
        server_id, tool = mcp
        server = get_local_server(server_id)
        declared = [item["name"] for item in (server or {}).get("capabilities") or []]
        if declared and tool not in declared:
            return ToolResult(
                name=name,
                ok=False,
                observation=f"MCP tool {tool!r} is not declared on {server_id!r}",
                denied=True,
            )
        if capability_needs_approval(server_id, tool) and name not in approved_tools:
            return ToolResult(
                name=name,
                ok=False,
                observation=f"tool requires approval: {name}",
                denied=True,
            )
        try:
            result = call_mcp_tool(server_id, tool, args or {})
        except Exception as exc:  # noqa: BLE001
            return ToolResult(name=name, ok=False, observation=str(exc))
        return ToolResult(
            name=name,
            ok=bool(result.get("ok")),
            observation=str(result.get("observation") or ""),
            denied=bool(result.get("denied")),
        )
    if name not in _HANDLERS:
        return ToolResult(name=name, ok=False, observation=f"unknown tool: {name}", denied=True)
    ctx = ctx or build_tool_context()
    try:
        text = _HANDLERS[name](ctx, **(args or {}))
        return ToolResult(name=name, ok=True, observation=text)
    except ToolError as exc:
        return ToolResult(name=name, ok=False, observation=str(exc))


def tool_needs_human_gate(
    name: str,
    allowed_tools: list[str],
    approved_tools: set[str],
    privileged_tools: list[str] | None = None,
) -> bool:
    if name in approved_tools:
        return False
    privileged_tools = privileged_tools or []
    if is_privileged(name) or name in privileged_tools:
        return True
    if name not in allowed_tools:
        return False  # hard deny, not a human gate
    return requires_approval(name, allowed_tools, approved_tools)
