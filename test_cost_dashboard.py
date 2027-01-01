import contextlib
import io
import json
import pickle
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claude_cost
import cost_dashboard
import opencode_export


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def field_varint(num: int, value: int) -> bytes:
    return varint((num << 3) | 0) + varint(value)


def field_bytes(num: int, value: bytes) -> bytes:
    return varint((num << 3) | 2) + varint(len(value)) + value


def field_text(num: int, value: str) -> bytes:
    return field_bytes(num, value.encode("utf-8"))


def timestamp(seconds: int) -> bytes:
    return field_varint(1, seconds) + field_varint(2, 0)


class OpenRouterPricingTests(unittest.TestCase):
    def test_negative_rates_are_unknown_not_billable(self):
        for field in ("prompt", "completion", "input_cache_read", "input_cache_write"):
            with self.subTest(field=field):
                pricing = {"prompt": "0.000002", "completion": "0.000008"}
                pricing[field] = "-1"
                with (
                    patch.object(
                        cost_dashboard,
                        "_load_openrouter_models",
                        return_value={
                            "data": [{"id": "openrouter/auto", "pricing": pricing}]
                        },
                    ),
                    patch.object(cost_dashboard, "_OPENROUTER_PRICING", None),
                ):
                    self.assertIsNone(
                        cost_dashboard.get_openrouter_cost("auto", 1000, 100, 500, 50)
                    )
                    self.assertEqual(
                        cost_dashboard.get_manual_cost("auto", 1000, 100, 500, 50),
                        0.0,
                    )

    def test_unknown_rate_uses_known_manual_pricing(self):
        with (
            patch.object(
                cost_dashboard,
                "_load_openrouter_models",
                return_value={
                    "data": [
                        {
                            "id": "z-ai/glm-4.7",
                            "pricing": {"prompt": "-1", "completion": "-1"},
                        }
                    ]
                },
            ),
            patch.object(cost_dashboard, "_OPENROUTER_PRICING", None),
        ):
            self.assertAlmostEqual(
                cost_dashboard.get_manual_cost("glm-4.7", 1_000_000, 1_000_000, 0),
                2.12,
            )

    def test_zero_rates_remain_valid_free_pricing(self):
        with (
            patch.object(
                cost_dashboard,
                "_load_openrouter_models",
                return_value={
                    "data": [
                        {
                            "id": "z-ai/glm-4.7",
                            "pricing": {"prompt": "0", "completion": "0"},
                        }
                    ]
                },
            ),
            patch.object(cost_dashboard, "_OPENROUTER_PRICING", None),
        ):
            self.assertEqual(
                cost_dashboard.get_manual_cost("glm-4.7", 1_000_000, 1_000_000, 0),
                0.0,
            )


class StandardSessionMetadataTests(unittest.TestCase):
    def write_session(self, directory: Path, records: list[dict]) -> Path:
        path = directory / "session.jsonl"
        path.write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8",
        )
        return path

    def test_omp_title_record_before_session_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir)
            path = self.write_session(
                project_dir,
                [
                    {
                        "type": "title",
                        "v": 1,
                        "title": "Example session",
                        "updatedAt": "2026-08-09T10:00:00.000Z",
                        "pad": " ",
                    },
                    {
                        "type": "session",
                        "version": 3,
                        "id": "omp-session-id",
                        "timestamp": "2026-08-09T10:00:00.000Z",
                        "cwd": "/workspace/example",
                    },
                    {
                        "type": "message",
                        "timestamp": "2026-08-09T10:00:01.000Z",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello"}],
                        },
                    },
                    {
                        "type": "message",
                        "timestamp": "2026-08-09T10:00:02.000Z",
                        "message": {
                            "role": "assistant",
                            "model": "test-model",
                            "content": [{"type": "text", "text": "Hi"}],
                            "usage": {
                                "input": 10,
                                "output": 2,
                                "cacheRead": 0,
                                "cacheWrite": 0,
                                "totalTokens": 12,
                                "cost": {"total": 0.01},
                            },
                        },
                    },
                ],
            )

            self.assertEqual(
                cost_dashboard.get_session_id_from_file(str(path)),
                "omp-session-id",
            )
            self.assertEqual(
                cost_dashboard.get_project_path_from_jsonl(project_dir),
                "/workspace/example",
            )
            stats = cost_dashboard.analyze_jsonl_file(path)
            self.assertEqual(stats["cwd"], "/workspace/example")
            self.assertEqual(stats["messages"], 1)
            self.assertEqual(stats["total_tokens"], 12)

    def test_omp_fork_counts_only_new_usage(self):
        def reply(entry_id, parent_id, second, usage):
            return {
                "type": "message",
                "id": entry_id,
                "parentId": parent_id,
                "timestamp": f"2026-08-09T10:00:{second:02d}Z",
                "message": {"role": "assistant", "model": "test", "usage": usage},
            }

        usage = {
            "input": 100,
            "output": 10,
            "orchestration": {"input": 40, "output": 4},
            "cost": {"total": 0.01},
        }
        new_usage = {"input": 200, "output": 20, "cost": {"total": 0.02}}
        header = {"type": "session", "id": "original", "cwd": "/work"}
        files = {
            "2026-08-09T10-00-00-000Z_original.jsonl": [
                header,
                reply("a", None, 1, usage),
            ],
            # omp fills in a missing totalTokens when it copies a reply.
            "2026-08-09T10-00-01-500Z_fork.jsonl": [
                dict(header, id="fork", parentSession="original"),
                reply("a", None, 1, dict(usage, totalTokens=154)),
                reply("b", "a", 2, new_usage),
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            cost_dashboard.SESSION_REGISTRY, clear=True
        ):
            for name, records in files.items():
                Path(temp_dir, name).write_text(
                    "\n".join(json.dumps(record) for record in records),
                    encoding="utf-8",
                )
            stats = cost_dashboard.analyze_project(Path(temp_dir), "omp")

        self.assertEqual(stats["total_tokens"], 330)
        self.assertEqual(stats["total_messages"], 2)
        self.assertAlmostEqual(stats["total_cost"], 0.03)

    def test_omp_fork_keeps_new_subagent_usage_but_skips_copied_subagents(self):
        def records(session_id, tokens):
            return [
                {"type": "session", "id": session_id},
                {
                    "type": "message",
                    "id": "a",
                    "timestamp": "2026-08-09T10:00:01Z",
                    "message": {"role": "assistant", "usage": {"input": tokens}},
                },
            ]

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            cost_dashboard.SESSION_REGISTRY, clear=True
        ):
            project = Path(temp_dir)
            parent, fork = project / "1-parent", project / "2-fork"
            for path in (parent, fork):
                self.write_session(project, records(path.name, 110)).rename(
                    path.with_suffix(".jsonl")
                )
                path.mkdir()

            # All main replies are copies, but the fork has a new worker.
            self.write_session(fork, records("worker", 220))
            stats = cost_dashboard.analyze_project(project, "omp")
            self.assertEqual(stats["total_tokens"], 330)
            self.assertEqual([s["uid"] for s in stats["sessions"]], ["1-parent", "2-fork"])
            self.assertEqual(stats["sessions"][1]["subagent_sessions"][0]["uid"], "worker")

            # The same worker in both artifact directories is still one call.
            self.write_session(parent, records("worker", 220))
            stats = cost_dashboard.analyze_project(project, "omp")
            self.assertEqual(stats["total_tokens"], 330)
            self.assertEqual(stats["total_messages"], 2)

    def test_pi_session_metadata_on_first_line_still_works(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir)
            path = self.write_session(
                project_dir,
                [
                    {
                        "type": "session",
                        "id": "pi-session-id",
                        "timestamp": "2026-08-09T10:00:00.000Z",
                        "cwd": "/workspace/pi",
                    }
                ],
            )

            self.assertEqual(
                cost_dashboard.get_session_id_from_file(str(path)),
                "pi-session-id",
            )
            self.assertEqual(
                cost_dashboard.get_project_path_from_jsonl(project_dir),
                "/workspace/pi",
            )
            self.assertEqual(
                cost_dashboard.analyze_jsonl_file(path)["cwd"],
                "/workspace/pi",
            )


class ClaudeSessionTests(unittest.TestCase):
    def assistant_line(self, message_id, second, block, output_tokens):
        return {
            "type": "assistant",
            "timestamp": f"2026-12-20T10:00:{second:02}.000Z",
            "message": {
                "id": message_id,
                "role": "assistant",
                "model": "claude-opus-4-8",
                "content": [block],
                "usage": {
                    "input_tokens": 1_000,
                    "output_tokens": output_tokens,
                    "cache_read_input_tokens": 100_000,
                    "cache_creation_input_tokens": 4_000,
                },
            },
        }

    def test_reply_is_counted_once_however_many_lines_it_takes(self):
        text = {"type": "text", "text": "Running the tests."}
        bash = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
        read = {"type": "tool_use", "id": "t2", "name": "Read", "input": {}}
        results = [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True},
            {"type": "tool_result", "tool_use_id": "t2"},
        ]
        records = [
            {
                "type": "user",
                "timestamp": "2026-12-20T10:00:00.000Z",
                "cwd": "/workspace/app",
                "message": {"role": "user", "content": "Run the tests"},
            },
            self.assistant_line("msg_1", 10, text, 1),
            self.assistant_line("msg_1", 11, bash, 2_000),
            self.assistant_line("msg_1", 12, read, 2_000),
            {
                "type": "user",
                "timestamp": "2026-12-20T10:00:14.000Z",
                "message": {"role": "user", "content": results},
            },
            self.assistant_line("msg_2", 20, text, 2_000),
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "session.jsonl"
            path.write_text(
                "".join(json.dumps(record) + "\n" for record in records),
                encoding="utf-8",
            )
            with patch.object(cost_dashboard, "get_openrouter_cost", return_value=None):
                stats = cost_dashboard.analyze_claude_jsonl_file(path)
            tokens, cost = claude_cost.session_cost(str(path))

        # Two replies: 1K in, 2K out, 100K cache read and 4K cache write each,
        # at $5, $25, $0.50 and $6.25 per million.
        self.assertEqual(stats["messages"], 2)
        self.assertEqual(stats["output_tokens"], 4_000)
        self.assertEqual(stats["total_tokens"], 214_000)
        self.assertAlmostEqual(stats["cost_total"], 0.26)
        self.assertEqual(tokens, 214_000)
        self.assertAlmostEqual(cost, 0.26)
        # What isn't usage is still read from every line.
        self.assertEqual(stats["tools"]["Bash"]["errors"], 1)
        self.assertEqual(stats["tools"]["Read"]["calls"], 1)
        self.assertEqual(stats["llm_time"], 16.0)


class AntigravitySessionTests(unittest.TestCase):
    """Lock in how an Antigravity conversation database is decoded.

    The step payloads are protobuf blobs, so these build them by hand rather
    than shipping a binary fixture.
    """

    def build_db(
        self, path: Path, steps: list[tuple], workspace_uri=None, recorded_models=()
    ) -> None:
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE steps (idx integer, step_type integer, status integer,"
            " metadata blob, step_payload blob)"
        )
        if recorded_models:
            conn.execute("CREATE TABLE gen_metadata (idx integer, data blob)")
            for idx, (model_id, label, api_name) in enumerate(recorded_models):
                call = (
                    field_varint(3, model_id)
                    + field_text(19, api_name)
                    + field_text(21, label)
                )
                conn.execute(
                    "INSERT INTO gen_metadata VALUES (?, ?)",
                    (idx, field_bytes(2, b"prompt") + field_bytes(1, call)),
                )
        if workspace_uri is not None:
            conn.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
            record = (
                field_bytes(1, field_text(1, workspace_uri))
                + field_text(3, "a-trajectory-id")
                + field_text(7, workspace_uri)
            )
            conn.execute(
                "INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (record,)
            )
        for idx, (step_type, status, metadata, payload) in enumerate(steps):
            conn.execute(
                "INSERT INTO steps VALUES (?,?,?,?,?)",
                (idx, step_type, status, metadata, payload),
            )
        conn.commit()
        conn.close()

    def usage_step(
        self, model_id, input_tok, output_tok, cached, reasoning, start, end
    ):
        usage = (
            field_varint(1, model_id)
            + field_varint(2, input_tok)
            + field_varint(3, output_tok)
            + field_varint(5, cached)
            + field_varint(9, reasoning)
            + field_varint(10, output_tok - reasoning)
        )
        metadata = (
            field_bytes(1, timestamp(start))
            + field_bytes(8, timestamp(end))
            + field_bytes(9, usage)
        )
        return (15, 3, metadata, b"")

    def tool_step(self, name, start, end, status=3):
        call = field_text(1, "toolu_1") + field_text(2, name)
        metadata = (
            field_bytes(1, timestamp(start))
            + field_bytes(4, call)
            + field_bytes(8, timestamp(end))
        )
        return (132, status, metadata, b"")

    def test_tokens_are_summed_not_differenced(self):
        # Antigravity reports uncached input and cache reads as disjoint
        # buckets (cached far exceeds input here), so they must be added
        # together rather than subtracted from one another.
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            self.build_db(
                path,
                [self.usage_step(1020, 1000, 300, 16000, 100, 100, 105)],
            )

            stats = cost_dashboard.analyze_antigravity_db_file(path)

            self.assertEqual(stats["messages"], 1)
            self.assertEqual(stats["input_tokens"], 1000)
            self.assertEqual(stats["cache_read_tokens"], 16000)
            # Reasoning is a slice of the output count, so the itemised
            # output excludes it and the total matches their sum exactly.
            self.assertEqual(stats["output_tokens"], 200)
            self.assertEqual(stats["reasoning_tokens"], 100)
            self.assertEqual(stats["total_tokens"], 1000 + 200 + 16000)

    def test_cost_prices_the_full_output_count(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            # 1000 uncached input, 300 generated (100 of it reasoning),
            # 16000 cache reads on Gemini 3.8 Flash ($0.50/$3.00/$0.05).
            self.build_db(
                path,
                [self.usage_step(1322, 1000, 300, 16000, 100, 100, 105)],
            )

            # Those are the built-in rates; models.json may list other ones.
            with patch.object(cost_dashboard, "_OPENROUTER_PRICING", {}):
                stats = cost_dashboard.analyze_antigravity_db_file(path)

            expected = (1000 * 0.50 + 300 * 3.00 + 16000 * 0.05) / 1_000_000
            self.assertAlmostEqual(stats["cost_total"], expected, places=9)
            self.assertIn("Gemini 3.8 Flash", stats["models"])

    def test_tool_calls_are_timed_and_errors_counted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            self.build_db(
                path,
                [
                    self.tool_step("run_command", 100, 110),
                    self.tool_step("view_file", 120, 121),
                    self.tool_step("run_command", 130, 140, status=7),
                ],
            )

            stats = cost_dashboard.analyze_antigravity_db_file(path)

            self.assertEqual(stats["tool_time"], 21.0)
            self.assertEqual(stats["tools"]["run_command"]["calls"], 2)
            self.assertEqual(stats["tools"]["run_command"]["errors"], 1)
            self.assertEqual(stats["tools"]["view_file"]["calls"], 1)
            self.assertEqual(stats["tools"]["view_file"]["errors"], 0)

    def test_workspace_is_read_from_step_payload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            workspace = field_bytes(28, field_text(2, "/workspace/project"))
            self.build_db(
                path,
                [(15, 3, b"", workspace), self.usage_step(1020, 1, 1, 0, 0, 100, 101)],
            )

            stats = cost_dashboard.analyze_antigravity_db_file(path)

            self.assertEqual(stats["cwd"], "/workspace/project")

    def models_of(self, model_id: int, recorded_models=(), pricing=None) -> dict:
        """Models of a one-call conversation, priced from `pricing` (an
        OpenRouter table) or else the built-in rates, never models.json."""
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(cost_dashboard, "_OPENROUTER_PRICING", pricing or {}),
        ):
            path = Path(temp_dir) / "conv.db"
            self.build_db(
                path,
                [self.usage_step(model_id, 1_000_000, 1_000_000, 0, 0, 100, 105)],
                recorded_models=recorded_models,
            )
            return cost_dashboard.analyze_antigravity_db_file(path)["models"]

    def test_unlisted_model_is_named_by_its_own_conversation(self):
        models = self.models_of(
            9001, [(9001, "Gemini Xenon (High)", "gemini-5-xenon")]
        )
        self.assertEqual(list(models), ["Gemini Xenon (High)"])

    def test_listed_model_keeps_one_name_across_releases(self):
        # Early releases recorded id 1532 as "Gemini 4 Neon (High)".
        models = self.models_of(1532, [(1532, "Gemini 4 Neon (High)", "gemini-4-neon")])
        self.assertEqual(list(models), ["Gemini Neon (High)"])

    def test_model_nothing_names_keeps_its_number(self):
        models = self.models_of(9001, [(9002, "Some Other Model", "other")])
        self.assertEqual(list(models), ["Antigravity Model 9001"])

    def test_unpriced_display_name_is_priced_by_its_api_name(self):
        # $5/M input and $25/M output on claude-opus-4-6.
        models = self.models_of(9001, [(9001, "Mystery (High)", "claude-opus-4-6")])
        self.assertAlmostEqual(models["Mystery (High)"]["cost"], 30.0, places=6)

    def test_record_without_an_api_name_keeps_the_earlier_one(self):
        models = self.models_of(
            9001,
            [(9001, "Mystery (High)", "claude-opus-4-6"), (9001, "Mystery (High)", "")],
        )
        self.assertAlmostEqual(models["Mystery (High)"]["cost"], 30.0, places=6)

    def test_versionless_name_falls_back_to_the_latest_entry(self):
        # Neither "gemini-neon" nor the recorded variant is listed.
        pricing = {
            "gemini-neon-latest": {
                "input": 3.0,
                "output": 15.0,
                "cache_read": 0.15,
                "cache_write": 0.0,
            }
        }
        models = self.models_of(
            1532, [(1532, "Gemini Neon (High)", "gemini-4-neon-c")], pricing
        )
        self.assertAlmostEqual(models["Gemini Neon (High)"]["cost"], 18.0, places=6)

    def tool_argument(self, text: str) -> bytes:
        """A step payload with `text` in f140.f1.f2, where tool arguments go."""
        return field_bytes(140, field_bytes(1, field_text(2, text)))

    def test_workspace_is_read_from_the_conversation_metadata(self):
        cases = {
            "file:///C:/CodeBlocks/project": "C:\\CodeBlocks\\project",
            "file:///c:/Code%20Blocks/my%20project": "C:\\Code Blocks\\my project",
            "file:///home/me/project": "/home/me/project",
        }
        for uri, expected in cases.items():
            with self.subTest(uri=uri), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "conv.db"
                # Tool arguments in the steps must not outvote the metadata.
                steps = [
                    (132, 3, b"", self.tool_argument("/somewhere/else/notes.md")),
                    (132, 3, b"", self.tool_argument("/somewhere/else/notes.md")),
                    self.usage_step(1020, 1, 1, 0, 0, 100, 101),
                ]
                self.build_db(path, steps, workspace_uri=uri)

                stats = cost_dashboard.analyze_antigravity_db_file(path)

                self.assertEqual(stats["cwd"], expected)

    def test_windows_workspace_is_read_from_step_payload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            workspace = field_bytes(28, field_text(2, "c:/code/project"))
            self.build_db(path, [(15, 3, b"", workspace)])

            stats = cost_dashboard.analyze_antigravity_db_file(path)

            self.assertEqual(stats["cwd"], "C:\\code\\project")

    def test_file_contents_are_not_mistaken_for_a_workspace(self):
        # File bodies land in the same slot as paths, and a source comment
        # starts with a slash just like a POSIX path does.
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            self.build_db(
                path,
                [
                    (132, 3, b"", self.tool_argument("//! Cold-store regeneration")),
                    (132, 3, b"", self.tool_argument("/** The home. */\nclass Home {}")),
                    (132, 3, b"", self.tool_argument("// Verify explicit operator")),
                    (132, 3, b"", self.tool_argument("/usr/bin/env\npython")),
                    (132, 3, b"", self.tool_argument("git status -sb")),
                ],
            )

            stats = cost_dashboard.analyze_antigravity_db_file(path)

            self.assertEqual(stats["cwd"], "")

    def test_session_id_comes_from_the_database_filename(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "conv.db"
            self.build_db(path, [self.usage_step(1020, 1, 1, 0, 0, 100, 101)])
            self.assertEqual(
                cost_dashboard.get_session_id_from_file(str(path), "antigravity"),
                "conv",
            )


class OpenCodeSessionTests(unittest.TestCase):
    """OpenCode stores every session in one shared database.

    These build a miniature database with the same tables and JSON payload
    shape the real one uses, including the millisecond timestamps and the fact
    that neither the message nor the part payload carries its own session or
    message id.
    """

    BASE_MS = 1_700_000_000_000

    def build_db(self, path: Path, sessions, messages, parts) -> None:
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE session (id text, directory text, time_created integer,"
            " time_updated integer)"
        )
        conn.execute(
            "CREATE TABLE message (id text, session_id text, time_created integer,"
            " data text)"
        )
        conn.execute(
            "CREATE TABLE part (id text, message_id text, session_id text,"
            " time_created integer, data text)"
        )
        conn.executemany(
            "INSERT INTO session VALUES (?,?,?,?)",
            [(s["id"], s["directory"], s["created"], s["updated"]) for s in sessions],
        )
        conn.executemany(
            "INSERT INTO message VALUES (?,?,?,?)",
            [
                (m["id"], m["session_id"], m["created"], json.dumps(m["payload"]))
                for m in messages
            ],
        )
        conn.executemany(
            "INSERT INTO part VALUES (?,?,?,?,?)",
            [
                (
                    f"prt_{i}",
                    p["message_id"],
                    p["session_id"],
                    p["created"],
                    json.dumps(p["payload"]),
                )
                for i, p in enumerate(parts)
            ],
        )
        conn.commit()
        conn.close()

    def assistant_message(self, session_id, message_id, tokens, offset_ms=0):
        return {
            "id": message_id,
            "session_id": session_id,
            "created": self.BASE_MS + offset_ms,
            "payload": {
                "role": "assistant",
                "modelID": "vendor/paid-model",
                "providerID": "openrouter",
                "tokens": tokens,
                "time": {
                    "created": self.BASE_MS + offset_ms,
                    "completed": self.BASE_MS + offset_ms + 2000,
                },
            },
        }

    def tool_part(self, session_id, message_id, tool, offset_ms=0, status="completed"):
        return {
            "message_id": message_id,
            "session_id": session_id,
            "created": self.BASE_MS + offset_ms,
            "payload": {
                "type": "tool",
                "tool": tool,
                "state": {
                    "status": status,
                    "time": {
                        "start": self.BASE_MS + offset_ms,
                        "end": self.BASE_MS + offset_ms + 500,
                    },
                },
            },
        }

    def tokens(self, input_, output, reasoning, cache_read, cache_write=0):
        return {
            "total": input_ + output + reasoning + cache_read + cache_write,
            "input": input_,
            "output": output,
            "reasoning": reasoning,
            "cache": {"read": cache_read, "write": cache_write},
        }

    def build_single_session_db(self, temp_dir, tokens, parts):
        session_id = "ses_test"
        path = Path(temp_dir) / "opencode.db"
        self.build_db(
            path,
            [
                {
                    "id": session_id,
                    "directory": "/workspace/oc",
                    "created": self.BASE_MS,
                    "updated": self.BASE_MS + 10_000,
                }
            ],
            [self.assistant_message(session_id, "msg_1", tokens)],
            parts,
        )
        return path, session_id

    def test_token_buckets_are_summed_and_reasoning_excluded_from_total(self):
        # OpenCode's counters are disjoint, so cache reads must be added to
        # input rather than subtracted, and the itemised rows still have to add
        # up to the reported total.
        with tempfile.TemporaryDirectory() as temp_dir:
            path, session_id = self.build_single_session_db(
                temp_dir,
                self.tokens(1000, 300, 100, 16000),
                [],
            )

            projects = cost_dashboard.analyze_opencode_db(path, "opencode")
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["name"], "/workspace/oc")

            stats = projects[0]["sessions"][0]
            self.assertEqual(stats["uid"], session_id)
            self.assertEqual(stats["messages"], 1)
            self.assertEqual(stats["input_tokens"], 1000)
            self.assertEqual(stats["output_tokens"], 300)
            self.assertEqual(stats["reasoning_tokens"], 100)
            self.assertEqual(stats["cache_read_tokens"], 16000)
            self.assertEqual(stats["tokens"], 1000 + 300 + 16000)

    def test_components_win_over_an_inconsistent_total(self):
        # An aborted stream can report a total that disagrees with the
        # counters; the counters are the ones that get summed.
        with tempfile.TemporaryDirectory() as temp_dir:
            tokens = self.tokens(1000, 0, 500, 0)
            tokens["total"] = 900
            path, _ = self.build_single_session_db(temp_dir, tokens, [])

            projects = cost_dashboard.analyze_opencode_db(path, "opencode")
            self.assertEqual(projects[0]["sessions"][0]["tokens"], 1000)

    def test_cost_is_derived_because_opencode_reports_zero(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            # $5.00/M input, $25.00/M output on claude-opus-4-6.
            path = Path(temp_dir) / "opencode.db"
            session_id = "ses_paid"
            message = self.assistant_message(
                session_id, "msg_1", self.tokens(1_000_000, 1_000_000, 0, 0)
            )
            message["payload"]["modelID"] = "claude-opus-4-6"
            self.build_db(
                path,
                [
                    {
                        "id": session_id,
                        "directory": "/workspace/paid",
                        "created": self.BASE_MS,
                        "updated": self.BASE_MS + 5_000,
                    }
                ],
                [message],
                [],
            )

            projects = cost_dashboard.analyze_opencode_db(path, "opencode")
            session = projects[0]["sessions"][0]
            # The stored cost is zero; the dashboard prices the tokens itself.
            self.assertAlmostEqual(session["cost"], 5.00 + 25.00, places=6)

    def test_unknown_local_models_cost_nothing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opencode.db"
            session_id = "ses_local"
            message = self.assistant_message(
                session_id, "msg_1", self.tokens(500, 50, 0, 900_000)
            )
            message["payload"]["modelID"] = "Qwen3.8-27B-GGUF-UD-Q2_K_XL"
            self.build_db(
                path,
                [
                    {
                        "id": session_id,
                        "directory": "/workspace/local",
                        "created": self.BASE_MS,
                        "updated": self.BASE_MS + 5_000,
                    }
                ],
                [message],
                [],
            )

            projects = cost_dashboard.analyze_opencode_db(path, "opencode")
            self.assertEqual(projects[0]["sessions"][0]["cost"], 0.0)

    def test_tools_are_timed_and_errors_counted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "ses_test"
            path = Path(temp_dir) / "opencode.db"
            self.build_db(
                path,
                [
                    {
                        "id": session_id,
                        "directory": "/workspace/oc",
                        "created": self.BASE_MS,
                        "updated": self.BASE_MS + 10_000,
                    }
                ],
                [
                    self.assistant_message(
                        session_id, "msg_1", self.tokens(10, 10, 0, 0)
                    )
                ],
                [
                    self.tool_part(session_id, "msg_1", "bash", 1000),
                    self.tool_part(session_id, "msg_1", "bash", 2000, status="error"),
                    self.tool_part(session_id, "msg_1", "read", 3000),
                ],
            )

            stats = cost_dashboard.analyze_opencode_db(path, "opencode")[0]["sessions"][
                0
            ]
            self.assertEqual(stats["tools"]["bash"]["calls"], 2)
            self.assertEqual(stats["tools"]["bash"]["errors"], 1)
            self.assertEqual(stats["tools"]["read"]["calls"], 1)
            self.assertEqual(stats["tools"]["read"]["errors"], 0)
            # Three calls at 500ms each.
            self.assertEqual(stats["tool_time"], 1.5)
            # LLM time comes from the message's created -> completed window.
            self.assertEqual(stats["llm_time"], 2.0)

    def test_unparsable_tool_input_is_attributed_to_the_real_tool(self):
        # OpenCode files input it could not parse under a synthetic "invalid"
        # tool and keeps the real name in the input.
        with tempfile.TemporaryDirectory() as temp_dir:
            session_id = "ses_test"
            path = Path(temp_dir) / "opencode.db"
            bad = self.tool_part(session_id, "msg_1", "invalid", 1000)
            bad["payload"]["state"]["input"] = {
                "tool": "bash",
                "error": "Invalid input for tool bash",
            }
            self.build_db(
                path,
                [
                    {
                        "id": session_id,
                        "directory": "/workspace/oc",
                        "created": self.BASE_MS,
                        "updated": self.BASE_MS + 10_000,
                    }
                ],
                [
                    self.assistant_message(
                        session_id, "msg_1", self.tokens(10, 10, 0, 0)
                    )
                ],
                [bad],
            )

            stats = cost_dashboard.analyze_opencode_db(path, "opencode")[0]["sessions"][
                0
            ]
            self.assertEqual(stats["tools"]["bash"]["calls"], 1)
            self.assertNotIn("invalid", stats["tools"])

    def test_sessions_are_grouped_by_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opencode.db"
            sessions, messages, parts = [], [], []
            for index, directory in enumerate(
                ["/workspace/a", "/workspace/a", "/workspace/b"]
            ):
                session_id = f"ses_{index}"
                message_id = f"msg_{index}"
                sessions.append(
                    {
                        "id": session_id,
                        "directory": directory,
                        "created": self.BASE_MS + index * 1000,
                        "updated": self.BASE_MS + index * 1000 + 5_000,
                    }
                )
                messages.append(
                    self.assistant_message(
                        session_id, message_id, self.tokens(10, 5, 0, 100)
                    )
                )
            self.build_db(path, sessions, messages, parts)

            projects = cost_dashboard.analyze_opencode_db(path, "opencode")
            by_name = {p["name"]: len(p["sessions"]) for p in projects}
            self.assertEqual(by_name, {"/workspace/a": 2, "/workspace/b": 1})

    def test_sessions_without_assistant_messages_are_skipped(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opencode.db"
            self.build_db(
                path,
                [
                    {
                        "id": "ses_empty",
                        "directory": "/workspace/empty",
                        "created": self.BASE_MS,
                        "updated": self.BASE_MS,
                    }
                ],
                [
                    {
                        "id": "msg_u",
                        "session_id": "ses_empty",
                        "created": self.BASE_MS,
                        "payload": {"role": "user"},
                    }
                ],
                [],
            )

            self.assertEqual(cost_dashboard.analyze_opencode_db(path, "opencode"), [])

    def test_timestamps_are_epoch_milliseconds(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path, _ = self.build_single_session_db(
                temp_dir, self.tokens(1, 1, 0, 0), []
            )
            stats = cost_dashboard.analyze_opencode_db(path, "opencode")[0]["sessions"][
                0
            ]
            # Costs are attributed to the moment the call completed, which the
            # fixture sets two seconds after the window opened.
            self.assertEqual(stats["start"].isoformat(), "2023-11-14T22:13:22+00:00")
            self.assertEqual(stats["end"].isoformat(), "2023-11-14T22:13:22+00:00")


class OpenCodeV2SessionTests(unittest.TestCase):
    """OpenCode 2 renamed its tables and moved the role, model, tool name and
    tool timings; these build a miniature database in that layout."""

    BASE_MS = 1_700_000_000_000

    def build_db(self, path: Path, messages, parts=()) -> None:
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE session_v2 (id text, directory text, title text,"
            " agent text, model text, time_created integer, time_updated integer)"
        )
        conn.execute(
            "CREATE TABLE session_message (id text, session_id text, type text,"
            " seq integer, time_created integer, data text)"
        )
        conn.execute(
            "CREATE TABLE session_part (message_id text, session_id text,"
            " ordinal integer, type text, time_created integer, data text)"
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?)",
            (
                "ses_v2",
                "/workspace/v2",
                "A title",
                "build",
                json.dumps({"id": "claude-opus-4-6"}),
                self.BASE_MS,
                self.BASE_MS + 60_000,
            ),
        )
        conn.executemany(
            "INSERT INTO session_message VALUES (?,'ses_v2',?,?,?,?)",
            [
                (f"msg_{seq}", kind, seq, self.BASE_MS + seq, json.dumps(data))
                for seq, (kind, data) in enumerate(messages)
            ],
        )
        conn.executemany(
            "INSERT INTO session_part VALUES (?,'ses_v2',?,?,?,?)",
            [
                (message_id, ordinal, data["type"], self.BASE_MS, json.dumps(data))
                for ordinal, (message_id, data) in enumerate(parts)
            ],
        )
        conn.commit()
        conn.close()

    def reply(self, input_, output, cache_read=0, offset_ms=0):
        return {
            "model": {"id": "claude-opus-4-6", "providerID": "anthropic"},
            "cost": 0,
            "tokens": {
                "input": input_,
                "output": output,
                "reasoning": 0,
                "cache": {"read": cache_read, "write": 0},
            },
            "time": {
                "created": self.BASE_MS + offset_ms,
                "completed": self.BASE_MS + offset_ms + 2000,
            },
        }

    def tool(self, name, status="completed", **state):
        return {
            "type": "tool",
            "name": name,
            "state": {"status": status, **state},
            "time": {
                "created": self.BASE_MS,
                "ran": self.BASE_MS + 1000,
                "completed": self.BASE_MS + 1500,
            },
        }

    def test_replies_and_compactions_are_counted_but_other_messages_are_not(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opencode.db"
            compaction = self.reply(1_000_000, 0)
            del compaction["time"]["completed"]
            self.build_db(
                path,
                [
                    ("user", {"text": "hello", "time": {"created": self.BASE_MS}}),
                    ("assistant", self.reply(1_000_000, 1_000_000, 500)),
                    ("compaction", compaction),
                    ("idle", {"outcome": "succeeded"}),
                ],
            )

            # Price from the built-in rates, whatever models.json lists.
            with patch.object(cost_dashboard, "_OPENROUTER_PRICING", {}):
                projects = cost_dashboard.analyze_opencode_db(path, "opencode")
            self.assertEqual([p["name"] for p in projects], ["/workspace/v2"])
            session = projects[0]["sessions"][0]
            self.assertEqual(session["uid"], "ses_v2")
            self.assertEqual(session["messages"], 2)
            self.assertEqual(session["input_tokens"], 2_000_000)
            self.assertEqual(session["output_tokens"], 1_000_000)
            self.assertEqual(session["cache_read_tokens"], 500)
            self.assertEqual(session["llm_time"], 2.0)
            # The model comes from data.model.id: $5/M input, $25/M output,
            # $0.50/M cache read on claude-opus-4-6.
            self.assertAlmostEqual(session["cost"], 10.00 + 25.00 + 0.00025, places=6)

    def test_tools_are_named_and_timed_from_the_part(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opencode.db"
            self.build_db(
                path,
                [("assistant", self.reply(10, 10))],
                [
                    ("msg_0", self.tool("shell")),
                    ("msg_0", self.tool("shell", status="error")),
                    ("msg_0", {"type": "text", "text": "done"}),
                ],
            )

            session = cost_dashboard.analyze_opencode_db(path, "opencode")[0][
                "sessions"
            ][0]
            self.assertEqual(session["tools"]["shell"]["calls"], 2)
            self.assertEqual(session["tools"]["shell"]["errors"], 1)
            # Timed from when each call ran (not when it was requested) to completion.
            self.assertEqual(session["tool_time"], 1.0)

    def test_transcript_export(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opencode.db"
            self.build_db(
                path,
                [
                    ("user", {"text": "please <fix> it"}),
                    ("assistant", self.reply(10, 10)),
                    ("idle", {"outcome": "succeeded"}),
                ],
                [
                    ("msg_1", {"type": "text", "text": "on it"}),
                    (
                        "msg_1",
                        self.tool(
                            "shell",
                            input={"command": "make"},
                            content=[{"type": "text", "text": "built ok"}],
                        ),
                    ),
                    (
                        "msg_1",
                        self.tool(
                            "grep",
                            status="error",
                            error={"type": "tool.execution", "message": "no such dir"},
                        ),
                    ),
                ],
            )

            info, messages = opencode_export.load_session("ses_v2", path)
            rendered = opencode_export.build_html(info, messages)

        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "idle"])
        self.assertIn("please &lt;fix&gt; it", rendered)
        self.assertIn("on it", rendered)
        self.assertIn("built ok", rendered)
        self.assertIn('<div class="res-body error">no such dir</div>', rendered)
        self.assertEqual(rendered.count('class="message msg-'), 2)
        self.assertIn("claude-opus-4-6", rendered)


class SessionCacheTests(unittest.TestCase):
    """Parsed sessions are reused until their file changes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache_file = self.root / "cache" / "sessions.pickle"
        self.pi = self.root / "pi"
        self.omp = self.root / "omp"
        patches = [
            patch.object(
                cost_dashboard,
                "SESSIONS_DIRS",
                [(self.pi, "pi", "standard"), (self.omp, "omp", "standard")],
            ),
            patch.object(cost_dashboard, "SESSION_CACHE", None),
            patch.dict(cost_dashboard.SESSION_REGISTRY, clear=True),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def use_cache(self) -> None:
        """Start the cache the way a freshly started dashboard would."""
        cost_dashboard.SESSION_CACHE = cost_dashboard.SessionCache(self.cache_file)

    def reply(self, reply_id: str, tokens: int, second: int = 1) -> dict:
        return {
            "type": "message",
            "id": reply_id,
            "timestamp": f"2026-08-09T10:00:{second:02d}Z",
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-6",
                "usage": {"input": tokens, "cost": {"total": tokens / 100}},
            },
        }

    def write(self, path: Path, session_id: str, replies: list[dict]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [{"type": "session", "id": session_id, "cwd": "/work"}, *replies]
        path.write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
        return path

    def append(self, path: Path, reply: dict) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(reply) + "\n")

    def totals(self) -> tuple:
        projects, stats = cost_dashboard.collect_all_stats()
        return (
            stats["total_sessions"],
            stats["total_messages"],
            stats["total_tokens"],
            round(stats["total_cost"], 6),
            {day: d["messages"] for day, d in stats["daily_stats"].items()},
            sorted(s["uid"] for p in projects for s in p["sessions"]),
        )

    def uncached_totals(self) -> tuple:
        with patch.object(cost_dashboard, "SESSION_CACHE", None):
            return self.totals()

    def count_parses(self, name: str = "parse_session_file"):
        return patch.object(cost_dashboard, name, wraps=getattr(cost_dashboard, name))

    def test_a_file_is_parsed_again_only_after_it_changes(self):
        old = self.write(self.pi / "proj" / "old.jsonl", "old", [self.reply("a", 100)])
        new = self.write(self.pi / "proj" / "new.jsonl", "new", [self.reply("a", 200)])
        self.use_cache()

        with self.count_parses() as parse:
            first = self.totals()
            self.assertEqual(parse.call_count, 2)
            self.assertEqual(self.totals(), first)
            self.assertEqual(parse.call_count, 2)

            self.append(new, self.reply("b", 50, second=2))
            self.assertEqual(self.totals()[:3], (2, 3, 350))
            self.assertEqual([c.args[0] for c in parse.call_args_list[2:]], [new])

        self.assertEqual(first[:3], (2, 2, 300))
        self.assertEqual(self.totals(), self.uncached_totals())
        self.assertTrue(old.exists())

    def test_results_are_kept_across_a_restart(self):
        self.write(self.pi / "proj" / "s.jsonl", "s", [self.reply("a", 100)])
        self.use_cache()
        first = self.totals()

        self.use_cache()
        with self.count_parses() as parse:
            self.assertEqual(self.totals(), first)
        parse.assert_not_called()

    def test_changed_code_or_pricing_discards_the_cache(self):
        self.write(self.pi / "proj" / "s.jsonl", "s", [self.reply("a", 100)])
        self.use_cache()
        self.totals()

        with patch.object(cost_dashboard, "_cache_fingerprint", return_value="other"):
            self.use_cache()
        self.assertEqual(cost_dashboard.SESSION_CACHE.entries, {})

    def test_deleted_sessions_are_dropped(self):
        path = self.write(self.pi / "proj" / "s.jsonl", "s", [self.reply("a", 100)])
        self.write(self.pi / "proj" / "t.jsonl", "t", [self.reply("a", 100)])
        self.use_cache()
        self.assertEqual(self.totals()[0], 2)

        path.unlink()
        self.assertEqual(self.totals()[0], 1)
        self.assertFalse(
            [key for _, key in cost_dashboard.SESSION_CACHE.entries if key == str(path)]
        )

    def test_omp_forks_stay_deduplicated(self):
        project = self.omp / "proj"
        shared = [self.reply("a", 100), self.reply("b", 100, second=2)]
        original = self.write(project / "1-original.jsonl", "original", shared)
        fork = self.write(
            project / "2-fork.jsonl", "fork", [*shared, self.reply("c", 30, second=3)]
        )
        self.use_cache()

        with self.count_parses("analyze_jsonl_file") as parse:
            self.assertEqual(self.totals()[1:3], (3, 230))
            self.assertEqual(self.totals()[1:3], (3, 230))
            self.assertEqual(parse.call_count, 2)

            # A new reply in the fork leaves the original alone.
            parse.reset_mock()
            self.append(fork, self.reply("d", 5, second=4))
            self.assertEqual(self.totals()[1:3], (4, 235))
            self.assertEqual([c.args[0] for c in parse.call_args_list], [fork])

            # A new reply in the original does not change what the fork repeats.
            parse.reset_mock()
            self.append(original, self.reply("e", 7, second=5))
            self.assertEqual(self.totals()[1:3], (5, 242))
            self.assertEqual([c.args[0] for c in parse.call_args_list], [original])
        self.assertEqual(self.totals(), self.uncached_totals())

        # Without the original, the fork's copies are the only ones left.
        original.unlink()
        with self.count_parses("analyze_jsonl_file") as parse:
            self.assertEqual(self.totals()[1:3], (4, 235))
            self.assertEqual([c.args[0] for c in parse.call_args_list], [fork])
        self.assertEqual(self.totals(), self.uncached_totals())

    def test_worker_processes_give_the_same_results(self):
        self.write(self.pi / "proj" / "a.jsonl", "a", [self.reply("a", 100)])
        self.write(self.pi / "proj" / "a" / "sub.jsonl", "sub", [self.reply("a", 10)])
        self.write(self.pi / "other" / "b.jsonl", "b", [self.reply("a", 200)])
        shared = [self.reply("a", 1000)]
        self.write(self.omp / "proj" / "1-original.jsonl", "original", shared)
        self.write(
            self.omp / "proj" / "2-fork.jsonl",
            "fork",
            [*shared, self.reply("b", 3000, second=2)],
        )
        expected = self.uncached_totals()
        self.assertEqual(expected[1:3], (5, 4310))
        self.use_cache()

        with (
            patch.object(cost_dashboard, "PARALLEL_PARSE_MIN_BYTES", 0),
            self.count_parses() as parse,
            self.count_parses("analyze_jsonl_file") as analyze,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.totals(), expected)
        # Everything was parsed by the workers, none of it in this process.
        parse.assert_not_called()
        analyze.assert_not_called()

    def test_a_cache_file_cannot_load_arbitrary_objects(self):
        self.cache_file.parent.mkdir(parents=True)
        fingerprint = cost_dashboard._cache_fingerprint()
        self.cache_file.write_bytes(pickle.dumps((fingerprint, {"x": Path("evil")})))

        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.use_cache()
        self.assertEqual(cost_dashboard.SESSION_CACHE.entries, {})
        self.assertIn("Ignoring unreadable session cache", output.getvalue())


class OpenCodeRenderTests(unittest.TestCase):
    """The transcript is assembled from message and tool text that the model
    produced, so markup in it has to stay inert."""

    def test_tags_inside_inline_code_are_escaped(self):
        rendered = opencode_export.render_text("use `agy --conversation <id>` here")
        self.assertIn("&lt;id&gt;", rendered)
        self.assertNotIn("<id>", rendered)

    def test_script_tags_are_escaped(self):
        rendered = opencode_export.render_text("<script>alert(1)</script>")
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)

    def test_inline_formatting_does_not_rewrite_code_blocks(self):
        # A backtick inside a fenced block must stay a literal backtick rather
        # than turning into an inline-code tag and breaking the nesting.
        rendered = opencode_export.render_text("intro\n```py\nx = `f({1})`\n```\nout")
        self.assertIn("<pre><code>x = `f({1})`", rendered)
        self.assertEqual(rendered.count("inline-code"), 0)

    def test_tool_output_is_truncated(self):
        part = {
            "type": "tool",
            "tool": "bash",
            "state": {
                "status": "completed",
                "input": {"command": "cat big"},
                "output": "y" * (opencode_export.MAX_OUTPUT_CHARS * 3),
            },
        }
        rendered = opencode_export.render_tool(part)
        self.assertIn("truncated", rendered)
        self.assertLess(len(rendered), opencode_export.MAX_OUTPUT_CHARS * 2)

    def test_transcript_html_is_balanced(self):
        rendered = opencode_export.render_text("a <b> c `d` **e**")
        self.assertEqual(rendered.count("<strong>"), rendered.count("</strong>"))
        self.assertEqual(
            rendered.count('<code class="inline-code">'),
            rendered.count("</code>"),
        )


if __name__ == "__main__":
    unittest.main()
