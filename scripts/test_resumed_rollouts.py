#!/usr/bin/env python3
"""Synthetic tests for deployment-token-report session indexing and aggregation."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = (
    Path(__file__).resolve().parents[1]
    / "codex_workflow"
    / "skills"
    / "deployment-token-report"
    / "scripts"
)
sys.path.insert(0, str(SCRIPT_DIR))
import report_tokens


def session_meta(
    session_id: str,
    timestamp: str,
    *,
    parent_id: str | None = None,
    task_name: str | None = None,
    role: str | None = None,
) -> dict:
    payload: dict = {"id": session_id, "timestamp": timestamp}
    if parent_id is not None:
        payload["source"] = {
            "subagent": {
                "thread_spawn": {
                    "parent_thread_id": parent_id,
                    "agent_path": task_name,
                    "agent_role": role,
                }
            }
        }
    return {"type": "session_meta", "timestamp": timestamp, "payload": payload}


def token_count(
    timestamp: str, *, input_tokens: int, output_tokens: int, cached: int = 0
) -> dict:
    return {
        "type": "event_msg",
        "timestamp": timestamp,
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cached_input_tokens": cached,
                }
            },
        },
    }


def message(timestamp: str, role: str, text: str) -> dict:
    content_type = "input_text" if role == "user" else "output_text"
    return {
        "type": "response_item",
        "timestamp": timestamp,
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": content_type, "text": text}],
        },
    }


def write_rollout(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def at(value: str):
    return report_tokens.parse_time(value, field="test timestamp")


def row_for(rows: list[report_tokens.Row], agent: str) -> report_tokens.Row:
    return next(row for row in rows if row.agent == agent)


class ReportTokensTests(unittest.TestCase):
    def test_unique_threads_keep_existing_index_and_usage_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_rollout(
                root / "2026" / "10" / "01" / "rollout-root.jsonl",
                [session_meta("root", "2026-10-01T20:00:00Z")],
            )
            write_rollout(
                root / "2026" / "10" / "01" / "rollout-worker.jsonl",
                [
                    session_meta(
                        "worker",
                        "2026-10-01T20:01:00Z",
                        parent_id="root",
                        task_name="/root/worker",
                        role="worker",
                    ),
                    token_count(
                        "2026-10-01T20:02:00Z",
                        input_tokens=100,
                        output_tokens=10,
                        cached=25,
                    ),
                ],
            )
            warnings: list[str] = []
            index = report_tokens.build_index(root, warnings)
            rows = report_tokens.compile_rows(
                index["root"],
                index,
                at("2026-10-01T20:00:00Z"),
                at("2026-10-01T21:00:00Z"),
                warnings,
            )

        self.assertEqual(index["worker"].session_id, "worker")
        self.assertEqual(len(index["worker"].rollouts), 1)
        worker = row_for(rows, "worker")
        self.assertEqual(worker.quantity, 1)
        self.assertEqual(worker.usage.rollouts, 1)
        self.assertEqual(worker.usage.cached_input_tokens, 25)
        self.assertEqual(worker.usage.input_tokens, 100)
        self.assertEqual(worker.usage.output_tokens, 10)

    def test_base_and_revert_rollouts_aggregate_once_under_one_thread(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_rollout(
                root / "2026" / "10" / "01" / "rollout-main.jsonl",
                [session_meta("root", "2026-10-01T20:00:00Z")],
            )
            worker_base = write_rollout(
                root / "2026" / "10" / "01" / "rollout-2026-10-01T20-01-07-base.jsonl",
                [
                    session_meta(
                        "worker",
                        "2026-10-01T20:01:07Z",
                        parent_id="root",
                        task_name="/root/worker",
                        role="worker",
                    ),
                    token_count(
                        "2026-10-01T20:02:00Z",
                        input_tokens=100,
                        output_tokens=10,
                        cached=20,
                    ),
                ],
            )
            write_rollout(
                root / "2026" / "10" / "02" / "rollout-2026-10-02T09-11-48-revert.jsonl",
                [
                    session_meta(
                        "worker",
                        "2026-10-02T09:11:48Z",
                        parent_id="root",
                        task_name="/root/worker",
                        role="worker",
                    ),
                    {
                        "type": "history_base",
                        "timestamp": "2026-10-02T09:11:49Z",
                        "payload": {"base_file": worker_base.name, "offset": 128},
                    },
                    token_count(
                        "2026-10-02T09:12:00Z",
                        input_tokens=200,
                        output_tokens=20,
                        cached=40,
                    ),
                ],
            )
            warnings: list[str] = []
            index = report_tokens.build_index(root, warnings)
            rows = report_tokens.compile_rows(
                index["root"],
                index,
                at("2026-10-01T20:00:00Z"),
                at("2026-10-02T10:00:00Z"),
                warnings,
            )

        self.assertEqual(len(index["worker"].rollouts), 2)
        worker = row_for(rows, "worker")
        self.assertEqual(worker.quantity, 1)
        self.assertEqual(worker.usage.rollouts, 2)
        self.assertEqual(worker.usage.cached_input_tokens, 60)
        self.assertEqual(worker.usage.input_tokens, 300)
        self.assertEqual(worker.usage.output_tokens, 30)

    def test_cli_finds_marker_across_root_rollouts(self) -> None:
        deployment_id = "ow26-token-fix"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_rollout(
                root / "2026" / "10" / "01" / "rollout-root-base.jsonl",
                [
                    session_meta("root", "2026-10-01T20:00:00Z"),
                    message("2026-10-02T09:20:00Z", "user", "deployment request"),
                ],
            )
            write_rollout(
                root / "2026" / "10" / "02" / "rollout-root-revert.jsonl",
                [
                    session_meta("root", "2026-10-02T09:11:48Z"),
                    message(
                        "2026-10-02T09:30:00Z",
                        "assistant",
                        f"<!-- codex-workflow-deployment-start: {deployment_id} -->",
                    ),
                ],
            )
            write_rollout(
                root / "2026" / "10" / "02" / "rollout-archivist.jsonl",
                [
                    session_meta(
                        "archivist",
                        "2026-10-02T09:21:00Z",
                        parent_id="root",
                        task_name="/root/archivist",
                        role="archivist",
                    )
                ],
            )
            write_rollout(
                root / "2026" / "10" / "02" / "rollout-worker.jsonl",
                [
                    session_meta(
                        "worker",
                        "2026-10-02T09:21:00Z",
                        parent_id="root",
                        task_name="/root/worker",
                        role="worker",
                    ),
                    token_count(
                        "2026-10-02T09:22:00Z",
                        input_tokens=120,
                        output_tokens=15,
                        cached=30,
                    ),
                ],
            )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                status = report_tokens.main(
                    [
                        "--deployment-id",
                        deployment_id,
                        "--sessions-root",
                        str(root),
                        "--caller-session-id",
                        "archivist",
                        "--end-time",
                        "2026-10-02T10:00:00Z",
                        "--format",
                        "json",
                    ]
                )
            payload = json.loads(stdout.getvalue())

        self.assertEqual(status, 0)
        self.assertEqual(
            at(payload["window"]["start"]), at("2026-10-02T09:20:00Z")
        )
        worker = next(row for row in payload["rows"] if row["agent"] == "worker")
        self.assertEqual(worker["rollouts"], 1)
        self.assertEqual(worker["cached_input_tokens"], 30)
        self.assertEqual(worker["input_tokens"], 120)
        self.assertEqual(worker["output_tokens"], 15)

    def test_duplicate_rollout_copies_deduplicate_and_conflicts_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            basename = "rollout-2026-10-01T20-01-07-same.jsonl"
            records = [
                session_meta(
                    "worker",
                    "2026-10-01T20:01:07Z",
                    parent_id="root",
                    task_name="/root/worker",
                    role="worker",
                ),
                token_count(
                    "2026-10-01T20:02:00Z",
                    input_tokens=100,
                    output_tokens=10,
                    cached=20,
                ),
            ]
            write_rollout(root / "one" / basename, records)
            write_rollout(root / "two" / basename, records)
            warnings: list[str] = []
            index = report_tokens.build_index(root, warnings)
            self.assertEqual(len(index["worker"].rollouts), 1)

            write_rollout(
                root / "two" / basename,
                [
                    *records,
                    message(
                        "2026-10-01T20:03:00Z",
                        "assistant",
                        "<!-- codex-workflow-deployment-start: ow26-token-fix -->",
                    ),
                ],
            )
            with self.assertRaisesRegex(
                report_tokens.ReportError, "conflicting copies of rollout identity"
            ):
                report_tokens.build_index(root, [])

    def test_guardian_sessions_are_excluded_from_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_rollout(
                root / "main.jsonl",
                [session_meta("root", "2026-10-01T20:00:00Z")],
            )
            for session_id, role in (("guardian", "guardian"), ("worker", "worker")):
                write_rollout(
                    root / f"{session_id}.jsonl",
                    [
                        session_meta(
                            session_id,
                            "2026-10-01T20:01:00Z",
                            parent_id="root",
                            task_name=f"/root/{session_id}",
                            role=role,
                        ),
                        token_count(
                            "2026-10-01T20:02:00Z",
                            input_tokens=100,
                            output_tokens=10,
                        ),
                    ],
                )
            warnings: list[str] = []
            index = report_tokens.build_index(root, warnings)
            rows = report_tokens.compile_rows(
                index["root"],
                index,
                at("2026-10-01T20:00:00Z"),
                at("2026-10-01T21:00:00Z"),
                warnings,
            )

        self.assertEqual([row.agent for row in rows], ["worker", "main agent"])
        self.assertEqual(row_for(rows, "worker").usage.input_tokens, 100)


if __name__ == "__main__":
    unittest.main()
