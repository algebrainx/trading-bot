import json
import os
import tempfile
import unittest

from tradingbot import config
from tradingbot.config import ConfigError, load_config, parse_toml_minimal, validate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(ROOT, "config.example.toml")


def problems(raw):
    with unittest_raises(ConfigError) as cm:
        validate(raw)
    return cm.exception.problems


class unittest_raises:
    def __init__(self, exc):
        self.exc = exc

    def __enter__(self):
        return self

    def __exit__(self, t, v, tb):
        self.exception = v
        if t is None:
            raise AssertionError("expected %s" % self.exc.__name__)
        return issubclass(t, self.exc)


class ConfigTests(unittest.TestCase):
    def test_defaults_are_valid_and_safe(self):
        c = validate({})
        self.assertFalse(c.live.enabled)
        self.assertFalse(c.risk.allow_short)
        self.assertEqual(c.risk.allowed_symbols, [c.general.symbol])
        self.assertEqual(c.data.source, "synthetic")
        self.assertFalse(c.notify.enabled)
        self.assertEqual(c.live.confirm_phrase, "")

    def test_example_file_loads_and_matches_defaults(self):
        c = load_config(EXAMPLE)
        d = validate({})
        self.assertEqual(c.risk_limits(), d.risk_limits())
        self.assertEqual(c.as_dict()["paper"], d.as_dict()["paper"])
        self.assertEqual(c.strategy.params, {"fast": 10, "slow": 30})

    def test_fallback_parser_agrees_with_tomllib_on_example(self):
        with open(EXAMPLE, encoding="utf-8") as fh:
            text = fh.read()
        mine = parse_toml_minimal(text)
        if config._tomllib is not None:
            self.assertEqual(mine, config._tomllib.loads(text))
        self.assertEqual(mine["risk"]["allowed_symbols"], ["SYNTH/USD"])
        self.assertIs(mine["risk"]["allow_short"], False)

    def test_fallback_parser_rejects_what_it_does_not_support(self):
        for bad, needle in [("a = [1,\n2]\n", "line 1"), ("[[x]]\n", "arrays of tables"),
                            ("a.b = 1\n", "dotted"), ("a = {x=1}\n", "inline"),
                            ("[t]\n[t]\n", "twice"), ("a = 1\na = 2\n", "duplicate"),
                            ('a = "unterminated\n', "unterminated"), ("a = nope\n", "cannot parse"),
                            ('a = "x" junk\n', "after string")]:
            with self.subTest(bad):
                with self.assertRaises(ConfigError) as cm:
                    parse_toml_minimal(bad)
                self.assertIn(needle, str(cm.exception))

    def test_fallback_parser_values(self):
        t = parse_toml_minimal('# c\n[a.b]\nx = 1_000 # trailing\ny = -2.5e1\ns = "h#i\\n"\nl = \'lit\'\narr = ["a", "b,c", 3]\nok = true\n')
        self.assertEqual(t, {"a": {"b": {"x": 1000, "y": -25.0, "s": "h#i\n", "l": "lit",
                                         "arr": ["a", "b,c", 3], "ok": True}}})

    def test_unknown_key_with_hint(self):
        p = problems({"risk": {"max_postion_fraction": 0.2}})
        self.assertIn("unknown key risk.max_postion_fraction (did you mean 'max_position_fraction'?)", p)

    def test_unknown_section(self):
        self.assertTrue(any("unknown section [rsik]" in x for x in problems({"rsik": {}})))

    def test_type_and_range_errors_collected_together(self):
        p = problems({"risk": {"max_position_fraction": 1.5, "stop_loss": "5%", "allow_short": "yes",
                               "max_orders_per_day": 0},
                      "paper": {"fee_bps": -1}, "general": {"timeframe": "7m"}})
        text = "\n".join(p)
        for needle in ("risk.max_position_fraction must be in (0, 1]", "risk.stop_loss must be a finite number",
                       "risk.allow_short must be true or false", "risk.max_orders_per_day must be >= 1",
                       "paper.fee_bps must be >= 0", "general.timeframe must be one of"):
            self.assertIn(needle, text)

    def test_bool_is_not_a_number(self):
        self.assertTrue(problems({"paper": {"initial_cash": True}}))

    def test_cross_field_checks(self):
        self.assertTrue(any("csv_path" in x for x in problems({"data": {"source": "csv"}})))
        self.assertTrue(any("unknown" in x for x in problems({"strategy": {"name": "nope"}})))
        self.assertTrue(any("daily_loss_limit" in x for x in problems({"risk": {"daily_loss_limit": 0.5, "max_drawdown": 0.1}})))
        self.assertTrue(any("confirm_phrase" in x for x in problems({"live": {"confirm_phrase": "short"}})))
        self.assertTrue(any("allowed_symbols" in x for x in problems({"general": {"symbol": "A/B"}, "risk": {"allowed_symbols": ["C/D"]}})))

    def test_json_config_and_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            with open(p, "w") as fh:
                json.dump({"risk": {"max_drawdown": 0.2}}, fh)
            c = load_config(p, {"risk.stop_loss": 0.02})
            self.assertEqual((c.risk.max_drawdown, c.risk.stop_loss), (0.2, 0.02))

    def test_missing_and_broken_files(self):
        with self.assertRaises(ConfigError):
            load_config("/definitely/not/here.toml")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bad.toml")
            with open(p, "w") as fh:
                fh.write("[risk\n")
            with self.assertRaises(ConfigError) as cm:
                load_config(p)
            self.assertIn("bad.toml", str(cm.exception))

    def test_no_api_key_settings_exist(self):
        flat = json.dumps(validate({}).as_dict()).lower()
        for word in ("api_key", "apikey", "secret", "password"):
            self.assertNotIn('"%s"' % word, flat)
        with self.assertRaises(ConfigError):
            validate({"live": {"api_key": "x"}})


if __name__ == "__main__":
    unittest.main()
