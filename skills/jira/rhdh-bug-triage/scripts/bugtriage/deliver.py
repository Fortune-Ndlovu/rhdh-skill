"""Authorized Jira delivery for a finished triage run.

This is the write half of the skill. It adds the planned labels through
``acli``, refreshes the local drafts so the comment states the verified label
result, posts the reviewed ADF comment, and performs the recorded transition.

Delivery is idempotent: a receipt in ``01-triage/audit/delivery.json`` records
the posted comment ID and the digest of the ADF that was posted. Repeating a
run updates the same comment instead of posting a duplicate.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from .site import jira_site


class DeliveryError(RuntimeError):
    """A Jira write failed; the caller reports it instead of pretending success."""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_acli(args, timeout: int = 180) -> str:
    try:
        completed = subprocess.run(
            ["acli", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as error:
        raise DeliveryError("acli is not on PATH") from error
    except subprocess.TimeoutExpired as error:
        raise DeliveryError(f"acli timed out after {timeout}s") from error
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "").strip()
        raise DeliveryError(message or f"acli exited {completed.returncode}")
    return completed.stdout


def _json(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _first_issue(document) -> dict:
    if isinstance(document, list):
        return document[0] if document else {}
    if isinstance(document, dict):
        for name in ("issues", "values"):
            rows = document.get(name)
            if isinstance(rows, list):
                return rows[0] if rows else {}
        if "key" in document or "fields" in document:
            return document
    return {}


def issue_fields(key: str, fields: str) -> dict:
    document = _json(_run_acli(["jira", "workitem", "view", key, "--fields", fields, "--json"]))
    return (_first_issue(document) or {}).get("fields") or {}


def issue_labels(key: str) -> list[str]:
    labels = issue_fields(key, "labels").get("labels") or []
    return [str(label) for label in labels]


def issue_status(key: str) -> str:
    status = issue_fields(key, "status").get("status") or {}
    return str(status.get("name") or "")


def add_labels(key: str, labels: list[str]) -> None:
    """Add labels without removing the ones already on the issue."""
    if not labels:
        return
    payload = {"issues": [key], "labelsToAdd": labels}
    with NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(payload, handle)
        path = handle.name
    try:
        _run_acli(["jira", "workitem", "edit", "--from-json", path, "--yes", "--json"])
    except DeliveryError:
        # Older acli builds do not accept partial --from-json documents. The
        # labels flag replaces the set, so send the current labels as well.
        combined = sorted(set(issue_labels(key)) | set(labels))
        _run_acli(
            [
                "jira",
                "workitem",
                "edit",
                "--key",
                key,
                "--labels",
                ",".join(combined),
                "--yes",
                "--json",
            ]
        )
    finally:
        os.unlink(path)


def _comment_id(document) -> str:
    if not isinstance(document, dict):
        return ""
    for name in ("id", "commentId"):
        value = document.get(name)
        if value:
            return str(value)
    comment = document.get("comment")
    if isinstance(comment, dict) and comment.get("id"):
        return str(comment["id"])
    for name in ("comments", "values"):
        rows = document.get(name)
        if isinstance(rows, list) and rows and isinstance(rows[-1], dict):
            if rows[-1].get("id"):
                return str(rows[-1]["id"])
    return ""


def _marker_comment_id(key: str) -> str:
    """Find this skill's newest comment by its triage reference marker."""
    document = _json(_run_acli(["jira", "workitem", "comment", "list", "--key", key, "--json"]))
    rows = (document or {}).get("comments") if isinstance(document, dict) else document
    if not isinstance(rows, list):
        return ""
    found = ""
    for row in rows:
        if not isinstance(row, dict):
            continue
        body = row.get("body") or ""
        if isinstance(body, dict):
            body = json.dumps(body)
        if re.search(r"(?:rhdh-bug-triage:v1:|v1:)[a-f0-9]{64}\b", str(body)):
            found = str(row.get("id") or "")
    return found


def _sanitize_adf(document):
    """Drop local file links; Jira cannot resolve a relative review-bundle path."""

    def walk(node):
        if isinstance(node, dict):
            marks = node.get("marks")
            if isinstance(marks, list):
                node["marks"] = [
                    mark
                    for mark in marks
                    if not (
                        isinstance(mark, dict)
                        and mark.get("type") == "link"
                        and not str((mark.get("attrs") or {}).get("href") or "").startswith(
                            ("http://", "https://")
                        )
                    )
                ]
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(document)
    return document


def _adf_payload(adf_path: Path) -> bytes:
    document = json.loads(Path(adf_path).read_text())
    if document.get("type") != "doc":
        raise DeliveryError(f"{adf_path} is not an ADF document")
    return json.dumps(_sanitize_adf(document)).encode()


def _write_temp(payload: bytes) -> str:
    with NamedTemporaryFile("wb", suffix=".adf.json", delete=False) as handle:
        handle.write(payload)
        return handle.name


def post_comment(key: str, adf_path: Path) -> str:
    """Post the ADF document and return the created comment ID when available."""
    payload = _adf_payload(adf_path)
    path = _write_temp(payload)
    try:
        output = _run_acli(
            ["jira", "workitem", "comment", "create", "--key", key, "--body-file", path, "--json"]
        )
    finally:
        os.unlink(path)
    comment_id = _comment_id(_json(output))
    comment_id = comment_id or _marker_comment_id(key)
    if not comment_id:
        raise DeliveryError(
            f"the comment on {key} was not found after posting; check the issue before retrying"
        )
    return comment_id


def update_comment(key: str, comment_id: str, adf_path: Path) -> None:
    path = _write_temp(_adf_payload(adf_path))
    try:
        _run_acli(
            [
                "jira",
                "workitem",
                "comment",
                "update",
                "--key",
                key,
                "--id",
                str(comment_id),
                "--body-adf",
                path,
            ]
        )
    finally:
        os.unlink(path)


def transition(key: str, status: str) -> None:
    _run_acli(
        ["jira", "workitem", "transition", "--key", key, "--status", status, "--yes", "--json"]
    )


def apply_run(
    run: Path,
    results: Path,
    *,
    only: list[str] | None = None,
    do_transition: bool = True,
    transition_status: str = "In Review",
    refresh=None,
) -> dict:
    """Deliver every eligible case in a finished run and return a summary."""
    run, results = Path(run), Path(results)
    cases = json.loads((run / "run.json").read_text())["cases"]
    selected = [key for key in cases if not only or key in only]
    unknown = sorted(set(only or []) - set(cases))
    if unknown:
        raise DeliveryError("not in this run: " + ", ".join(unknown))

    receipt_path = run / "01-triage/audit/delivery.json"
    receipts = json.loads(receipt_path.read_text()) if receipt_path.is_file() else {}

    rows = json.loads(results.read_text())
    row_by_key = {row["key"]: row for row in rows}

    summary = {"site": jira_site(), "cases": {}, "startedAt": now_iso()}

    # Labels first, so a refreshed draft can say what was actually applied.
    for key in selected:
        case = cases[key]
        record = receipts.setdefault(key, {})
        if case.get("delivery") == "suppress" or not case.get("proposedComment"):
            record["skipped"] = case.get("deliveryReason") or "no eligible draft"
            summary["cases"][key] = {"delivery": "skipped", "reason": record["skipped"]}
            continue
        planned = []
        for name in ("triagedLabelPlan", "jiraLabelPlan"):
            plan = case.get(name) or {}
            if isinstance(plan, dict) and plan.get("operation") == "add_if_absent":
                planned.append(str(plan.get("label") or ""))
        planned = [label for label in dict.fromkeys(planned) if label]
        added: list[str] = []
        try:
            current = issue_labels(key)
            missing = [label for label in planned if label not in current]
            if missing:
                add_labels(key, missing)
                added = missing
            record["labelsAdded"] = added
            row = row_by_key.get(key)
            if row is not None:
                row["appliedLabels"] = sorted(set(row.get("appliedLabels") or []) | set(added))
            summary["cases"].setdefault(key, {})["labelsAdded"] = added
        except DeliveryError as error:
            record["labelError"] = str(error)
            summary["cases"].setdefault(key, {})["labelError"] = str(error)

    results.write_text(json.dumps(rows, indent=2) + "\n")
    if refresh is not None:
        refresh()

    cases = json.loads((run / "run.json").read_text())["cases"]
    for key in selected:
        case = cases[key]
        record = receipts.setdefault(key, {})
        summary["cases"].setdefault(key, {})
        if case.get("delivery") == "suppress" or not case.get("proposedComment"):
            continue
        adf = run / "01-triage/comments" / f"{key}.adf.json"
        if not adf.is_file():
            record["commentError"] = "missing ADF draft"
            summary["cases"][key]["commentError"] = record["commentError"]
            continue
        digest = hashlib.sha256(_adf_payload(adf)).hexdigest()
        try:
            if record.get("commentId") and record.get("adfSha256") == digest:
                summary["cases"][key]["comment"] = "unchanged"
            elif record.get("commentId"):
                update_comment(key, record["commentId"], adf)
                record.update(adfSha256=digest, updatedAt=now_iso())
                summary["cases"][key]["comment"] = "updated"
            else:
                record["commentId"] = post_comment(key, adf)
                record.update(adfSha256=digest, postedAt=now_iso())
                summary["cases"][key]["comment"] = "posted"
            if record.get("commentId"):
                record["commentUrl"] = (
                    f"https://{jira_site()}/browse/{key}?focusedCommentId={record['commentId']}"
                )
        except DeliveryError as error:
            record["commentError"] = str(error)
            summary["cases"][key]["commentError"] = str(error)
            continue

        if (
            do_transition
            and case.get("jiraTransition", {}).get("state") == "proposed_after_comment"
        ):
            try:
                before = issue_status(key)
                if before.casefold() == transition_status.casefold():
                    record["transition"] = f"already {transition_status}"
                else:
                    transition(key, transition_status)
                    record["transition"] = transition_status
                summary["cases"][key]["transition"] = record["transition"]
            except DeliveryError as error:
                record["transitionError"] = str(error)
                summary["cases"][key]["transitionError"] = str(error)
        try:
            record["observedStatus"] = issue_status(key)
        except DeliveryError:
            pass

    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(receipts, indent=2) + "\n")
    summary["finishedAt"] = now_iso()
    summary_path = run / "01-triage/audit/delivery-run.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    return summary
