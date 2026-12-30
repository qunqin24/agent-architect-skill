#!/usr/bin/env python3
"""Validate Agent Kernel JSON Schemas (Draft 2020-12) and sample payloads.

Supports `jsonschema.Draft202012Validator` when installed and automatically
falls back to a zero-dependency stdlib Draft 2020-12 subset validator.

Usage:
    scripts/validate_schemas.py
    scripts/validate_schemas.py --force-fallback
    scripts/validate_schemas.py --schema run-config --file path/to/config.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

try:
    import jsonschema  # type: ignore
    from jsonschema import Draft202012Validator  # type: ignore

    HAS_JSONSCHEMA = True
except ImportError:
    jsonschema = None
    Draft202012Validator = None
    HAS_JSONSCHEMA = False


REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = REPO_ROOT / "assets"

SCHEMA_NAMES = (
    "session-message-part",
    "event-log",
    "run-config",
    "tool-def",
    "permission-rule",
)


def _json_equal(a: Any, b: Any) -> bool:
    """JSON-strict equality where bools never equal ints (unlike Python)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def _check_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


def _resolve_pointer(root: dict[str, Any], ref: str) -> Any:
    if ref == "#":
        return root
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported $ref (only local pointers supported): {ref}")
    current: Any = root
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(current):
                current = current[idx]
            else:
                raise KeyError(f"Pointer index out of range in $ref: {ref}")
        else:
            raise KeyError(f"Unresolvable $ref: {ref}")
    return current


class StdlibDraft202012Validator:
    """Zero-dependency Draft 2020-12 JSON Schema subset validator."""

    def __init__(self, schema: dict[str, Any]) -> None:
        self.root_schema = schema

    def validate(self, instance: Any) -> list[str]:
        return self._validate_node(instance, self.root_schema, "$")

    def _validate_node(
        self, instance: Any, schema: Any, path: str
    ) -> list[str]:
        if isinstance(schema, bool):
            return [] if schema else [f"{path}: schema is false"]
        if not isinstance(schema, dict):
            return [f"{path}: invalid schema node {type(schema).__name__}"]

        errors: list[str] = []

        # $ref (in Draft 2020-12, sibling keywords also apply)
        if "$ref" in schema:
            try:
                target = _resolve_pointer(self.root_schema, schema["$ref"])
            except (KeyError, ValueError) as exc:
                return [f"{path}: {exc}"]
            errors.extend(self._validate_node(instance, target, path))

        # type
        if "type" in schema:
            expected_types = schema["type"]
            if isinstance(expected_types, str):
                expected_types = [expected_types]
            if not any(_check_type(instance, t) for t in expected_types):
                errors.append(
                    f"{path}: expected type {expected_types}, got {type(instance).__name__}"
                )

        # const
        if "const" in schema:
            if not _json_equal(instance, schema["const"]):
                errors.append(
                    f"{path}: expected const {schema['const']!r}, got {instance!r}"
                )

        # enum
        if "enum" in schema:
            if not any(_json_equal(instance, opt) for opt in schema["enum"]):
                errors.append(
                    f"{path}: value {instance!r} not in enum {schema['enum']!r}"
                )

        # Numeric constraints
        if isinstance(instance, (int, float)) and not isinstance(instance, bool):
            if "minimum" in schema and instance < schema["minimum"]:
                errors.append(
                    f"{path}: {instance} < minimum {schema['minimum']}"
                )
            if "maximum" in schema and instance > schema["maximum"]:
                errors.append(
                    f"{path}: {instance} > maximum {schema['maximum']}"
                )
            if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
                errors.append(
                    f"{path}: {instance} <= exclusiveMinimum {schema['exclusiveMinimum']}"
                )
            if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
                errors.append(
                    f"{path}: {instance} >= exclusiveMaximum {schema['exclusiveMaximum']}"
                )

        # String constraints
        if isinstance(instance, str):
            if "minLength" in schema and len(instance) < schema["minLength"]:
                errors.append(
                    f"{path}: string length {len(instance)} < minLength {schema['minLength']}"
                )
            if "maxLength" in schema and len(instance) > schema["maxLength"]:
                errors.append(
                    f"{path}: string length {len(instance)} > maxLength {schema['maxLength']}"
                )
            if "pattern" in schema:
                if re.search(schema["pattern"], instance) is None:
                    errors.append(
                        f"{path}: {instance!r} does not match pattern {schema['pattern']!r}"
                    )

        # Array constraints
        if isinstance(instance, list):
            if "minItems" in schema and len(instance) < schema["minItems"]:
                errors.append(
                    f"{path}: array length {len(instance)} < minItems {schema['minItems']}"
                )
            if "maxItems" in schema and len(instance) > schema["maxItems"]:
                errors.append(
                    f"{path}: array length {len(instance)} > maxItems {schema['maxItems']}"
                )
            if schema.get("uniqueItems"):
                for i in range(len(instance)):
                    for j in range(i + 1, len(instance)):
                        if _json_equal(instance[i], instance[j]):
                            errors.append(
                                f"{path}: duplicate array items at indices {i} and {j}"
                            )
                            break
            if "items" in schema:
                item_schema = schema["items"]
                for idx, item in enumerate(instance):
                    errors.extend(
                        self._validate_node(item, item_schema, f"{path}[{idx}]")
                    )

        # Object constraints
        if isinstance(instance, dict):
            if "required" in schema:
                for req_key in schema["required"]:
                    if req_key not in instance:
                        errors.append(f"{path}: missing required property {req_key!r}")

            props = schema.get("properties", {})
            for key, val in instance.items():
                if key in props:
                    errors.extend(
                        self._validate_node(val, props[key], f"{path}.{key}")
                    )
                elif "additionalProperties" in schema:
                    addl = schema["additionalProperties"]
                    if addl is False:
                        errors.append(
                            f"{path}: unexpected additional property {key!r}"
                        )
                    elif isinstance(addl, dict):
                        errors.extend(
                            self._validate_node(val, addl, f"{path}.{key}")
                        )

        # Composition keywords
        if "allOf" in schema:
            for idx, sub in enumerate(schema["allOf"]):
                sub_errs = self._validate_node(instance, sub, path)
                if sub_errs:
                    errors.extend(
                        f"{err} (in allOf[{idx}])" for err in sub_errs
                    )

        if "anyOf" in schema:
            matched = False
            branch_errors: list[str] = []
            for idx, sub in enumerate(schema["anyOf"]):
                sub_errs = self._validate_node(instance, sub, path)
                if not sub_errs:
                    matched = True
                    break
                branch_errors.append(f"anyOf[{idx}]: {sub_errs[0]}")
            if not matched:
                errors.append(
                    f"{path}: failed all anyOf branches ({'; '.join(branch_errors)})"
                )

        if "oneOf" in schema:
            matches = 0
            branch_errors = []
            for idx, sub in enumerate(schema["oneOf"]):
                sub_errs = self._validate_node(instance, sub, path)
                if not sub_errs:
                    matches += 1
                else:
                    branch_errors.append(f"oneOf[{idx}]: {sub_errs[0]}")
            if matches != 1:
                detail = (
                    f"matched {matches} branches"
                    if matches > 1
                    else "; ".join(branch_errors[:3])
                )
                errors.append(
                    f"{path}: expected exactly 1 oneOf match, got {matches} ({detail})"
                )

        if "not" in schema:
            not_errs = self._validate_node(instance, schema["not"], path)
            if not not_errs:
                errors.append(f"{path}: instance matched forbidden 'not' schema")

        # Conditional keywords (if / then / else)
        if "if" in schema:
            if_errs = self._validate_node(instance, schema["if"], path)
            if not if_errs:
                if "then" in schema:
                    errors.extend(
                        self._validate_node(instance, schema["then"], path)
                    )
            else:
                if "else" in schema:
                    errors.extend(
                        self._validate_node(instance, schema["else"], path)
                    )

        return errors


def validate_instance(
    schema: dict[str, Any], instance: Any, force_fallback: bool = False
) -> list[str]:
    """Validate instance against schema; returns list of error messages."""
    if HAS_JSONSCHEMA and not force_fallback:
        validator = Draft202012Validator(schema)
        errs = sorted(validator.iter_errors(instance), key=lambda e: list(e.path))
        formatted: list[str] = []
        for err in errs:
            loc = "$"
            for part in err.absolute_path:
                loc += f"[{part}]" if isinstance(part, int) else f".{part}"
            formatted.append(f"{loc}: {err.message}")
        return formatted
    return StdlibDraft202012Validator(schema).validate(instance)


def resolve_schema_path(schema_arg: str) -> Path:
    candidate = Path(schema_arg)
    if candidate.is_file():
        return candidate
    clean = schema_arg.removesuffix(".schema.json").removesuffix(".json")
    asset_path = ASSETS_DIR / f"{clean}.schema.json"
    if asset_path.is_file():
        return asset_path
    raise FileNotFoundError(
        f"Schema not found: {schema_arg!r} (checked file path and {asset_path})"
    )


def load_all_schemas() -> dict[str, dict[str, Any]]:
    schemas: dict[str, dict[str, Any]] = {}
    for name in SCHEMA_NAMES:
        path = ASSETS_DIR / f"{name}.schema.json"
        if not path.is_file():
            raise FileNotFoundError(f"Missing required schema file: {path}")
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if HAS_JSONSCHEMA:
            Draft202012Validator.check_schema(data)
        schemas[name] = data
    return schemas


def build_self_test_cases() -> list[tuple[str, str, bool, dict[str, Any]]]:
    """Return (case_id, schema_name, expect_valid, payload) tuples."""
    sha_a = "a" * 64
    sha_b = "0123456789abcdef" * 4
    scope = {
        "tenant_id": "t_prod_01",
        "user_id": "u_alice",
        "workspace_id": "ws_kernel",
    }
    usage = {
        "input": 1200,
        "output": 350,
        "reasoning": 180,
        "cache_read": 900,
        "cache_write": 300,
    }
    usage_totals = {**usage, "cost_usd": 0.0145}
    provenance_untrusted = {
        "source": "external_untrusted",
        "source_ref": "tool_call:tc_web_01",
        "trust_level": "untrusted",
        "observed_at": 1735600001000,
        "origin_seq": 3,
    }

    base_run_config = {
        "mode": "normal",
        "budgets": {
            "max_turns": 25,
            "max_total_tokens": 200000,
            "timeout_ms": 600000,
            "max_verify_retries": 3,
        },
        "compaction": {
            "context_window_tokens": 128000,
            "reserve_share": 0.15,
            "reserve_min_tokens": 16000,
            "keep_recent_tokens": 20000,
            "summary_output_tokens": 8192,
        },
        "loop_detection": {
            "soft_threshold": 3,
            "hard_threshold": 5,
            "max_consecutive_tool_errors": 5,
        },
        "kv_cache": {
            "freeze_prefix": True,
            "canonical_tool_sorting": True,
        },
        "retry_policy": {
            "max_retries": 3,
            "base_delay_ms": 1000,
            "max_delay_ms": 15000,
            "retry_after_cap_ms": 60000,
            "timeout_max_retries": 2,
        },
    }

    return [
        # --- session-message-part: VALID cases ---
        (
            "smp_valid_session_full_q4",
            "session-message-part",
            True,
            {
                "id": "ses_sub_01",
                "scope": scope,
                "parent_session_id": "ses_root_01",
                "fork_from": {"session_id": "ses_root_01", "boundary_seq": 12},
                "agent_id": "worker_verifier",
                "subagent_mode": "fork",
                "memory_scope": "project",
                "model": {
                    "provider_id": "generic_provider",
                    "model_id": "reasoning-large-v1",
                    "variant": "high",
                },
                "status": "running",
                "active_claim": {
                    "owner_id": "worker-host-02",
                    "fencing_token": 7,
                    "claimed_at": 1735600000000,
                    "lease_expires_at": 1735600060000,
                    "run_id": "run_99",
                },
                "doorbell": True,
                "last_seq": 18,
                "last_event_seq": 42,
                "taint_flags": ["read_private", "saw_untrusted"],
                "usage_totals": usage_totals,
                "subagent_usage_totals": {
                    "input": 4000,
                    "output": 900,
                    "reasoning": 500,
                    "cache_read": 3200,
                    "cache_write": 800,
                    "cost_usd": 0.042,
                },
                "created_at": 1735600000000,
                "updated_at": 1735600015000,
            },
        ),
        (
            "smp_valid_compaction_message_with_source_verification",
            "session-message-part",
            True,
            {
                "id": "msg_cmp_01",
                "session_id": "ses_root_01",
                "scope": scope,
                "seq": 15,
                "parent_id": "msg_014",
                "role": "compaction",
                "parts": [
                    {
                        "type": "text",
                        "ordinal": 0,
                        "text": "Verified summary of turns 1-14.",
                        "provenance": {
                            "source": "compaction_summary",
                            "source_ref": "compaction:seq14",
                            "trust_level": "semi_trusted",
                            "observed_at": 1735600020000,
                            "origin_seq": 14,
                        },
                    },
                    {
                        "type": "artifact_ref",
                        "ordinal": 1,
                        "artifact_id": "art_001",
                        "uri": "file:///var/artifacts/art_001.txt",
                        "mime_type": "text/plain",
                        "byte_length": 64000,
                        "line_count": 1420,
                        "preview": "first 200 bytes...",
                        "provenance": provenance_untrusted,
                    },
                    {
                        "type": "system_reminder",
                        "ordinal": 2,
                        "source": "constraints_locked",
                        "text": "Keep read-only mode active.",
                        "metadata": {"locked": True},
                        "provenance": {
                            "source": "harness",
                            "trust_level": "trusted",
                        },
                    },
                ],
                "finish_reason": "stop",
                "usage": usage,
                "compaction_meta": {
                    "covered_through_seq": 14,
                    "strategy": "llm_summary",
                    "artifact_refs": ["art_001"],
                    "source_verification": {
                        "verifier_mode": "hybrid",
                        "verified_count": 9,
                        "dropped_unverified_count": 1,
                        "flagged_unverified_count": 0,
                    },
                },
                "provenance": {
                    "source": "compaction_summary",
                    "trust_level": "semi_trusted",
                },
                "display_only": False,
                "created_at": 1735600020000,
                "first_token_at": 1735600020300,
                "completed_at": 1735600022500,
            },
        ),
        (
            "smp_valid_tool_part_awaiting_approval_and_delta",
            "session-message-part",
            True,
            {
                "id": "msg_ast_02",
                "session_id": "ses_root_01",
                "scope": scope,
                "seq": 16,
                "role": "assistant",
                "parts": [
                    {
                        "type": "reasoning",
                        "ordinal": 0,
                        "text": "Need to run migration tool after approval.",
                        "signature": "sig_opaque_blob_v1",
                        "completed_at": 1735600030100,
                        "provenance": {
                            "source": "model_output",
                            "trust_level": "semi_trusted",
                        },
                    },
                    {
                        "type": "tool_delta",
                        "ordinal": 1,
                        "added": [
                            {
                                "name": "db_migrate",
                                "schema_hash": sha_a,
                                "definition_ref": "mcp://db/db_migrate",
                            }
                        ],
                        "removed": ["legacy_query"],
                    },
                    {
                        "type": "tool",
                        "ordinal": 2,
                        "call_id": "call_007",
                        "name": "db_migrate",
                        "idempotency_key": "idem_007",
                        "side_effect_level": "destructive",
                        "provider_executed": False,
                        "state": {
                            "status": "awaiting_approval",
                            "input": {"migration": "2026_12_init"},
                            "approval_id": "apr_007",
                            "reason": "Destructive database migration",
                            "policy_version": 3,
                            "payload_hash": sha_b,
                        },
                        "provenance": {
                            "source": "tool",
                            "trust_level": "semi_trusted",
                        },
                        "created_at": 1735600030200,
                    },
                ],
                "finish_reason": "tool_calls",
                "created_at": 1735600030000,
            },
        ),
        (
            "smp_valid_tool_part_unknown_outcome_standalone",
            "session-message-part",
            True,
            {
                "type": "tool",
                "ordinal": 0,
                "call_id": "call_008",
                "name": "charge_invoice",
                "idempotency_key": "idem_inv_008",
                "side_effect_level": "external",
                "state": {
                    "status": "unknown_outcome",
                    "input": {"invoice_id": "inv_42"},
                    "intent_event_seq": 31,
                    "reason": "process_crash",
                    "reconciliation_hint": "Query payment gateway by idempotency_key before retry.",
                },
                "created_at": 1735600040000,
                "ran_at": 1735600040500,
            },
        ),
        # --- session-message-part: INVALID cases ---
        (
            "smp_invalid_session_id_pattern",
            "session-message-part",
            False,
            {
                "id": "invalid_session_prefix",
                "scope": scope,
                "agent_id": "default",
                "model": {"provider_id": "p", "model_id": "m"},
                "status": "idle",
                "doorbell": False,
                "last_seq": 0,
                "last_event_seq": 0,
                "taint_flags": [],
                "usage_totals": usage_totals,
                "created_at": 1,
                "updated_at": 1,
            },
        ),
        (
            "smp_invalid_provenance_trust_level",
            "session-message-part",
            False,
            {
                "type": "text",
                "ordinal": 0,
                "text": "hello",
                "provenance": {
                    "source": "external_untrusted",
                    "trust_level": "totally_safe",
                },
            },
        ),
        (
            "smp_invalid_tool_part_extra_field",
            "session-message-part",
            False,
            {
                "type": "tool",
                "ordinal": 0,
                "call_id": "call_bad",
                "name": "read_file",
                "idempotency_key": "idem_bad",
                "side_effect_level": "read_only",
                "state": {"status": "streaming", "raw_input": "{"},
                "created_at": 100,
                "unexpected_key": True,
            },
        ),
        # --- event-log: VALID cases ---
        (
            "evt_valid_tool_intent_recorded",
            "event-log",
            True,
            {
                "event_id": "evt_001",
                "seq": 1,
                "session_id": "ses_root_01",
                "turn_id": "turn_01",
                "run_id": "run_01",
                "scope": scope,
                "timestamp": 1735600001000,
                "fencing_token": 1,
                "schema_version": 1,
                "causation_id": "evt_000",
                "type": "tool.intent_recorded",
                "payload": {
                    "call_id": "call_1",
                    "name": "write_file",
                    "idempotency_key": "idem_1",
                    "side_effect_level": "mutating",
                    "canonical_args_hash": sha_a,
                },
            },
        ),
        (
            "evt_valid_tool_approval_requested",
            "event-log",
            True,
            {
                "event_id": "evt_002",
                "seq": 2,
                "session_id": "ses_root_01",
                "turn_id": "turn_01",
                "timestamp": 1735600002000,
                "fencing_token": 1,
                "type": "tool.approval_requested",
                "payload": {
                    "approval_id": "apr_01",
                    "call_id": "call_1",
                    "tool_name": "write_file",
                    "payload_hash": sha_b,
                    "policy_version": 2,
                    "expires_at": 1735600300000,
                },
            },
        ),
        (
            "evt_valid_compaction_completed",
            "event-log",
            True,
            {
                "event_id": "evt_003",
                "seq": 3,
                "session_id": "ses_root_01",
                "turn_id": "turn_02",
                "timestamp": 1735600003000,
                "fencing_token": 2,
                "type": "compaction.completed",
                "payload": {
                    "strategy": "stage1_prune_only",
                    "covered_through_seq": 10,
                },
            },
        ),
        (
            "evt_valid_secret_provided_redacted",
            "event-log",
            True,
            {
                "event_id": "evt_004",
                "seq": 4,
                "session_id": "ses_root_01",
                "turn_id": "turn_02",
                "timestamp": 1735600004000,
                "fencing_token": 2,
                "type": "secret.provided",
                "payload": {
                    "secret_ref": "vault://prod/payments/api_key",
                    "name": "PAYMENTS_API_KEY",
                },
            },
        ),
        (
            "evt_valid_task_graph_job_and_hook",
            "event-log",
            True,
            {
                "event_id": "evt_005",
                "seq": 5,
                "session_id": "ses_root_01",
                "turn_id": "turn_03",
                "timestamp": 1735600005000,
                "fencing_token": 3,
                "type": "job.queued",
                "payload": {
                    "job_id": "job_graph_01",
                    "parent_job_id": "job_root",
                    "wait_policy": "all_settled",
                },
            },
        ),
        # --- event-log: INVALID cases ---
        (
            "evt_invalid_secret_leaks_plaintext",
            "event-log",
            False,
            {
                "event_id": "evt_bad_secret",
                "seq": 6,
                "session_id": "ses_root_01",
                "turn_id": "turn_03",
                "timestamp": 1735600006000,
                "fencing_token": 3,
                "type": "secret.provided",
                "payload": {
                    "secret_ref": "vault://prod/key",
                    "name": "API_KEY",
                    "plaintext": "sk-must-never-be-logged",
                },
            },
        ),
        (
            "evt_invalid_intent_missing_hash",
            "event-log",
            False,
            {
                "event_id": "evt_bad_intent",
                "seq": 7,
                "session_id": "ses_root_01",
                "turn_id": "turn_03",
                "timestamp": 1735600007000,
                "fencing_token": 3,
                "type": "tool.intent_recorded",
                "payload": {
                    "call_id": "call_2",
                    "name": "shell_exec",
                    "idempotency_key": "idem_2",
                    "side_effect_level": "destructive",
                },
            },
        ),
        (
            "evt_invalid_unknown_type",
            "event-log",
            False,
            {
                "event_id": "evt_bad_type",
                "seq": 8,
                "session_id": "ses_root_01",
                "turn_id": "turn_03",
                "timestamp": 1735600008000,
                "fencing_token": 3,
                "type": "unknown.custom_event",
                "payload": {},
            },
        ),
        # --- run-config: VALID cases ---
        (
            "rc_valid_minimal",
            "run-config",
            True,
            base_run_config,
        ),
        (
            "rc_valid_full_q4_2026_options",
            "run-config",
            True,
            {
                "mode": "plan_readonly",
                "unattended": True,
                "budgets": {
                    "max_turns": 40,
                    "max_total_tokens": 500000,
                    "max_cost_usd": 5.5,
                    "timeout_ms": 900000,
                    "max_verify_retries": 3,
                    "max_tokens_recovery_limit": 2,
                    "max_subagent_depth": 2,
                    "integration_reserve_ratio": 0.25,
                },
                "compaction": {
                    "context_window_tokens": 200000,
                    "trigger_ratio": 0.85,
                    "reserve_share": 0.15,
                    "reserve_min_tokens": 16000,
                    "keep_recent_tokens": 24000,
                    "summary_output_tokens": 8192,
                    "estimate_error_margin": 0.15,
                    "max_underestimate_factor": 4,
                    "max_media_recoveries": 4,
                    "background_precompute": True,
                    "reuse_prefix_for_summary": True,
                    "reversible_folding_enabled": True,
                },
                "loop_detection": {
                    "soft_threshold": 3,
                    "hard_threshold": 5,
                    "max_consecutive_tool_errors": 4,
                    "enable_last_step_wrapup": True,
                },
                "kv_cache": {
                    "freeze_prefix": True,
                    "canonical_tool_sorting": True,
                    "allow_dynamic_tool_delta": True,
                    "max_breakpoints": 4,
                    "cache_tail_enabled": True,
                    "alert_min_hit_rate": 0.6,
                    "idle_keepalive_enabled": True,
                    "idle_keepalive_max_minutes": 30,
                    "incremental_session_resume": True,
                    "preserve_cache_on_thinking_change": True,
                    "world_state_segmented": True,
                    "refresh_volatile_after_compaction": True,
                },
                "streaming": {
                    "delta_batch_ms": 80,
                    "cooperative_stop_ms": 5000,
                    "max_conn_buffer_bytes": 4194304,
                },
                "retry_policy": {
                    "max_retries": 3,
                    "base_delay_ms": 1000,
                    "max_delay_ms": 15000,
                    "retry_after_cap_ms": 60000,
                    "timeout_max_retries": 2,
                    "retry_tls_errors": False,
                },
                "weak_model_compat": {
                    "enabled": True,
                    "profile": "weak_model",
                    "xml_tool_envelope": True,
                    "repair_unambiguous_args": True,
                    "max_repair_depth": 6,
                    "force_serial_mutations": True,
                    "disable_strict_schema_on_reject": True,
                    "fuzzy_edit_normalization": True,
                },
                "sandbox": {
                    "backend": "container",
                    "workspace_root": "/workspace/project",
                    "network_policy": "allowlist",
                    "allowed_egress_domains": ["registry.example.org"],
                    "env_allowlist": ["PATH", "HOME", "LANG"],
                    "max_output_bytes": 51200,
                    "max_detached_log_bytes": 10485760,
                },
                "quiet_hours": {
                    "enabled": True,
                    "timezone": "Asia/Shanghai",
                    "start_local_time": "23:00",
                    "end_local_time": "07:00",
                    "behavior": "run_silently_digest",
                    "allow_urgent_severities": ["critical", "security_alert"],
                },
                "approval_reviewer": {
                    "enabled": True,
                    "mode": "shadow",
                    "deny_threshold": 0.55,
                    "max_reconsiderations": 1,
                    "allow_readonly_evidence": True,
                    "persist_shadow_reviews": True,
                },
            },
        ),
        # --- run-config: INVALID cases ---
        (
            "rc_invalid_retry_tls_true",
            "run-config",
            False,
            {
                **base_run_config,
                "retry_policy": {
                    **base_run_config["retry_policy"],
                    "retry_tls_errors": True,
                },
            },
        ),
        (
            "rc_invalid_reviewer_threshold_gt_1",
            "run-config",
            False,
            {
                **base_run_config,
                "approval_reviewer": {
                    "enabled": True,
                    "mode": "enforce",
                    "deny_threshold": 1.5,
                },
            },
        ),
        (
            "rc_invalid_quiet_hours_time_pattern",
            "run-config",
            False,
            {
                **base_run_config,
                "quiet_hours": {
                    "enabled": True,
                    "start_local_time": "25:99",
                },
            },
        ),
        # --- tool-def: VALID cases ---
        (
            "td_valid_full_lazy_and_concurrency",
            "tool-def",
            True,
            {
                "name": "edit_workspace_file",
                "aliases": ["patch_file", "update_file"],
                "description": "Apply a deterministic patch to a workspace file. Do NOT use on binary files.",
                "parameters_schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "patch": {"type": "string"},
                    },
                    "required": ["path", "patch"],
                    "additionalProperties": False,
                },
                "risk_level": "mutating",
                "explicit_only": False,
                "idempotent": False,
                "ends_turn": False,
                "source": "builtin",
                "schema_version": "1.2.0",
                "timeout_policy": {
                    "default_timeout_ms": 15000,
                    "max_timeout_ms": 60000,
                    "cooperative_stop_ms": 3000,
                    "io_drain_grace_ms": 1000,
                    "background_on_timeout": False,
                },
                "concurrency_policy": {
                    "mode": "per_resource_lock",
                    "per_call_check": True,
                    "lock_key_paths": ["$.path"],
                },
                "truncation_policy": {
                    "mode": "head_tail",
                    "max_lines": 500,
                    "max_bytes": 32768,
                    "max_line_chars": 1000,
                    "preview_bytes": 2048,
                },
                "lazy_loading": {
                    "deferred": True,
                    "search_keywords": ["edit", "patch", "write"],
                    "group": "filesystem",
                    "schema_hash": sha_a,
                },
                "examples": {
                    "should_use": ["Edit src/main.py to fix typo"],
                    "should_not_use": ["Modify .png binary image"],
                },
            },
        ),
        (
            "td_valid_explicit_only_destructive",
            "tool-def",
            True,
            {
                "name": "delete_production_table",
                "description": "Drop a database table. Requires explicit approval.",
                "parameters_schema": {
                    "type": "object",
                    "properties": {"table": {"type": "string"}},
                    "required": ["table"],
                },
                "risk_level": "destructive",
                "explicit_only": True,
                "idempotent": False,
                "source": "mcp",
            },
        ),
        # --- tool-def: INVALID cases ---
        (
            "td_invalid_camel_case_name",
            "tool-def",
            False,
            {
                "name": "EditWorkspaceFile",
                "description": "Bad name casing.",
                "parameters_schema": {"type": "object"},
                "risk_level": "read_only",
                "idempotent": True,
            },
        ),
        (
            "td_invalid_duplicate_aliases",
            "tool-def",
            False,
            {
                "name": "read_file",
                "aliases": ["cat_file", "cat_file"],
                "description": "Duplicate aliases must fail uniqueItems.",
                "parameters_schema": {"type": "object"},
                "risk_level": "read_only",
                "idempotent": True,
            },
        ),
        # --- permission-rule: VALID cases ---
        (
            "pr_valid_rule_with_constraints_and_binding",
            "permission-rule",
            True,
            {
                "id": "rule_deny_secrets",
                "scope": "policy",
                "source": "managed",
                "action": "deny",
                "tool_pattern": "read_*",
                "constraints": {
                    "resource_pattern": "prefix:/etc/secrets",
                    "case_insensitive": False,
                    "allowed_paths": ["/workspace/project"],
                    "denied_paths": ["/workspace/project/.env"],
                    "restrict_to_workspace": True,
                    "allowed_domains": ["api.internal.local"],
                    "arg_constraints": {
                        "amount": {"min_number": 0, "max_number": 1000},
                        "env": {"in": ["dev", "staging"], "not_in": ["prod"]},
                    },
                },
                "priority": 9000,
                "immutable": True,
                "explicit_only": False,
                "policy_version": 4,
                "reason": "Protect credentials from being read into model context",
                "expires_at": None,
                "created_at": 1735600000000,
            },
        ),
        (
            "pr_valid_approval_binding_with_reviewer_verdict",
            "permission-rule",
            True,
            {
                "approval_id": "apr_2026_001",
                "session_id": "ses_root_01",
                "tool_call_id": "call_099",
                "tool_name": "send_email",
                "resources": ["mailto:team@example.org"],
                "payload_hash": sha_b,
                "policy_version": 4,
                "requirement_version": 2,
                "actor_id": "u_alice",
                "scope": "once",
                "explicit_only": True,
                "expires_at": 1735600600000,
                "resolved_at": 1735600050000,
                "reviewer_verdict": {
                    "verdict": "escalate_human",
                    "mode": "enforce",
                    "reviewer_model_id": "safety-reviewer-v1",
                    "deny_score": 0.62,
                    "reconsideration_count": 1,
                    "payload_hash": sha_b,
                    "policy_version": 4,
                    "evidence_refs": ["msg:12", "art_001"],
                    "rationale": "External recipient differs from user intent scope.",
                },
            },
        ),
        # --- permission-rule: INVALID cases ---
        (
            "pr_invalid_payload_hash_short",
            "permission-rule",
            False,
            {
                "approval_id": "apr_bad_hash",
                "session_id": "ses_root_01",
                "tool_call_id": "call_100",
                "tool_name": "shell_exec",
                "payload_hash": "deadbeef",
                "policy_version": 1,
                "actor_id": "u_alice",
                "scope": "once",
                "expires_at": 1735600600000,
            },
        ),
        (
            "pr_invalid_priority_out_of_range",
            "permission-rule",
            False,
            {
                "id": "rule_bad_prio",
                "scope": "session",
                "action": "allow",
                "tool_pattern": "read_file",
                "priority": 99999,
                "policy_version": 1,
            },
        ),
        (
            "pr_invalid_reviewer_verdict_enum",
            "permission-rule",
            False,
            {
                "approval_id": "apr_bad_verdict",
                "session_id": "ses_root_01",
                "tool_call_id": "call_101",
                "tool_name": "send_email",
                "payload_hash": sha_a,
                "policy_version": 2,
                "actor_id": "u_alice",
                "scope": "once",
                "expires_at": 1735600600000,
                "reviewer_verdict": {
                    "verdict": "auto_bypass",
                    "mode": "enforce",
                    "payload_hash": sha_a,
                    "policy_version": 2,
                },
            },
        ),
    ]


def run_self_test(force_fallback: bool = False) -> int:
    schemas = load_all_schemas()
    engine = (
        "jsonschema (Draft202012Validator)"
        if (HAS_JSONSCHEMA and not force_fallback)
        else "stdlib Draft 2020-12 fallback"
    )
    print(f"Schema Validator Engine: {engine}")
    print(f"Loaded {len(schemas)} schemas from {ASSETS_DIR}")

    cases = build_self_test_cases()
    passed = 0
    failed = 0

    for case_id, schema_name, expect_valid, payload in cases:
        errors = validate_instance(
            schemas[schema_name], payload, force_fallback=force_fallback
        )
        is_valid = len(errors) == 0
        if is_valid == expect_valid:
            passed += 1
            tag = "VALID" if expect_valid else "REJECTED"
            print(f"  [PASS] {case_id} ({schema_name}, expected {tag})")
        else:
            failed += 1
            expected_str = "VALID" if expect_valid else "INVALID"
            actual_str = "VALID" if is_valid else f"INVALID ({errors[0]})"
            print(
                f"  [FAIL] {case_id} ({schema_name}): expected {expected_str}, got {actual_str}"
            )
            if expect_valid:
                for err in errors[:5]:
                    print(f"         - {err}")

    print(f"\nSelf-test summary: {passed}/{len(cases)} passed, {failed} failed.")
    return 0 if failed == 0 else 1


def run_cli_validation(
    schema_arg: str, file_arg: str, force_fallback: bool = False
) -> int:
    try:
        schema_path = resolve_schema_path(schema_arg)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    data_path = Path(file_arg)
    if not data_path.is_file():
        print(f"ERROR: JSON file not found: {data_path}", file=sys.stderr)
        return 1

    try:
        with schema_path.open("r", encoding="utf-8") as fh:
            schema = json.load(fh)
        with data_path.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: Failed to read/parse JSON: {exc}", file=sys.stderr)
        return 1

    errors = validate_instance(schema, payload, force_fallback=force_fallback)
    engine = (
        "jsonschema" if (HAS_JSONSCHEMA and not force_fallback) else "stdlib-fallback"
    )
    if not errors:
        print(f"PASS ({engine}): {data_path} conforms to {schema_path.name}")
        return 0

    print(f"FAIL ({engine}): {data_path} failed validation against {schema_path.name}:")
    for err in errors:
        print(f"  - {err}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate JSON payloads against assets/*.schema.json (Draft 2020-12)."
    )
    parser.add_argument(
        "--schema",
        help="Schema short name (e.g. run-config) or path to a .schema.json file.",
    )
    parser.add_argument(
        "--file",
        help="Path to the JSON file to validate (requires --schema).",
    )
    parser.add_argument(
        "--force-fallback",
        action="store_true",
        help="Force use of the built-in stdlib Draft 2020-12 validator.",
    )
    args = parser.parse_args(argv)

    if args.schema or args.file:
        if not (args.schema and args.file):
            parser.error("--schema and --file must be provided together.")
        return run_cli_validation(args.schema, args.file, args.force_fallback)

    return run_self_test(force_fallback=args.force_fallback)


if __name__ == "__main__":
    sys.exit(main())
