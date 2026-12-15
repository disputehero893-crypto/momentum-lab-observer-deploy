"""Offline coverage for momentum/ai_eval.py (watch-only AI advisor replay).

Tests only. Every document is built in memory; the advisor runs against the
module's own StubModel, so there is no model key, no socket and no broker. The
Gemini client is patched to fail loudly if anything tries to construct it.
Output files go to temporary directories. No orders exist in this module.
"""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from momentum import ai_eval
from momentum.ai_eval import (
    ERROR_CODES, MAX_BARS, MAX_FRAMES, MAX_INPUT_BYTES, EvalError, StubModel,
    _ImmediateExecutor, main, replay, replay_bytes, replay_file,
)
from momentum.ai_advisor import AIAdvisor, GeminiError


def _bars(day="2026-10-16", minute=0, count=2):
    rows = []
    for i in range(count):
        m = minute + i
        rows.append({"start": f"{day}T14:{m:02d}:00Z", "open": "100", "high": "101",
                     "low": "99", "close": "100.5", "volume": "1000"})
    return rows


def _frame(frame_id="f1", symbol="SYN", *, minute=0, rules=True, call="buy",
           pattern="breakout", confidence=0.8, outcome=None):
    frame = {"id": frame_id, "symbol": symbol, "rules_accepted": rules,
             "bars": _bars(minute=minute),
             "stub": {"call": call, "pattern": pattern, "confidence": confidence,
                      "reason": "Stub read."}}
    if outcome is not None:
        frame["outcome"] = outcome
    return frame


def _doc(*frames, provenance="synthetic"):
    return {"schema_version": "1.0", "kind": "ai_advisor_watch_replay",
            "provenance": provenance, "frames": list(frames) or [_frame()]}


class _NoGemini(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("momentum.ai_advisor.GeminiClient",
                             side_effect=AssertionError("no model client offline"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def code(self, document):
        with self.assertRaises(EvalError) as ctx:
            replay(document, log_dir=self.dir)
        return ctx.exception.code


class EvalErrorAndHelpersTests(unittest.TestCase):
    def test_unknown_code_collapses_to_replay_failed(self):
        self.assertEqual(EvalError("secret /path/value").code, "replay_failed")
        self.assertEqual(str(EvalError("secret /path/value")), "replay_failed")
        for code in ERROR_CODES:
            self.assertEqual(EvalError(code).code, code)

    def test_stub_model_scripted_then_exhausted(self):
        stub = StubModel()
        stub.push("one")
        self.assertEqual(stub.generate([], system="s"), "one")
        with self.assertRaises(GeminiError):
            stub.generate([])
        self.assertEqual(stub.calls, 2)

    def test_immediate_executor_runs_inline_and_shutdown_is_noop(self):
        executor = _ImmediateExecutor()
        future = executor.submit(lambda a, b: a + b, 2, 3)
        self.assertTrue(future.done())
        self.assertEqual(future.result(), 5)
        self.assertIsNone(executor.shutdown(wait=False, cancel_futures=True))

    def test_real_number(self):
        self.assertTrue(ai_eval._real_number(1))
        self.assertTrue(ai_eval._real_number(-0.5))
        for value in (True, False, float("nan"), float("inf"), float("-inf"), "1", None):
            self.assertFalse(ai_eval._real_number(value), value)


class LoadTests(unittest.TestCase):
    def code(self, raw):
        with self.assertRaises(EvalError) as ctx:
            ai_eval._load(raw)
        return ctx.exception.code

    def test_size_limit_checked_before_parse(self):
        self.assertEqual(self.code(b" " * (MAX_INPUT_BYTES + 1)), "input_too_large")

    def test_invalid_json_variants(self):
        for raw in (b"{", b"\xff\xfe", b"[" * 100000, b""):
            self.assertEqual(self.code(raw), "invalid_json", raw[:5])

    def test_nonfinite_and_duplicate_keys(self):
        for raw in (b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}'):
            self.assertEqual(self.code(raw), "nonfinite_json_number")
        self.assertEqual(self.code(b'{"a": 1, "a": 2}'), "duplicate_json_key")

    def test_replay_bytes_requires_object(self):
        with tempfile.TemporaryDirectory() as directory:
            for raw in (b"[]", b"1", b'"x"', b"null"):
                with self.assertRaises(EvalError) as ctx:
                    replay_bytes(raw, log_dir=directory)
                self.assertEqual(ctx.exception.code, "input_schema_invalid")


class DocumentSchemaTests(_NoGemini):
    def test_top_level_schema(self):
        good = _doc()
        for mutate in (lambda d: d.pop("frames"), lambda d: d.update(extra=1),
                       lambda d: d.update(schema_version="2.0"), lambda d: d.update(kind="other")):
            document = copy.deepcopy(good)
            mutate(document)
            self.assertEqual(self.code(document), "input_schema_invalid")
        self.assertEqual(self.code([]), "input_schema_invalid")

    def test_provenance_and_frame_count(self):
        self.assertEqual(self.code(_doc(provenance="verified")), "provenance_invalid")
        document = _doc()
        for frames in ([], "x", [_frame()] * (MAX_FRAMES + 1)):
            document["frames"] = frames
            self.assertEqual(self.code(document), "frame_count_invalid")


class FrameValidationTests(_NoGemini):
    def frame_code(self, frame, *extra):
        return self.code(_doc(frame, *extra))

    def test_frame_keys(self):
        self.assertEqual(self.frame_code("not a frame"), "frame_schema_invalid")
        frame = _frame()
        del frame["stub"]
        self.assertEqual(self.frame_code(frame), "frame_schema_invalid")
        frame = _frame()
        frame["extra"] = 1
        self.assertEqual(self.frame_code(frame), "frame_schema_invalid")

    def test_frame_id(self):
        for frame_id in ("", None, 7, "x" * 65, "-lead", "has space", "a/b"):
            self.assertEqual(self.frame_code(_frame(frame_id)), "frame_id_invalid", frame_id)
        self.assertEqual(self.frame_code(_frame("a"), _frame("a", minute=5)), "duplicate_frame_id")

    def test_symbol(self):
        for symbol in ("", None, "1AB", "TOOLONGSYMB", "SY N", "syn", "Syn", "SY/N"):
            self.assertEqual(self.frame_code(_frame(symbol=symbol)), "symbol_invalid", symbol)

    def test_rules_decision_must_be_bool(self):
        for value in (1, 0, "true", None):
            self.assertEqual(self.frame_code(_frame(rules=value)), "rules_decision_invalid")

    def test_bars_count_and_ohlc(self):
        for bars in ("x", _bars(count=1), _bars(count=MAX_BARS + 1)):
            frame = _frame()
            frame["bars"] = bars
            self.assertEqual(self.frame_code(frame), "bars_invalid")
        frame = _frame()
        frame["bars"][0]["high"] = "98"  # high below open/close
        self.assertEqual(self.frame_code(frame), "bars_invalid")
        frame = _frame()
        frame["bars"][1] = "not a bar"
        self.assertEqual(self.frame_code(frame), "bars_invalid")

    def test_duplicate_or_missing_bar_start(self):
        frame = _frame()
        frame["bars"][1]["start"] = frame["bars"][0]["start"]
        self.assertEqual(self.frame_code(frame), "duplicate_bar")
        frame = _frame()
        del frame["bars"][0]["start"]
        self.assertEqual(self.frame_code(frame), "duplicate_bar")

    def test_alpaca_short_key_bars_are_rejected_as_duplicate_bar(self):
        # Pinned, not fixed: normalize_bars accepts raw Alpaca keys (t/o/h/l/c/v),
        # but ai_eval orders by row["start"] only, so "t"-keyed bars have no start
        # and are refused with the misleading code duplicate_bar.
        frame = _frame()
        frame["bars"] = [{"t": f"2026-10-16T14:0{i}:00Z", "o": 100, "h": 101, "l": 99, "c": 100.5, "v": 10}
                         for i in range(2)]
        self.assertEqual(self.frame_code(frame), "duplicate_bar")

    def test_same_symbol_and_last_bar_across_frames(self):
        self.assertEqual(self.frame_code(_frame("a"), _frame("b")), "duplicate_bar")
        # Different symbol with the same bars is fine.
        result = replay(_doc(_frame("a"), _frame("b", symbol="SYM")), log_dir=self.dir)
        self.assertEqual([d["id"] for d in result["decisions"]], ["a", "b"])

    def test_bars_are_reordered_by_start_string(self):
        frame = _frame()
        frame["bars"].reverse()
        result = replay(_doc(frame), log_dir=self.dir)
        self.assertEqual(result["decisions"][0]["id"], "f1")

    def test_stub_shape_and_signal_rules(self):
        frame = _frame()
        frame["stub"] = "buy"
        self.assertEqual(self.frame_code(frame), "stub_invalid")
        frame = _frame()
        del frame["stub"]["reason"]
        self.assertEqual(self.frame_code(frame), "stub_invalid")
        frame = _frame()
        frame["stub"]["symbol"] = "SYN"
        self.assertEqual(self.frame_code(frame), "stub_invalid")
        for kwargs in ({"call": "short"}, {"pattern": "moon"}, {"confidence": 1.5},
                       {"confidence": -0.1}, {"confidence": True}, {"confidence": "0.8"}):
            self.assertEqual(self.frame_code(_frame(**kwargs)), "stub_invalid", kwargs)

    def test_nan_confidence_via_python_api_escapes_as_raw_value_error(self):
        # Pinned, not fixed: json.dumps(..., allow_nan=False) runs before the
        # try block, so a NaN stub confidence handed straight to replay() raises
        # a bare ValueError instead of EvalError("stub_invalid"). The file/bytes
        # path cannot reach this because _load refuses NaN first.
        frame = _frame()
        frame["stub"]["confidence"] = float("nan")
        with self.assertRaises(ValueError) as ctx:
            replay(_doc(frame), log_dir=self.dir)
        self.assertNotIsInstance(ctx.exception, EvalError)
        raw = json.dumps(_doc(_frame())).replace('"confidence": 0.8', '"confidence": NaN').encode()
        with self.assertRaises(EvalError) as ctx:
            replay_bytes(raw, log_dir=self.dir)
        self.assertEqual(ctx.exception.code, "nonfinite_json_number")

    def test_outcome_shape(self):
        for outcome in ("win", {"win": True}, {"win": True, "r_multiple": 1, "x": 0},
                        {"win": 1, "r_multiple": 1}, {"win": "true", "r_multiple": 1},
                        {"win": True, "r_multiple": "2"}, {"win": True, "r_multiple": True},
                        {"win": True, "r_multiple": float("inf")}):
            self.assertEqual(self.frame_code(_frame(outcome=outcome)), "outcome_invalid", outcome)

    def test_fully_unknown_outcome_is_logged_not_coerced(self):
        result = replay(_doc(_frame(outcome={"win": None, "r_multiple": None})), log_dir=self.dir)
        self.assertTrue(result["decisions"][0]["outcome_logged"])
        records = [json.loads(line) for line in Path(result["log_path"]).read_text().splitlines()]
        outcomes = [r for r in records if r.get("type") == "outcome"]
        self.assertEqual(len(outcomes), 1)
        self.assertIsNone(outcomes[0]["win"])
        self.assertIsNone(outcomes[0]["r_multiple"])
        self.assertEqual(outcomes[0]["basis"], "supplied_label_not_a_fill")

    def test_outcome_without_decision(self):
        frame = _frame(rules=False, call="wait", outcome={"win": True, "r_multiple": 1.0})
        self.assertEqual(self.frame_code(frame), "outcome_without_decision")


class ReplayGuardTests(_NoGemini):
    def test_happy_path_is_watch_only(self):
        result = replay(_doc(_frame(outcome={"win": False, "r_multiple": -1})), log_dir=self.dir)
        evaluation = result["evaluation"]
        self.assertEqual(evaluation["orders_submitted"], 0)
        self.assertFalse(evaluation["execution_enabled"])
        self.assertFalse(evaluation["paper_trading_enabled"])
        self.assertFalse(evaluation["profitability_claimed"])
        self.assertEqual(evaluation["stub_calls"], 1)
        self.assertEqual(result["decisions"][0]["source"], "confluence")
        self.assertIs(result["decisions"][0]["submitted"], False)
        self.assertTrue(Path(result["log_path"]).is_file())

    def test_stub_not_called(self):
        with mock.patch.object(AIAdvisor, "start_reads", return_value=[]):
            self.assertEqual(self.code(_doc()), "stub_not_called")

    def test_stub_read_rejected(self):
        with mock.patch.object(AIAdvisor, "signal", return_value=None):
            self.assertEqual(self.code(_doc()), "stub_read_rejected")

    def test_submitted_candidate_in_log_fails_closed(self):
        records = [{"type": "candidate", "submitted": True}]
        with mock.patch.object(ai_eval, "load_records", return_value=records):
            self.assertEqual(self.code(_doc()), "replay_failed")
        records = [{"type": "candidate"}]  # missing submitted is not False either
        with mock.patch.object(ai_eval, "load_records", return_value=records):
            self.assertEqual(self.code(_doc()), "replay_failed")

    def test_advisor_closed_even_when_replay_raises(self):
        with mock.patch.object(AIAdvisor, "signal", return_value=None), \
                mock.patch.object(AIAdvisor, "close", autospec=True) as close:
            self.assertEqual(self.code(_doc()), "stub_read_rejected")
        close.assert_called_once()


class FileAndCliTests(_NoGemini):
    def write_input(self, payload):
        path = Path(self.dir) / "in.json"
        path.write_bytes(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        return str(path)

    def test_replay_file_writes_public_report_without_log_path(self):
        src = self.write_input(_doc())
        out = Path(self.dir) / "out.json"
        public = replay_file(src, str(out))
        self.assertNotIn("log_path", public)
        written = json.loads(out.read_text())
        self.assertEqual(written, public)
        self.assertTrue(out.read_bytes().endswith(b"\n"))

    def test_input_read_failed(self):
        with self.assertRaises(EvalError) as ctx:
            replay_file(str(Path(self.dir) / "missing.json"), str(Path(self.dir) / "o.json"))
        self.assertEqual(ctx.exception.code, "input_read_failed")

    def test_output_exists_and_unwritable(self):
        src = self.write_input(_doc())
        out = Path(self.dir) / "out.json"
        out.write_text("keep")
        with self.assertRaises(EvalError) as ctx:
            replay_file(src, str(out))
        self.assertEqual(ctx.exception.code, "output_exists")
        self.assertEqual(out.read_text(), "keep")
        with self.assertRaises(EvalError) as ctx:
            replay_file(src, str(Path(self.dir) / "no-such-dir" / "o.json"))
        self.assertEqual(ctx.exception.code, "output_write_failed")

    def test_write_failure_after_open(self):
        out = Path(self.dir) / "o.json"
        with mock.patch.object(ai_eval.os, "fdopen", side_effect=OSError("disk full")):
            with self.assertRaises(EvalError) as ctx:
                ai_eval._write_output(str(out), {"a": 1})
        self.assertEqual(ctx.exception.code, "output_write_failed")

    def test_main_success_error_and_arguments(self):
        src = self.write_input(_doc())
        out = str(Path(self.dir) / "o.json")
        with mock.patch("sys.stdout") as stdout:
            self.assertEqual(main([src, "--output", out]), 0)
        self.assertIn("ai_eval_complete", "".join(c.args[0] for c in stdout.write.call_args_list))
        with mock.patch("sys.stderr") as stderr:
            self.assertEqual(main([src, "--output", out]), 2)  # output exists
        self.assertIn("output_exists", "".join(c.args[0] for c in stderr.write.call_args_list))
        with mock.patch("sys.stderr") as stderr:
            self.assertEqual(main([src]), 2)  # --output required
        self.assertIn("ai_eval_error: invalid_arguments",
                      "".join(c.args[0] for c in stderr.write.call_args_list))
        with mock.patch("sys.stdout"):
            self.assertEqual(main(["--help"]), 0)


if __name__ == "__main__":
    unittest.main()
