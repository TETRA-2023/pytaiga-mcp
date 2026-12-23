"""Tools that act on several item types, selected by an entity_type argument."""

import logging
from collections import Counter
from typing import Any, Dict, List, Optional, Union

from src.server import app, core, resolve
from src.taiga_client import TaigaNotFoundError

logger = logging.getLogger(__name__)


@app.tool(
    "assign_item",
    description=(
        "Assign a user story, task, issue, or epic to a team member by email or full name. "
        "The `username` parameter name is historical — Taiga memberships expose no "
        "username, so pass an email address or the member's full name. "
        "entity_type: 'story' (default), 'task', 'issue', or 'epic'. "
        "ref is the item ref number. project accepts slug or ID."
    ),
)
def assign_item(
    project: Union[str, int],
    ref: int,
    username: str,
    entity_type: str = "story",
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    actual_session_id = core._get_session_id(session_id)
    client = core._get_authenticated_client(actual_session_id)

    def do_assign():
        proj, current, segment = resolve._resolve_item_by_ref(client, project, entity_type, ref)
        user_id = resolve._resolve_user(client, proj["id"], username, actual_session_id)

        result = client.api.patch(
            f"/{segment}/{current['id']}",
            json={"version": current["version"], "assigned_to": user_id},
        )
        return {
            "ref": ref,
            "entity_type": entity_type,
            "assigned_to": (result.get("assigned_to_extra_info") or {}).get("full_name_display")
            or username,
        }

    return core._execute_taiga_operation(
        "assign_item", do_assign, f"{entity_type} #{ref} in {project}"
    )


# Filters each list_items entity_type accepts. Taiga silently ignores a query
# param it doesn't know, so an unsupported filter must be rejected here, not
# passed through (it would return the unfiltered list). Each one is verified on
# real Taiga (tests/test_integration.py; the issue filters by
# test_list_issues_filters_on_real_taiga). Taiga IGNORES `is_blocked`, so
# `blocked` is applied here, after the read; a list of statuses goes as the
# comma-separated IDs Taiga's status filter takes; modified_before is
# `modified_date__lt`. Taiga has no due-date filter: `due_before` is applied here
# too. Issue filters checked against taiga-back's IssuesViewSet
# (StatusesFilter, AssignedToFilter, TagsFilter, IssueTypesFilter,
# PrioritiesFilter, SeveritiesFilter, ModifiedDateFilter, status__is_closed).
_LIST_FILTERS = {
    "story": {
        "status",
        "sprint",
        "epic",
        "tags",
        "assignee",
        "closed",
        "blocked",
        "modified_before",
        "due_before",
    },
    "task": {"status", "assignee", "story", "closed", "blocked", "modified_before", "due_before"},
    "issue": {
        "status",
        "assignee",
        "tags",
        "closed",
        "blocked",
        "modified_before",
        "due_before",
        "issue_type",
        "priority",
        "severity",
    },
    "epic": {"status", "assignee", "blocked"},
    "sprint": {"status"},
}

# list_items refuses a result whose text exceeds this many characters (the
# client would refuse it inline anyway), like get_project_activity's guard.
_LIST_MAX_CHARS = core._MAX_RESULT_CHARS


def _rows_size(rows: List[Dict[str, Any]]) -> int:
    return core._text_size(rows)


def _guard_size(rows: List[Dict[str, Any]], entity_type: str) -> List[Dict[str, Any]]:
    """Return rows, or refuse them with what would narrow the list. A cut list
    would read as complete (a missing blocked task looks unblocked), so the
    guard never truncates."""
    size = _rows_size(rows)
    if size <= _LIST_MAX_CHARS:
        return rows
    by_status = Counter(str(r.get("status")) for r in rows)
    breakdown = ", ".join(f"{name} {n}" for name, n in by_status.most_common())
    blocked = sum(1 for r in rows if r.get("is_blocked"))
    narrow = sorted(_LIST_FILTERS[entity_type])
    raise ValueError(
        f"list_items: {len(rows)} {entity_type} rows ({size:,} characters) exceed the "
        f"{_LIST_MAX_CHARS:,}-character limit; nothing returned. By status: {breakdown}; "
        f"blocked: {blocked}. Narrow with: {', '.join(narrow)} "
        f"(status takes a list of names)."
    )


# structured_output=False: with an output schema FastMCP sends the rows twice
# (text blocks + structuredContent). The text blocks alone carry them, and the
# size guard measures those.
@app.tool(
    "list_items",
    structured_output=False,
    description=(
        "List every user story, task, issue, epic, or sprint of a project, with optional "
        "filters. entity_type: 'story' (default; ALL stories, sprint-assigned ones included — "
        "browse_backlog returns only those in no sprint), 'task', 'issue', 'epic', or 'sprint'. "
        "Filters by type — story: status, sprint (name or ID), epic (ref), "
        "tags (comma-separated), assignee (email/full name), closed (true/false), blocked, "
        "modified_before, due_before; "
        "task: status, assignee, story (parent story ref), closed (true/false), blocked, "
        "modified_before, due_before; issue: status, assignee, tags, closed, blocked, "
        "modified_before, due_before, "
        "issue_type, priority, severity; epic: status, assignee, blocked; sprint: status "
        "'open' or 'closed'. status, issue_type, priority and severity take a name or a "
        "list of names (any of them matches). "
        "blocked=true keeps only blocked items, false only unblocked ones. "
        "modified_before (ISO date or datetime; a date or a time without offset is UTC) "
        "keeps items last modified before that moment, e.g. 'In progress' untouched for a "
        "week. due_before (YYYY-MM-DD) keeps items with a due date strictly before that day; "
        "items without one are left out (due_before='9999-12-31': every item with a due date). "
        "closed goes by the item's status; a story row's is_closed is Taiga's own flag, also "
        "true when all its tasks are closed. Open stories due before a day: closed=false, "
        "due_before=<day>. A filter that does not apply to the type is an error. Story, task, issue and "
        "epic rows carry modified_date, and blocked_note when blocked; story, task and issue "
        "rows carry due_date when one is set. Issue rows carry "
        "type, priority and severity names (issues sit in no epic). Story rows carry epics "
        "[{ref, subject, domain}] (plus project for an epic of another project); task rows "
        "carry their parent story's epics the same way ([] when the task has no story). "
        "domain is true for an epic tagged `domain`, false for an initiative epic. "
        "history=True (story, task and issue) adds status_since (when the current status "
        "was entered; the creation date if it never changed) and blocked_since (when the "
        "item was last blocked; null when not blocked), read from each row's history: one "
        "read per row, so it is refused above 100 rows (about 4 s for 100); filter first, "
        "e.g. status='Needs Info' or blocked=true. A result over 50,000 "
        "characters is refused with an error giving the row count, a breakdown by status "
        "and the filters to narrow it; it is never cut. project accepts slug or ID."
    ),
)
def list_items(
    project: Union[str, int],
    entity_type: str = "story",
    status: Optional[Union[str, List[str]]] = None,
    sprint: Optional[Union[str, int]] = None,
    epic: Optional[int] = None,
    tags: Optional[str] = None,
    assignee: Optional[str] = None,
    story: Optional[int] = None,
    closed: Optional[bool] = None,
    blocked: Optional[bool] = None,
    modified_before: Optional[str] = None,
    due_before: Optional[str] = None,
    issue_type: Optional[Union[str, List[str]]] = None,
    priority: Optional[Union[str, List[str]]] = None,
    severity: Optional[Union[str, List[str]]] = None,
    history: bool = False,
    session_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if entity_type not in _LIST_FILTERS:
        raise ValueError(
            f"Invalid entity_type '{entity_type}'. Must be one of: {', '.join(_LIST_FILTERS)}."
        )
    if history and entity_type not in ("story", "task", "issue"):
        raise ValueError("history=True applies to entity_type 'story', 'task' or 'issue' only.")
    given = {
        name
        for name, value in (
            ("status", status),
            ("sprint", sprint),
            ("epic", epic),
            ("tags", tags),
            ("assignee", assignee),
            ("story", story),
            ("closed", closed),
            ("blocked", blocked),
            ("modified_before", modified_before),
            ("due_before", due_before),
            ("issue_type", issue_type),
            ("priority", priority),
            ("severity", severity),
        )
        if value is not None
    }
    unsupported = given - _LIST_FILTERS[entity_type]
    if unsupported:
        raise ValueError(
            f"Filter(s) {sorted(unsupported)} do not apply to entity_type '{entity_type}'. "
            f"Supported: {sorted(_LIST_FILTERS[entity_type])}."
        )
    before = (
        resolve._parse_moment(modified_before, "modified_before")
        if modified_before is not None
        else None
    )
    if due_before is not None:
        resolve._check_day(due_before, "due_before")
    actual_session_id = core._get_session_id(session_id)
    client = core._get_authenticated_client(actual_session_id)

    def keep(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if blocked is not None:
            rows = [r for r in rows if bool(r.get("is_blocked")) == blocked]
        return _guard_size(rows, entity_type)

    def dated(segment: str, items: List[Dict[str, Any]], rows: List[Dict[str, Any]]):
        # rows[i] is items[i]'s row, both already filtered and size-checked.
        if not history:
            return rows
        if len(items) > resolve._HISTORY_ROWS_MAX:
            by_status = Counter(str(r.get("status")) for r in rows)
            breakdown = ", ".join(f"{name} {n}" for name, n in by_status.most_common())
            raise ValueError(
                f"list_items: history=True needs one history read per row and {len(rows)} "
                f"{entity_type} rows match, over the {resolve._HISTORY_ROWS_MAX}-row limit "
                f"for history; nothing returned. By status: {breakdown}. Narrow with: "
                f"{', '.join(sorted(_LIST_FILTERS[entity_type]))}, or drop history=True."
            )
        dates = resolve._history_dates(client, segment, items)
        for item, row in zip(items, rows):
            row.update(dates[item["id"]])
        return _guard_size(rows, entity_type)

    def matching(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # The filters Taiga lacks, applied to raw items BEFORE their epics are read.
        if blocked is not None:
            items = [i for i in items if bool(i.get("is_blocked")) == blocked]
        if due_before is not None:  # ISO days compare as text
            items = [i for i in items if i.get("due_date") and i["due_date"] < due_before]
        return items

    def do_list():
        proj = resolve._resolve_project(client, project)
        project_id = proj["id"]
        filters: Dict[str, Any] = {}

        if entity_type == "sprint":
            if status is not None:
                if not isinstance(status, str) or status.lower() not in ("open", "closed"):
                    raise ValueError("Sprint status must be 'open' or 'closed'.")
                filters["closed"] = status.lower() == "closed"
            sprints = client.list_resources("milestones", project_id=project_id, **filters)
            return _guard_size([resolve._sprint_summary(m) for m in sprints], entity_type)

        if entity_type == "epic":
            if status is not None:
                filters["status"] = resolve._resolve_statuses(
                    client, project_id, "epic", status, actual_session_id
                )
            if assignee is not None:
                filters["assigned_to"] = resolve._resolve_user(
                    client, project_id, assignee, actual_session_id
                )
            epics = client.list_resources("epics", project_id=project_id, **filters)
            return keep([resolve._epic_summary(e) for e in epics])

        if entity_type == "issue":
            if status is not None:
                filters["status"] = resolve._resolve_statuses(
                    client, project_id, "issue", status, actual_session_id
                )
            if assignee is not None:
                filters["assigned_to"] = resolve._resolve_user(
                    client, project_id, assignee, actual_session_id
                )
            if tags is not None:
                filters["tags"] = tags
            if closed is not None:
                filters["status__is_closed"] = closed
            for param, attr, value in (
                ("type", "type", issue_type),
                ("priority", "priority", priority),
                ("severity", "severity", severity),
            ):
                if value is not None:
                    filters[param] = resolve._resolve_issue_attributes(
                        client, project_id, attr, value, actual_session_id
                    )
            if before is not None:
                filters["modified_date__lt"] = before.isoformat()
            issues = matching(client.list_resources("issues", project_id=project_id, **filters))
            rows = [
                {
                    **resolve._issue_summary(i, client, project_id, actual_session_id),
                    **resolve._activity_fields(i),
                }
                for i in issues
            ]
            return dated("issues", issues, keep(rows))

        parents: Dict[Any, Dict[str, Any]] = {}
        if entity_type == "task":
            if status is not None:
                filters["status"] = resolve._resolve_statuses(
                    client, project_id, "task", status, actual_session_id
                )
            if assignee is not None:
                filters["assigned_to"] = resolve._resolve_user(
                    client, project_id, assignee, actual_session_id
                )
            if story is not None:
                parent = resolve._get_by_ref(client, "userstories", story, project_id)
                if not parent:
                    raise ValueError(f"User story #{story} not found in '{proj['slug']}'.")
                filters["user_story"] = parent["id"]
                parents[parent["id"]] = parent
            if closed is not None:
                filters["status__is_closed"] = closed
        else:
            filters = resolve._story_filters(
                client,
                proj,
                actual_session_id,
                status=status,
                assignee=assignee,
                epic=epic,
                tags=tags,
            )
            if closed is not None:
                filters["status__is_closed"] = closed
            if sprint is not None:
                filters["milestone"] = resolve._resolve_sprint(client, project_id, sprint)["id"]
        if before is not None:
            filters["modified_date__lt"] = before.isoformat()

        if entity_type == "task":
            tasks = matching(client.list_resources("tasks", project_id=project_id, **filters))
            parents = resolve._parent_stories(client, project_id, tasks, parents)
            domains = resolve._epic_domains(client, project_id, list(parents.values()))
            rows = []
            for t in tasks:
                row = resolve._task_summary(t)
                parent = parents.get(t.get("user_story"))
                row["epics"] = resolve._epic_links(parent, domains) if parent else []
                rows.append(row)
            return dated("tasks", tasks, keep(rows))
        stories = matching(client.list_resources("user_stories", project_id=project_id, **filters))
        domains = resolve._epic_domains(client, project_id, stories)
        return dated(
            "userstories", stories, keep([resolve._story_summary(s, domains) for s in stories])
        )

    return core._execute_taiga_operation("list_items", do_list, f"{entity_type} list in {project}")


# entity_type -> (REST segment, how the item is identified). Behaviour on delete,
# measured on a live Taiga 6 (2026-10-22), is stated in the tool description.
_DELETE_TYPES = {
    **{t: (segment, "ref") for t, segment in resolve._ENTITY_PATH_MAP.items()},
    "sprint": ("milestones", "name"),
    "wiki": ("wiki", "slug"),
}


def _is_ref(value: Any) -> bool:
    """A ref number: a non-bool int, or a string of digits."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, str) and value.isdigit())


@app.tool(
    "delete_item",
    description=(
        "PERMANENTLY delete one item — Taiga has no undo. "
        "entity_type: 'story', 'task', 'issue', 'epic' (identified by ref number), "
        "'sprint' (name or ID), or 'wiki' (page slug). What else is affected: "
        "deleting a story ALSO DELETES ITS TASKS; deleting a sprint keeps its stories and "
        "tasks (they return to the backlog); deleting an epic keeps its stories (only the "
        "links go). Returns what was deleted (subject, sprint name or wiki slug) so a wrong "
        "ref is visible at once. project accepts slug or ID."
    ),
)
def delete_item(
    project: Union[str, int],
    entity_type: str,
    ref_or_name: Union[int, str],
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    if entity_type not in _DELETE_TYPES:
        raise ValueError(
            f"Invalid entity_type '{entity_type}'. Must be one of: {', '.join(_DELETE_TYPES)}."
        )
    segment, key = _DELETE_TYPES[entity_type]
    if key == "ref" and not _is_ref(ref_or_name):
        raise ValueError(f"A {entity_type} is identified by its ref number, got {ref_or_name!r}.")
    actual_session_id = core._get_session_id(session_id)
    client = core._get_authenticated_client(actual_session_id)

    def do_delete():
        proj = resolve._resolve_project(client, project)
        project_id = proj["id"]

        if key == "ref":
            ref = int(ref_or_name)
            item = resolve._get_by_ref(client, segment, ref, project_id)
            if not item:
                raise ValueError(
                    f"{entity_type.capitalize()} #{ref} not found in '{proj['slug']}'."
                )
            deleted = {"ref": ref, "subject": item.get("subject")}
        elif key == "name":
            item = resolve._resolve_sprint(client, project_id, ref_or_name)
            deleted = {"name": item.get("name")}
        else:
            try:
                item = client.api.get(
                    "/wiki/by_slug", params={"slug": ref_or_name, "project": project_id}
                )
            except TaigaNotFoundError:
                item = None
            if not item:
                raise ValueError(f"Wiki page '{ref_or_name}' not found in '{proj['slug']}'.")
            deleted = {"slug": item.get("slug")}

        client.api.delete(f"/{segment}/{item['id']}")
        logger.info(f"Deleted {entity_type} {deleted} (id {item['id']}) in {proj['slug']}")
        return {"status": "deleted", "entity_type": entity_type, "id": item["id"], **deleted}

    return core._execute_taiga_operation(
        "delete_item", do_delete, f"{entity_type} {ref_or_name!r} in {project}"
    )
