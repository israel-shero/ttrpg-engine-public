import json
import unittest
from dataclasses import asdict

from ttrpg_engine.contracts import (
    MAX_INTEGER,
    Command,
    CommandResult,
    CommandStatus,
    ContractError,
    ErrorCode,
    Visibility,
)


def command(**changes):
    fields = {
        "schema_version": 1,
        "campaign_id": "synthetic",
        "request_id": "request-1",
        "intent_id": "intent-1",
        "action_id": "slot-1",
        "expected_revision": 0,
        "action": "pf2e.track",
        "actor_id": "scout-1",
        "target_id": "trail-A",
        "rules_version": "pf2e-remaster-test",
        "visibility": "secret",
        "parameters": {"dc": 17, "detail": {"notes": ["é", None, True]}},
    }
    return fields | changes


class ContractTests(unittest.TestCase):
    def test_json_round_trip_and_immutable_parameters(self):
        original = command()
        parsed = Command.from_json(json.dumps(original))
        self.assertEqual(parsed.to_mapping(), original)
        self.assertEqual(Command.from_json(parsed.to_json()), parsed)
        original["parameters"]["detail"]["notes"].append("changed")
        parsed.parameters["dc"] = 99
        self.assertEqual(parsed.parameters, command()["parameters"])
        self.assertIsNone(Command.from_mapping(command(target_id=None)).target_id)

    def test_payload_hash_depends_on_command_content_and_not_key_order(self):
        original = Command.from_mapping(command())
        self.assertEqual(
            original.payload_hash(),
            "5257ebfbd214b19edf8a2dfef78ced1047e6eaed7b374c12f6dca334fae206df",
        )
        retry = Command.from_mapping(command(
            request_id="request-2", parameters={"detail": {"notes": ["é", None, True]}, "dc": 17}
        ))
        self.assertEqual(original.payload_hash(), retry.payload_hash())
        for changes in (
            {"rules_version": "v2"}, {"visibility": "public"}, {"expected_revision": 1},
            {"action_id": "slot-2"}, {"intent_id": "intent-2"}, {"parameters": {"dc": 18}},
        ):
            with self.subTest(changes=changes):
                self.assertNotEqual(original.payload_hash(),
                                    Command.from_mapping(command(**changes)).payload_hash())

    def test_reject_invalid_command_and_parameters(self):
        missing = command()
        del missing["action_id"]
        invalid = (
            [], missing, command(die=20), command(schema_version=True),
            command(expected_revision=True), command(expected_revision=-1),
            command(expected_revision=MAX_INTEGER + 1), command(actor_id=""),
            command(target_id=[]), command(visibility="gm"), command(parameters=[]),
            command(parameters={1: "value"}), command(parameters={"dc": 1.5}),
            command(parameters={"dc": float("nan")}), command(parameters={"n": MAX_INTEGER + 1}),
            command(parameters={"notes": "\ud800"}),
            command(parameters={"root": json.loads("[" * 34 + "0" + "]" * 34)}),
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ContractError) as error:
                Command.from_mapping(value)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_COMMAND)

    def test_reject_duplicate_keys_invalid_json_and_unsupported_version(self):
        raw = json.dumps(command(parameters={"dc": 17}))
        for bad in (raw[:-1], raw.replace('"dc": 17', '"dc": 17, "dc": 18')):
            with self.subTest(bad=bad), self.assertRaises(ContractError) as error:
                Command.from_json(bad)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_COMMAND)
        with self.assertRaises(ContractError) as error:
            Command.from_mapping(command(schema_version=2))
        self.assertEqual(error.exception.code, ErrorCode.UNSUPPORTED_VERSION)

    def test_public_view_drops_secret_results_and_internal_metadata(self):
        for status in CommandStatus:
            with self.subTest(status=status):
                hidden = CommandResult(status, Visibility.SECRET, 9, ("private-id",))
                shown = CommandResult(status, Visibility.PUBLIC, 10, ("public-id",))
                self.assertIsNone(hidden.public_view())
                self.assertEqual(asdict(shown.public_view()), {"status": status})
