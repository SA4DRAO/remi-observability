#!/usr/bin/env python3
"""Convert Claude Code session transcripts (*.jsonl) into OTLP traces for Remi.

Reads Claude Code session files (default ~/.claude/projects, recursive), builds
one OTLP trace per session with:
  - a root span "claude_code.session" covering the full session duration
  - one child span per assistant API message ("claude_code.llm_request") with token usage
    (Claude Code writes one JSONL line per content block of the same message;
    lines are grouped by message.id so usage is counted exactly once)
  - one child span per tool_use ("claude_code.tool"), parented to its message's
    llm span, with duration if the matching tool_result is found

Span/trace IDs are deterministic hashes of sessionId/message.id/tool_use id so
re-running never duplicates data in Remi.

Usage:
  python3 scripts/cc_to_otlp.py --dry-run
  python3 scripts/cc_to_otlp.py --out /tmp/traces.json
  python3 scripts/cc_to_otlp.py --endpoint http://localhost:3100/v1/traces
"""
import argparse
import hashlib
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ── Constants ──────────────────────────────────────────────────────────────────

DEFAULT_DIR = os.path.expanduser("~/.claude/projects")
DEFAULT_ENDPOINT = "http://localhost:3100/v1/traces"
DEFAULT_KEY_FALLBACK = "acme-ingest-key"
BATCH_SIZE = 200
MAX_TEXT_ATTR_LEN = 500

NS = 1_000_000_000


# ── Deterministic ID generation ───────────────────────────────────────────────

def hex_id_from_string(s: str, n_bytes: int) -> str:
    """Deterministic hex ID from a string (hashlib sha256, truncated)."""
    h = hashlib.sha256(s.encode("utf-8")).hexdigest()
    return h[: n_bytes * 2]


# ── Attribute helpers ─────────────────────────────────────────────────────────

def attr_str(key: str, value: str) -> dict:
    return {"key": key, "value": {"stringValue": truncate(value)}}


def attr_int(key: str, value: int) -> dict:
    return {"key": key, "value": {"intValue": value}}


def attr_list(key: str, values: list) -> dict:
    """Build an array-of-string attribute."""
    return {
        "key": key,
        "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in values]}},
    }


def truncate(s: str, limit: int = MAX_TEXT_ATTR_LEN) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + "…"


# ── Timestamp parsing ────────────────────────────────────────────────────────

def parse_iso_to_ns(ts: str) -> int:
    """Parse an ISO timestamp to Unix nanoseconds."""
    ts = ts.strip()
    # Handle Z suffix
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        # Fallback: strip fractional seconds and try again
        dt = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * NS)


# ── Transcript parsing ───────────────────────────────────────────────────────

class SessionData:
    def __init__(self):
        self.session_id = ""
        self.version = ""
        self.cwd = ""
        self.git_branch = ""
        self.first_ts_ns = None
        self.last_ts_ns = None
        # Grouped by message.id: msg_id -> aggregated message dict
        self.messages = {}
        self.tool_results = {}  # tool_use_id -> {timestamp, ts_ns, content}


USAGE_FIELDS = [
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
]


def _merge_message(sess: SessionData, msg_id: str, obj: dict, ts_ns: int):
    """Merge one assistant JSONL line into its message group (by message.id)."""
    msg = obj.get("message", {})
    model = msg.get("model", "")
    usage = msg.get("usage", {}) or {}
    stop_reason = msg.get("stop_reason")
    content = msg.get("content", [])

    text_parts = []
    thinking_parts = []
    tool_uses = []

    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                text_parts.append(item.get("text", ""))
            elif item_type == "thinking":
                thinking_parts.append(item.get("thinking", ""))
            elif item_type == "tool_use":
                tool_uses.append({
                    "id": item.get("id", ""),
                    "name": item.get("name", ""),
                    "input": item.get("input", {}),
                })

    entry = sess.messages.setdefault(msg_id, {
        "message_id": msg_id,
        "ts_min_ns": ts_ns,
        "ts_max_ns": ts_ns,
        "model": model,
        "stop_reason": stop_reason,
        "usage": {},
        "text_parts": [],
        "thinking_parts": [],
        "tool_uses": [],
    })

    # Update time range
    if ts_ns < entry["ts_min_ns"]:
        entry["ts_min_ns"] = ts_ns
    if ts_ns > entry["ts_max_ns"]:
        entry["ts_max_ns"] = ts_ns

    # Keep first non-empty model / stop_reason seen
    if model and not entry["model"]:
        entry["model"] = model
    if stop_reason and not entry["stop_reason"]:
        entry["stop_reason"] = stop_reason

    # Usage: take the maximum of each numeric field across lines
    # (streaming records can carry partial early values)
    for k in USAGE_FIELDS:
        v = usage.get(k)
        if isinstance(v, (int, float)):
            cur = entry["usage"].get(k)
            if cur is None or v > cur:
                entry["usage"][k] = v

    # Accumulate content parts (dedupe identical blocks that repeat across lines)
    for t in text_parts:
        if t and t not in entry["text_parts"]:
            entry["text_parts"].append(t)
    for t in thinking_parts:
        if t and t not in entry["thinking_parts"]:
            entry["thinking_parts"].append(t)
    for tu in tool_uses:
        tid = tu.get("id", "")
        if tid and all(x["id"] != tid for x in entry["tool_uses"]):
            entry["tool_uses"].append(tu)


def load_transcripts(dir_path: str, since: str = None):
    """Recursively find and parse all .jsonl files under dir_path.

    Returns dict: session_id -> SessionData
    """
    sessions = {}
    since_dt = None
    if since:
        try:
            since_dt = datetime.fromisoformat(since)
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            print(f"Warning: invalid --since date '{since}', ignoring", file=sys.stderr)

    for root, _dirs, files in os.walk(dir_path):
        for fname in sorted(files):
            if not fname.endswith(".jsonl"):
                continue
            fpath = os.path.join(root, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    for line_no, line in enumerate(f, 1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        ts_str = obj.get("timestamp")
                        if not ts_str:
                            continue

                        ts_ns = parse_iso_to_ns(ts_str)

                        # Filter by --since
                        if since_dt:
                            since_ns = int(since_dt.timestamp() * NS)
                            if ts_ns < since_ns:
                                continue

                        session_id = obj.get("sessionId", "")
                        if not session_id:
                            continue

                        sess = sessions.setdefault(session_id, SessionData())
                        sess.session_id = session_id

                        # Update metadata
                        if obj.get("version"):
                            sess.version = obj["version"]
                        if obj.get("cwd"):
                            sess.cwd = obj["cwd"]
                        if obj.get("gitBranch"):
                            sess.git_branch = obj["gitBranch"]

                        # Track first/last timestamps
                        if sess.first_ts_ns is None or ts_ns < sess.first_ts_ns:
                            sess.first_ts_ns = ts_ns
                        if sess.last_ts_ns is None or ts_ns > sess.last_ts_ns:
                            sess.last_ts_ns = ts_ns

                        msg_type = obj.get("type")

                        if msg_type == "assistant":
                            msg = obj.get("message", {})
                            msg_id = msg.get("id") or ""
                            if not msg_id:
                                # Fallback for older formats without message.id
                                msg_id = obj.get("uuid", "") or f"no-id-{len(sess.messages)}"
                            _merge_message(sess, msg_id, obj, ts_ns)

                        elif msg_type == "user":
                            msg = obj.get("message", {})
                            content = msg.get("content")

                            if isinstance(content, list):
                                for item in content:
                                    if isinstance(item, dict) and item.get("type") == "tool_result":
                                        tool_use_id = item.get("tool_use_id", "")
                                        if tool_use_id:
                                            sess.tool_results[tool_use_id] = {
                                                "timestamp": ts_str,
                                                "ts_ns": ts_ns,
                                                "content": item.get("content", ""),
                                            }
            except (OSError, IOError):
                continue

    return sessions


# ── OTLP span building ───────────────────────────────────────────────────────

def build_span(
    name: str,
    kind: int,
    start_ns: int,
    end_ns: int,
    trace_id: str,
    span_id: str,
    parent_id: str = None,
    attributes: dict = None,
    error: bool = False,
) -> dict:
    """Build an OTLP span dict."""
    s = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": [],
        "status": {"code": 2, "message": "error"} if error else {"code": 1},
    }
    if parent_id:
        s["parentSpanId"] = parent_id
    if attributes:
        for k, v in attributes.items():
            if isinstance(v, int):
                s["attributes"].append(attr_int(k, v))
            elif isinstance(v, list):
                s["attributes"].append(attr_list(k, v))
            else:
                s["attributes"].append(attr_str(k, str(v)))
    return s


def build_session_spans(sess: SessionData) -> dict:
    """Build OTLP resourceSpans for one session."""
    trace_id = hex_id_from_string(f"trace:{sess.session_id}", 16)
    root_span_id = hex_id_from_string(f"root:{sess.session_id}", 8)

    start_ns = sess.first_ts_ns or 0
    end_ns = sess.last_ts_ns or start_ns

    # Resource attributes
    resource_attrs = [
        attr_str("service.name", "claude-code"),
    ]
    if sess.version:
        resource_attrs.append(attr_str("service.version", sess.version))
    if sess.cwd:
        resource_attrs.append(attr_str("host.name", truncate(os.path.basename(sess.cwd))))

    spans = []

    # Root session span
    root_attrs = {
        "session.id": sess.session_id,
        "gen_ai.conversation.id": sess.session_id,
    }
    if sess.git_branch:
        root_attrs["git.branch"] = truncate(sess.git_branch)
    spans.append(build_span(
        "claude_code.session",
        kind=1,  # INTERNAL
        start_ns=start_ns,
        end_ns=end_ns,
        trace_id=trace_id,
        span_id=root_span_id,
        attributes=root_attrs,
    ))

    # LLM request spans and tool spans — one llm span per message.id
    for msg_id in sorted(sess.messages.keys()):
        msg = sess.messages[msg_id]
        usage = msg.get("usage", {})
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        cache_read = usage.get("cache_read_input_tokens", 0)
        cache_creation = usage.get("cache_creation_input_tokens", 0)

        # Span id derived from session + message.id (unique across sessions)
        llm_span_id = hex_id_from_string(f"llm:{sess.session_id}:{msg_id}", 8)

        # Duration spans the actual recorded lines for this message
        llm_start = msg["ts_min_ns"]
        llm_end = msg["ts_max_ns"]

        llm_attrs = {
            "session.id": sess.session_id,
            "gen_ai.conversation.id": sess.session_id,
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "anthropic",
            "gen_ai.system": "anthropic",
            "gen_ai.request.model": msg.get("model", ""),
            "gen_ai.response.model": msg.get("model", ""),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read,
            "gen_ai.usage.input_tokens": input_tokens,
            "gen_ai.usage.output_tokens": output_tokens,
            "gen_ai.usage.cache_read_input_tokens": cache_read,
        }
        if cache_creation:
            llm_attrs["cache_creation_input_tokens"] = cache_creation
        stop_reason = msg.get("stop_reason")
        if stop_reason:
            llm_attrs["gen_ai.response.finish_reasons"] = [stop_reason]

        spans.append(build_span(
            "claude_code.llm_request",
            kind=3,  # CLIENT
            start_ns=llm_start,
            end_ns=llm_end,
            trace_id=trace_id,
            span_id=llm_span_id,
            parent_id=root_span_id,
            attributes=llm_attrs,
        ))

        # Tool use spans — parented to this message's llm span
        for tool in msg.get("tool_uses", []):
            tool_id = tool.get("id", "")
            tool_name = tool.get("name", "")
            # Span id derived from session + tool_use id (toolu_...), unique across sessions
            tool_span_id = hex_id_from_string(f"tool:{sess.session_id}:{tool_id}", 8)

            tool_start = msg["ts_min_ns"]
            tool_end = msg["ts_max_ns"]  # default: within the message window

            # Look for matching tool_result to compute actual duration
            result = sess.tool_results.get(tool_id)
            if result:
                result_ts = result.get("ts_ns")
                if result_ts and result_ts > tool_start:
                    tool_end = result_ts

            tool_attrs = {
                "session.id": sess.session_id,
                "gen_ai.conversation.id": sess.session_id,
                "span.type": "tool",
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": tool_name,
                "tool_name": tool_name,
            }

            spans.append(build_span(
                "claude_code.tool",
                kind=3,  # CLIENT
                start_ns=tool_start,
                end_ns=tool_end,
                trace_id=trace_id,
                span_id=tool_span_id,
                parent_id=llm_span_id,
                attributes=tool_attrs,
            ))

    return {
        "resource": {"attributes": resource_attrs},
        "scopeSpans": [{
            "scope": {"name": "cc-to-otlp"},
            "spans": spans,
        }],
    }


# ── Sending ──────────────────────────────────────────────────────────────────

def send_batch(endpoint: str, key: str, payload: dict) -> bool:
    """Send one batch of OTLP JSON to the endpoint."""
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    req = urllib.request.Request(endpoint, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", errors="replace")
            if 200 <= status < 300:
                return True
            else:
                print(f"  HTTP {status}: {body[:200]}", file=sys.stderr)
                return False
    except Exception as e:
        print(f"  Send failed: {e}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Convert Claude Code session transcripts to OTLP traces for Remi."
    )
    parser.add_argument("--dir", default=DEFAULT_DIR,
                        help=f"Directory containing .jsonl transcripts (default: {DEFAULT_DIR})")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT,
                        help=f"OTLP HTTP endpoint (default: {DEFAULT_ENDPOINT})")
    parser.add_argument("--key", default=None,
                        help="Ingest API key (default: $REMI_INGEST_KEY or acme-ingest-key)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print counts only, send nothing")
    parser.add_argument("--out", default=None,
                        help="Write OTLP JSON to this file instead of sending")
    parser.add_argument("--since", default=None,
                        help="Only include events since this ISO date (e.g. 2024-01-01)")
    args = parser.parse_args()

    key = args.key or os.environ.get("REMI_INGEST_KEY") or DEFAULT_KEY_FALLBACK

    # Load transcripts
    if not os.path.isdir(args.dir):
        print(f"Error: directory not found: {args.dir}", file=sys.stderr)
        sys.exit(1)

    sessions = load_transcripts(args.dir, since=args.since)

    if not sessions:
        print("No sessions found.")
        sys.exit(0)

    # Build OTLP payloads
    all_resource_spans = []
    total_spans = 0
    total_llm = 0
    total_tools = 0

    for session_id in sorted(sessions.keys()):
        sess = sessions[session_id]
        rs = build_session_spans(sess)
        all_resource_spans.append(rs)
        n_spans = len(rs["scopeSpans"][0]["spans"])
        total_spans += n_spans
        total_llm += sum(1 for s in rs["scopeSpans"][0]["spans"] if s["name"] == "claude_code.llm_request")
        total_tools += sum(1 for s in rs["scopeSpans"][0]["spans"] if s["name"] == "claude_code.tool")

    print(f"Sessions: {len(all_resource_spans)}")
    print(f"Spans: {total_spans} ({total_llm} LLM requests, {total_tools} tool calls)")

    if args.dry_run:
        print("Dry run: no data sent.")
        sys.exit(0)

    if args.out:
        payload = {"resourceSpans": all_resource_spans}
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        print(f"Wrote {total_spans} spans to {args.out}")
        sys.exit(0)

    # Send in batches of BATCH_SIZE spans
    flat_batches = []
    current_batch = []
    current_count = 0

    for rs in all_resource_spans:
        for scope_span in rs["scopeSpans"]:
            for span in scope_span["spans"]:
                if current_count >= BATCH_SIZE:
                    flat_batches.append(current_batch)
                    current_batch = []
                    current_count = 0
                current_batch.append((rs, scope_span["scope"], span))
                current_count += 1

    if current_batch:
        flat_batches.append(current_batch)

    sent_ok = 0
    sent_fail = 0
    for i, batch in enumerate(flat_batches, 1):
        # Reconstruct resourceSpans for this batch
        batch_rs = {}
        for rs, scope, span in batch:
            rs_key = id(rs)
            if rs_key not in batch_rs:
                batch_rs[rs_key] = {
                    "resource": rs["resource"],
                    "scopeSpans": [],
                }
            found = False
            for ss in batch_rs[rs_key]["scopeSpans"]:
                if ss["scope"] == scope:
                    ss["spans"].append(span)
                    found = True
                    break
            if not found:
                batch_rs[rs_key]["scopeSpans"].append({"scope": scope, "spans": [span]})

        payload = {"resourceSpans": list(batch_rs.values())}
        n = len(batch)
        ok = send_batch(args.endpoint, key, payload)
        if ok:
            sent_ok += n
        else:
            sent_fail += n
        print(f"Batch {i}/{len(flat_batches)}: sent {n} spans")

    print(f"Done: {sent_ok} spans sent successfully, {sent_fail} failed.")
    sys.exit(0 if sent_fail == 0 else 1)


if __name__ == "__main__":
    main()
