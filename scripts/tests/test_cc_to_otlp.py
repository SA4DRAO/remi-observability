#!/usr/bin/env python3
"""Unit tests for scripts/cc_to_otlp.py using a tiny synthetic transcript."""
import json
import os
import sys
import tempfile
import unittest

# Add scripts dir to path so we can import cc_to_otlp
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cc_to_otlp import (
    hex_id_from_string,
    parse_iso_to_ns,
    load_transcripts,
    build_session_spans,
    truncate,
)


def make_synthetic_transcript():
    """Create a minimal but realistic Claude Code session transcript.

    Note: assistant lines carry message.id; here each message has one line.
    """
    lines = [
        # System message (should be ignored for span building but sets metadata)
        {
            "type": "system",
            "timestamp": "2024-01-15T10:00:00.000Z",
            "sessionId": "test-session-abc",
            "uuid": "sys-001",
            "parentUuid": None,
            "cwd": "/home/user/myproject",
            "gitBranch": "main",
            "version": "1.0.42",
            "isSidechain": False,
        },
        # User message (prompt)
        {
            "type": "user",
            "timestamp": "2024-01-15T10:00:01.000Z",
            "sessionId": "test-session-abc",
            "uuid": "user-001",
            "parentUuid": "sys-001",
            "cwd": "/home/user/myproject",
            "gitBranch": "main",
            "version": "1.0.42",
            "isSidechain": False,
            "message": {
                "role": "user",
                "content": "Please fix the bug in main.py",
            },
        },
        # Assistant message with LLM usage and tool_use
        {
            "type": "assistant",
            "timestamp": "2024-01-15T10:00:05.000Z",
            "sessionId": "test-session-abc",
            "uuid": "asst-001",
            "parentUuid": "user-001",
            "cwd": "/home/user/myproject",
            "gitBranch": "main",
            "version": "1.0.42",
            "isSidechain": False,
            "message": {
                "id": "msg_001",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 1500,
                    "output_tokens": 200,
                    "cache_read_input_tokens": 800,
                    "cache_creation_input_tokens": 100,
                },
                "content": [
                    {"type": "text", "text": "Let me look at the file."},
                    {"type": "thinking", "thinking": "Analyzing the bug..."},
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "read_file",
                        "input": {"path": "main.py"},
                    },
                ],
            },
        },
        # User message with tool_result
        {
            "type": "user",
            "timestamp": "2024-01-15T10:00:07.000Z",
            "sessionId": "test-session-abc",
            "uuid": "user-002",
            "parentUuid": "asst-001",
            "cwd": "/home/user/myproject",
            "gitBranch": "main",
            "version": "1.0.42",
            "isSidechain": False,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": "print('hello')",
                    }
                ],
            },
        },
        # Second assistant message
        {
            "type": "assistant",
            "timestamp": "2024-01-15T10:00:10.000Z",
            "sessionId": "test-session-abc",
            "uuid": "asst-002",
            "parentUuid": "user-002",
            "cwd": "/home/user/myproject",
            "gitBranch": "main",
            "version": "1.0.42",
            "isSidechain": False,
            "message": {
                "id": "msg_002",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 2000,
                    "output_tokens": 300,
                    "cache_read_input_tokens": 1200,
                    "cache_creation_input_tokens": 0,
                },
                "content": [
                    {"type": "text", "text": "Fixed the bug."},
                ],
            },
        },
    ]
    return lines


class TestCcToOtlp(unittest.TestCase):
    def setUp(self):
        """Create a temp directory with a synthetic transcript."""
        self.tmpdir = tempfile.mkdtemp()
        self.transcript_path = os.path.join(self.tmpdir, "test-session.jsonl")
        lines = make_synthetic_transcript()
        with open(self.transcript_path, "w") as f:
            for line in lines:
                f.write(json.dumps(line) + "\n")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir)

    def test_parse_iso_to_ns(self):
        ns = parse_iso_to_ns("2024-01-15T10:00:00.000Z")
        self.assertIsInstance(ns, int)
        self.assertGreater(ns, 0)
        # Verify it's roughly the right value (Jan 15 2024 ~ 1.7e9 seconds)
        self.assertGreater(ns // 1_000_000_000, 1_700_000_000)

    def test_hex_id_deterministic(self):
        id1 = hex_id_from_string("trace:test-session-abc", 16)
        id2 = hex_id_from_string("trace:test-session-abc", 16)
        self.assertEqual(id1, id2)
        self.assertEqual(len(id1), 32)  # 16 bytes = 32 hex chars

        id3 = hex_id_from_string("root:test-session-abc", 8)
        self.assertEqual(len(id3), 16)  # 8 bytes = 16 hex chars

        # Different inputs produce different IDs
        self.assertNotEqual(id1, hex_id_from_string("trace:other-session", 16))

    def test_truncate(self):
        self.assertEqual(truncate("short"), "short")
        long_str = "a" * 600
        result = truncate(long_str)
        self.assertEqual(len(result), 501)  # 500 chars + ellipsis
        self.assertTrue(result.endswith("…"))

    def test_load_transcripts(self):
        sessions = load_transcripts(self.tmpdir)
        self.assertIn("test-session-abc", sessions)
        sess = sessions["test-session-abc"]
        self.assertEqual(sess.session_id, "test-session-abc")
        self.assertEqual(sess.version, "1.0.42")
        self.assertEqual(sess.cwd, "/home/user/myproject")
        self.assertEqual(sess.git_branch, "main")
        # Messages are now grouped by message.id
        self.assertEqual(len(sess.messages), 2)
        self.assertIn("msg_001", sess.messages)
        self.assertIn("msg_002", sess.messages)
        self.assertIn("toolu_01", sess.tool_results)

    def test_build_session_spans_structure(self):
        sessions = load_transcripts(self.tmpdir)
        sess = sessions["test-session-abc"]
        rs = build_session_spans(sess)

        # Check resource attributes
        resource_attrs = {a["key"]: a["value"]["stringValue"] for a in rs["resource"]["attributes"]}
        self.assertEqual(resource_attrs["service.name"], "claude-code")
        self.assertEqual(resource_attrs["service.version"], "1.0.42")

        # Check scopeSpans
        self.assertEqual(len(rs["scopeSpans"]), 1)
        spans = rs["scopeSpans"][0]["spans"]

        # Should have: 1 root + 2 llm_request + 1 tool = 4 spans
        self.assertEqual(len(spans), 4)

        # Root span
        root = spans[0]
        self.assertEqual(root["name"], "claude_code.session")
        self.assertEqual(root["kind"], 1)  # INTERNAL
        self.assertIsNone(root.get("parentSpanId"))

        # All spans share the same trace ID
        trace_ids = {s["traceId"] for s in spans}
        self.assertEqual(len(trace_ids), 1)

        # LLM request spans
        llm_spans = [s for s in spans if s["name"] == "claude_code.llm_request"]
        self.assertEqual(len(llm_spans), 2)
        for llm in llm_spans:
            self.assertEqual(llm["kind"], 3)  # CLIENT
            self.assertEqual(llm["parentSpanId"], root["spanId"])
            attrs = {a["key"]: a["value"] for a in llm["attributes"]}
            self.assertEqual(attrs["gen_ai.request.model"]["stringValue"], "claude-sonnet-4-5")
            self.assertEqual(attrs["gen_ai.response.model"]["stringValue"], "claude-sonnet-4-5")
            self.assertEqual(attrs["gen_ai.system"]["stringValue"], "anthropic")
            self.assertEqual(attrs["gen_ai.provider.name"]["stringValue"], "anthropic")
            self.assertEqual(attrs["gen_ai.operation.name"]["stringValue"], "chat")
            self.assertIn("gen_ai.usage.input_tokens", attrs)
            self.assertIn("gen_ai.usage.output_tokens", attrs)
            self.assertIn("gen_ai.usage.cache_read_input_tokens", attrs)
            # Also check the collector-compatible aliases
            self.assertIn("input_tokens", attrs)
            self.assertIn("output_tokens", attrs)
            self.assertIn("cache_read_tokens", attrs)
            # finish_reasons present when stop_reason known
            fr = attrs.get("gen_ai.response.finish_reasons")
            self.assertIsNotNone(fr)
            self.assertIn(fr["arrayValue"]["values"][0]["stringValue"], ("tool_use", "end_turn"))

        # Tool span
        tool_spans = [s for s in spans if s["name"] == "claude_code.tool"]
        self.assertEqual(len(tool_spans), 1)
        tool = tool_spans[0]
        self.assertEqual(tool["kind"], 3)  # CLIENT
        # Tool is parented to its message's llm span, not the root
        self.assertEqual(tool["parentSpanId"], llm_spans[0]["spanId"])
        attrs = {a["key"]: a["value"] for a in tool["attributes"]}
        self.assertEqual(attrs["span.type"]["stringValue"], "tool")
        self.assertEqual(attrs["tool_name"]["stringValue"], "read_file")
        self.assertEqual(attrs["gen_ai.operation.name"]["stringValue"], "execute_tool")
        self.assertEqual(attrs["gen_ai.tool.name"]["stringValue"], "read_file")

        # Tool duration should reflect the tool_result timestamp
        # Tool starts at 10:00:05, result at 10:00:07 => 2 seconds
        start_ns = int(tool["startTimeUnixNano"])
        end_ns = int(tool["endTimeUnixNano"])
        duration_s = (end_ns - start_ns) / 1_000_000_000
        self.assertAlmostEqual(duration_s, 2.0, places=0)

    def test_deterministic_ids_across_runs(self):
        """Running the conversion twice produces identical span/trace IDs."""
        sessions1 = load_transcripts(self.tmpdir)
        rs1 = build_session_spans(sessions1["test-session-abc"])
        ids1 = [(s["traceId"], s["spanId"]) for s in rs1["scopeSpans"][0]["spans"]]

        sessions2 = load_transcripts(self.tmpdir)
        rs2 = build_session_spans(sessions2["test-session-abc"])
        ids2 = [(s["traceId"], s["spanId"]) for s in rs2["scopeSpans"][0]["spans"]]

        self.assertEqual(ids1, ids2)

    def test_since_filter(self):
        """--since filters out events before the given date."""
        sessions = load_transcripts(self.tmpdir, since="2024-01-15T10:00:06.000Z")
        sess = sessions["test-session-abc"]
        # Only the second assistant message (at 10:00:10) should remain
        self.assertEqual(len(sess.messages), 1)
        self.assertIn("msg_002", sess.messages)

    def test_no_full_prompts_in_attributes(self):
        """No attribute should contain the full prompt text."""
        sessions = load_transcripts(self.tmpdir)
        sess = sessions["test-session-abc"]
        rs = build_session_spans(sess)
        for span in rs["scopeSpans"][0]["spans"]:
            for attr in span["attributes"]:
                val = attr["value"].get("stringValue", "")
                # The prompt "Please fix the bug in main.py" should not appear
                self.assertNotIn("Please fix the bug in main.py", val)

    def test_empty_directory(self):
        empty_dir = tempfile.mkdtemp()
        try:
            sessions = load_transcripts(empty_dir)
            self.assertEqual(sessions, {})
        finally:
            import shutil
            shutil.rmtree(empty_dir)

    def test_malformed_lines_skipped(self):
        """Malformed JSON lines are skipped without crashing."""
        with open(self.transcript_path, "a") as f:
            f.write("this is not valid json\n")
            f.write("\n")  # empty line
        sessions = load_transcripts(self.tmpdir)
        self.assertIn("test-session-abc", sessions)

    # ── Issue #4 specific tests ───────────────────────────────────────────────

    def test_one_message_multiple_lines_counts_once(self):
        """A single message.id spread over 4 content-block lines with identical
        usage must yield exactly ONE llm span with tokens counted once."""
        tmpdir = tempfile.mkdtemp()
        try:
            msg_id = "msg_multi"
            usage = {
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_read_input_tokens": 200,
                "cache_creation_input_tokens": 50,
            }
            base = {
                "type": "assistant",
                "sessionId": "sess-multi",
                "cwd": "/tmp/proj",
                "version": "1.0",
                "message": {
                    "id": msg_id,
                    "role": "assistant",
                    "model": "claude-sonnet-4-5",
                    "usage": dict(usage),
                },
            }
            blocks = [
                {"type": "thinking", "thinking": "step 1"},
                {"type": "text", "text": "here is some text"},
                {"type": "tool_use", "id": "toolu_a", "name": "read_file", "input": {}},
                {"type": "tool_use", "id": "toolu_b", "name": "write_file", "input": {}},
            ]
            ts_base = "2024-01-15T10:00:0%d.000Z"
            lines = []
            for i, block in enumerate(blocks):
                line = dict(base)
                line["timestamp"] = ts_base % i
                line["uuid"] = f"line-{i}"
                line["message"] = dict(base["message"])
                line["message"]["content"] = [block]
                lines.append(line)

            with open(os.path.join(tmpdir, "multi.jsonl"), "w") as f:
                for l in lines:
                    f.write(json.dumps(l) + "\n")

            sessions = load_transcripts(tmpdir)
            sess = sessions["sess-multi"]
            # Grouped into one message
            self.assertEqual(len(sess.messages), 1)
            self.assertIn(msg_id, sess.messages)

            rs = build_session_spans(sess)
            spans = rs["scopeSpans"][0]["spans"]
            llm_spans = [s for s in spans if s["name"] == "claude_code.llm_request"]
            self.assertEqual(len(llm_spans), 1)

            attrs = {a["key"]: a["value"] for a in llm_spans[0]["attributes"]}
            self.assertEqual(attrs["gen_ai.usage.input_tokens"]["intValue"], 1000)
            self.assertEqual(attrs["gen_ai.usage.output_tokens"]["intValue"], 500)
            self.assertEqual(attrs["gen_ai.usage.cache_read_input_tokens"]["intValue"], 200)

            # Span covers earliest..latest line timestamp
            start_ns = int(llm_spans[0]["startTimeUnixNano"])
            end_ns = int(llm_spans[0]["endTimeUnixNano"])
            self.assertLessEqual(start_ns, parse_iso_to_ns(ts_base % 0))
            self.assertGreaterEqual(end_ns, parse_iso_to_ns(ts_base % 3))

            # Both tool uses present, parented to the llm span
            tool_spans = [s for s in spans if s["name"] == "claude_code.tool"]
            self.assertEqual(len(tool_spans), 2)
            for t in tool_spans:
                self.assertEqual(t["parentSpanId"], llm_spans[0]["spanId"])
        finally:
            import shutil
            shutil.rmtree(tmpdir)

    def test_span_ids_unique_across_sessions(self):
        """Span ids must be unique across a multi-session fixture."""
        tmpdir = tempfile.mkdtemp()
        try:
            for sid in ("sess-a", "sess-b"):
                lines = [
                    {
                        "type": "system",
                        "timestamp": "2024-01-15T10:00:00.000Z",
                        "sessionId": sid,
                        "uuid": f"sys-{sid}",
                        "cwd": "/tmp/proj",
                        "version": "1.0",
                    },
                    {
                        "type": "assistant",
                        "timestamp": "2024-01-15T10:00:01.000Z",
                        "sessionId": sid,
                        "uuid": f"asst-{sid}",
                        "message": {
                            "id": "msg_shared_id",  # same message id in both sessions!
                            "role": "assistant",
                            "model": "claude-sonnet-4-5",
                            "usage": {"input_tokens": 10, "output_tokens": 5},
                            "content": [
                                {"type": "tool_use", "id": "toolu_shared", "name": "read_file", "input": {}}
                            ],
                        },
                    },
                ]
                with open(os.path.join(tmpdir, f"{sid}.jsonl"), "w") as f:
                    for l in lines:
                        f.write(json.dumps(l) + "\n")

            sessions = load_transcripts(tmpdir)
            all_span_ids = []
            for sid in sorted(sessions.keys()):
                rs = build_session_spans(sessions[sid])
                for s in rs["scopeSpans"][0]["spans"]:
                    all_span_ids.append(s["spanId"])

            self.assertEqual(len(all_span_ids), len(set(all_span_ids)),
                             f"duplicate span ids: {all_span_ids}")
        finally:
            import shutil
            shutil.rmtree(tmpdir)

    def test_output_byte_identical_on_rerun(self):
        """Running the conversion twice gives byte-identical output."""
        sessions1 = load_transcripts(self.tmpdir)
        rs1 = [build_session_spans(sessions1[k]) for k in sorted(sessions1)]
        out1 = json.dumps({"resourceSpans": rs1}, indent=2, sort_keys=True)

        sessions2 = load_transcripts(self.tmpdir)
        rs2 = [build_session_spans(sessions2[k]) for k in sorted(sessions2)]
        out2 = json.dumps({"resourceSpans": rs2}, indent=2, sort_keys=True)

        self.assertEqual(out1, out2)


class TestSendUsesApiKey(unittest.TestCase):
    def test_main_passes_cli_key_to_every_batch(self):
        from unittest import mock
        import cc_to_otlp
        with tempfile.TemporaryDirectory() as d:
            proj = os.path.join(d, "proj")
            os.makedirs(proj)
            with open(os.path.join(proj, "s.jsonl"), "w") as f:
                for line in make_synthetic_transcript():
                    f.write(json.dumps(line) + "\n")
            argv = ["cc_to_otlp.py", "--dir", d, "--key", "secret-key", "--endpoint", "http://x/v1/traces"]
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(cc_to_otlp, "send_batch", return_value=True) as sb:
                with self.assertRaises(SystemExit) as cm:
                    cc_to_otlp.main()
            self.assertEqual(cm.exception.code, 0)
            self.assertGreater(sb.call_count, 0)
            for call in sb.call_args_list:
                self.assertEqual(call.args[1], "secret-key")


if __name__ == "__main__":
    unittest.main()
