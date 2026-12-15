"""Handbook parser refusals, lookups and prompt edges. Pure in-memory data, no network."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from momentum.handbook import (EXPLORATION_KNOWLEDGE_VERSION, HANDBOOK_PATH, HandbookError,
                               exploration_handbook_context, handbook_prompt_summary,
                               load_handbook, parse_handbook)


def raw():
    return json.loads(HANDBOOK_PATH.read_text(encoding="utf-8"))


def first_rule(data):
    return data["rules"][0]


class HandbookParserRefusalTests(unittest.TestCase):
    def refuses(self, data, message):
        with self.assertRaisesRegex(HandbookError, message):
            parse_handbook(data)

    def test_top_level_text_fields_must_be_non_empty_strings(self):
        for field in ("handbook_version", "disclaimer"):
            for bad in (None, "", "   ", 3, ["x"]):
                with self.subTest(field=field, bad=bad):
                    data = raw()
                    data[field] = bad
                    self.refuses(data, f"{field} must be a non-empty string")

    def test_text_fields_are_stripped(self):
        data = raw()
        data["handbook_version"] = "  9.9  "
        self.assertEqual(parse_handbook(data).version, "9.9")

    def test_sources_must_be_a_non_empty_object_of_objects(self):
        for bad in (None, {}, [], "D01"):
            with self.subTest(bad=bad):
                data = raw()
                data["sources"] = bad
                self.refuses(data, "sources must be a non-empty object")
        data = raw()
        data["sources"]["D01"] = "a string"
        self.refuses(data, "source D01 must be an object")
        data = raw()
        data["sources"]["D01"]["url"] = "http://example.com"
        self.refuses(data, "source D01 url must be https")
        data = raw()
        del data["sources"]["D01"]["title"]
        self.refuses(data, "source D01 title must be a non-empty string")
        data = raw()
        data["sources"]["D01"]["kind"] = ""
        self.refuses(data, "source D01 kind must be a non-empty string")

    def test_source_without_url_is_allowed(self):
        data = raw()
        data["sources"]["D01"].pop("url", None)
        self.assertEqual(parse_handbook(data).sources["D01"]["url"], "")

    def test_rules_must_be_a_non_empty_list_of_objects(self):
        for bad in (None, [], {}, "DR-01"):
            with self.subTest(bad=bad):
                data = raw()
                data["rules"] = bad
                self.refuses(data, "rules must be a non-empty list")
        for bad in ("DR-01", None, ["DR-01"], 1):
            with self.subTest(rule=bad):
                data = raw()
                data["rules"].insert(1, bad)
                self.refuses(data, "each rule must be an object")

    def test_rule_must_cite_known_sources(self):
        for bad in (None, [], "D01"):
            with self.subTest(bad=bad):
                data = raw()
                first_rule(data)["sources"] = bad
                self.refuses(data, "rule DR-01 must cite at least one source")
        data = raw()
        first_rule(data)["sources"] = ["D02", "NOPE"]
        self.refuses(data, "rule DR-01 cites unknown source NOPE")

    def test_enforced_in_must_be_file_symbol_strings(self):
        for bad in (None, "worker/momentum/config.py:Config", ["no-colon"], [1], ["a:b", None]):
            with self.subTest(bad=bad):
                data = raw()
                first_rule(data)["enforced_in"] = bad
                self.refuses(data, "rule DR-01 enforced_in must be a list of file:symbol strings")

    def test_prompt_flag_must_be_a_real_boolean(self):
        for bad in (None, 1, 0, "true"):
            with self.subTest(bad=bad):
                data = raw()
                first_rule(data)["prompt"] = bad
                self.refuses(data, "rule DR-01 prompt must be a boolean")
        data = raw()
        del first_rule(data)["prompt"]
        self.refuses(data, "rule DR-01 prompt must be a boolean")

    def test_rule_text_fields_are_required_and_note_is_optional(self):
        for field in ("category", "title", "rule"):
            with self.subTest(field=field):
                data = raw()
                first_rule(data)[field] = " "
                self.refuses(data, f"rule DR-01 {field} must be a non-empty string")
        data = raw()
        first_rule(data)["note"] = 5
        self.refuses(data, "rule DR-01 note must be a non-empty string")
        data = raw()
        first_rule(data)["note"] = "  spaced  "
        self.assertEqual(parse_handbook(data).rule("DR-01").note, "spaced")

    def test_rule_id_must_be_text(self):
        data = raw()
        first_rule(data)["id"] = 1
        self.refuses(data, "rule id must be a non-empty string")


class HandbookLookupTests(unittest.TestCase):
    def test_rule_lookup_raises_key_error_for_unknown_id(self):
        book = load_handbook()
        self.assertEqual(book.rule("DR-01").id, "DR-01")
        with self.assertRaises(KeyError):
            book.rule("DR-9999")
        with self.assertRaises(KeyError):
            book.rule("dr-01")

    def test_in_code_follows_status(self):
        book = load_handbook()
        for rule in book.rules:
            self.assertEqual(rule.in_code, rule.status in {"enforced", "enforced_stricter", "partial"}, rule.id)

    def test_load_handbook_reports_unreadable_or_invalid_files_by_type_only(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            with self.assertRaisesRegex(HandbookError, r"cannot read handbook: FileNotFoundError$"):
                load_handbook(missing)
            broken = Path(directory) / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            with self.assertRaisesRegex(HandbookError, r"cannot read handbook: JSONDecodeError$"):
                load_handbook(broken)
            copy_path = Path(directory) / "copy.json"
            copy_path.write_text(HANDBOOK_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(load_handbook(copy_path).digest, load_handbook().digest)


class ExplorationContextTests(unittest.TestCase):
    def test_unknown_exploration_market_is_refused(self):
        for market in ("forex", "all", "", None, "STOCKS"):
            with self.subTest(market=market):
                with self.assertRaisesRegex(HandbookError, "unknown exploration market"):
                    exploration_handbook_context(market)

    def test_context_filters_concepts_by_market_and_links_sources(self):
        book = load_handbook()
        stocks = exploration_handbook_context("stocks")
        crypto = exploration_handbook_context("crypto")
        self.assertEqual(stocks["version"], EXPLORATION_KNOWLEDGE_VERSION)
        self.assertEqual(stocks["handbook_digest"], book.digest)
        stock_refs = [c["handbook_rule"] for c in stocks["concepts"]]
        crypto_refs = [c["handbook_rule"] for c in crypto["concepts"]]
        self.assertIn("DR-19", stock_refs)
        self.assertNotIn("RG-14", stock_refs)
        self.assertIn("RG-14", crypto_refs)
        self.assertNotIn("DR-19", crypto_refs)
        for concept in stocks["concepts"] + crypto["concepts"]:
            rule = book.rule(concept["handbook_rule"])
            self.assertEqual(concept["sources"], [dict(book.sources[s]) for s in rule.sources])


class PromptSummaryEdgeTests(unittest.TestCase):
    def test_section_without_prompt_rules_is_left_out(self):
        data = raw()
        data["rules"] = [r for r in data["rules"] if r["origin"] == "derek"]
        book = parse_handbook(data)
        text = handbook_prompt_summary(handbook=book, max_chars=50_000)
        self.assertIn("Derek's rules (owner, highest priority):", text)
        self.assertNotIn("Research guardrails:", text)

    def test_no_prompt_rules_gives_header_only(self):
        data = copy.deepcopy(raw())
        for rule in data["rules"]:
            rule["prompt"] = False
        text = handbook_prompt_summary(handbook=parse_handbook(data), max_chars=50_000)
        self.assertNotIn("Derek's rules", text)
        self.assertNotIn("Research guardrails", text)
        self.assertNotIn("omitted", text)
        self.assertTrue(text.startswith("TactiRise handbook v"))

    def test_bad_max_chars_and_unknown_market_are_refused(self):
        for bad in (799, 800.0, "7000", True, None):
            with self.subTest(max_chars=bad):
                with self.assertRaisesRegex(HandbookError, "max_chars"):
                    handbook_prompt_summary(max_chars=bad)
        with self.assertRaisesRegex(HandbookError, "unknown market"):
            handbook_prompt_summary(markets=("stocks", "options"))
        self.assertTrue(handbook_prompt_summary(max_chars=800))
        self.assertLessEqual(len(handbook_prompt_summary(max_chars=800)), 800)

    def test_markets_generator_is_consumed_once(self):
        text = handbook_prompt_summary(markets=(m for m in ("forex",)), max_chars=50_000)
        self.assertEqual(text, handbook_prompt_summary(markets=("forex",), max_chars=50_000))
        self.assertIn("Derek's rules", text)


if __name__ == "__main__":
    unittest.main()
