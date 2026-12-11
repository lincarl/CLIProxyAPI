import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone

from check import CheckError, check_once, management_origin


NOW = datetime(2026, 3, 26, 12, tzinfo=timezone.utc)
BOUNDARY = "2026-03-29T12:00:00Z"
INDEX = "0123456789abcdef"
ORIGIN = "https://proxy.invalid:8443"


def entry(**changes):
    return {
        "id": "/synthetic/private/account.json",
        "name": "synthetic-account.json",
        "label": "untrusted\nlabel",
        "auth_index": INDEX,
        "provider": "claude",
        "runtime_only": False,
        "disabled": False,
        **changes,
    }


def body(*entries):
    return json.dumps({"observed_at": NOW.isoformat(), "files": entries}).encode()


class AlertTests(unittest.TestCase):
    def setUp(self):
        private_dir = tempfile.TemporaryDirectory()
        self.addCleanup(private_dir.cleanup)
        self.state = Path(private_dir.name)
        self.sent = []

    def run_body(self, payload, *, send=None, preview=False):
        check_once(
            origin=ORIGIN, load=lambda: payload, now=lambda: NOW,
            state_dir=None if preview else self.state,
            send=self.sent.append if send is None else send,
        )

    def test_exact_72_hours_warns_with_only_safe_fields_and_utc_by_default(self):
        self.run_body(body(entry(refresh_token_expires_at=BOUNDARY)))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("2026-03-29 12:00 UTC", self.sent[0])
        self.assertIn(f"{ORIGIN}/management.html", self.sent[0])
        self.assertIn(INDEX, self.sent[0])
        self.assertNotIn("untrusted", self.sent[0])
        self.assertNotIn("synthetic", self.sent[0])

    def test_configured_zone_applies_daylight_saving_time(self):
        check_once(origin=ORIGIN, load=lambda: body(entry(refresh_token_expires_at=BOUNDARY)),
                   now=lambda: NOW, state_dir=None, send=self.sent.append, time_zone="America/New_York")
        self.assertIn("2026-03-29 08:00 EDT", self.sent[0])

    def test_mixed_case_provider_receives_an_alert(self):
        self.run_body(body(entry(provider="cLaUdE", refresh_token_expires_at=BOUNDARY)))
        self.assertEqual(len(self.sent), 1)

    def test_old_disk_rows_without_known_eligibility_do_not_block_other_accounts(self):
        disk = {"type": "CLAUDE", "name": "disk.json", "refresh_token_expires_at": BOUNDARY}
        unreadable = {"name": "unknown.json", "size": 20, "modtime": NOW.isoformat(), "cooldowns": None}
        self.run_body(body(disk, disk | {"disabled": False}, disk | {"runtime_only": False},
                           {"name": "unrelated.json", "type": "codex"}, unreadable,
                           unreadable | {"provider": "Claude", "disabled": False},
                           entry(refresh_token_expires_at=BOUNDARY)))
        self.assertEqual(len(self.sent), 1)
        self.assertIn(INDEX, self.sent[0])
        self.run_body(body(disk | {"runtime_only": False, "disabled": False}))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("fingerprint", self.sent[1])

    def test_account_hold_excludes_a_deadline_warning(self):
        for marker in ({"refresh_error": {"code": "account_on_hold"}}, {"status_message": "account_on_hold"}):
            with self.subTest(marker=marker):
                self.run_body(body(entry(refresh_token_expires_at=BOUNDARY, **marker)),
                              preview=True)
                self.assertEqual(self.sent, [])

    def test_one_second_outside_window_and_ineligible_accounts_are_silent(self):
        for changes in (
            {"refresh_token_expires_at": "2026-03-29T12:00:01Z"},
            {"refresh_token_expires_at": "2026-03-29T12:00:00.000000001Z"},
            {"disabled": True}, {"runtime_only": True}, {"provider": "codex"},
            {"account_type": "api_key"},
        ):
            with self.subTest(changes=changes):
                row = entry(refresh_token_expires_at=BOUNDARY)
                self.run_body(body(row | changes))
                self.assertEqual(self.sent, [])

    def test_missing_or_invalid_deadline_ignores_access_expiry_and_account_age(self):
        row = entry(access_token_expires_at="2026-03-26T12:01:00Z", created_at="2025-01-01")
        for changes in ({}, {"refresh_token_expires_at": "20260326"}, {"refresh_token_expires_at": None}):
            with self.subTest(changes=changes):
                self.run_body(body(row | changes))
                self.assertEqual(self.sent, [])

    def test_failed_send_is_retried_without_repeating_other_accounts(self):
        payload = body(entry(refresh_token_expires_at=BOUNDARY), entry(id="two", auth_index="1234567890abcdef", refresh_token_expires_at=BOUNDARY))

        def selective_sender(message):
            if INDEX in message:
                raise CheckError("sender failed")
            self.sent.append(message)

        with self.assertRaises(CheckError):
            self.run_body(payload, send=selective_sender)
        self.assertEqual(len(self.sent), 1)
        self.run_body(payload)
        self.run_body(payload)
        self.assertEqual(len(self.sent), 2)
        self.assertIn(INDEX, self.sent[1])

    def test_new_deadline_warns_once_despite_equivalent_offsets_and_missing_metadata(self):
        for expiry in (BOUNDARY, "2026-03-29T14:00:00+02:00", None, "2026-03-29T11:59:59Z",
                       BOUNDARY, "2026-03-28T15:00:00Z"):
            self.run_body(body(entry(refresh_token_expires_at=expiry)))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("2026-03-28 15:00 UTC", self.sent[1])

    def test_deadline_drift_is_compared_to_the_delivered_deadline(self):
        first = "2026-03-28T12:00:04Z"
        for expiry in (first, "2026-03-28T12:00:11Z", "2026-03-28T11:59:04Z", "2026-03-28T12:01:04Z"):
            self.run_body(body(entry(refresh_token_expires_at=expiry)))
        self.assertEqual(len(self.sent), 1)
        for _ in range(2):
            self.run_body(body(entry(refresh_token_expires_at="2026-03-28T12:01:05Z")))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("12:01 UTC", self.sent[1])

    def test_slow_first_send_changes_which_later_accounts_are_in_the_window(self):
        clock = NOW
        entering = "abcdef0123456789"
        payload = body(
            entry(id="first", refresh_token_expires_at=BOUNDARY),
            entry(id="expired", refresh_token_expires_at="2026-03-26T12:00:19Z"),
            entry(id="exactly-now", refresh_token_expires_at="2026-03-26T12:00:20Z"),
            entry(id="entering", auth_index=entering, refresh_token_expires_at="2026-03-29T12:00:20Z"),
            entry(id="still-outside", refresh_token_expires_at="2026-03-29T12:00:20.000000001Z"),
        )

        def send(message):
            nonlocal clock
            self.sent.append(message)
            clock = NOW.replace(second=20)

        check_once(origin=ORIGIN, load=lambda: payload, now=lambda: clock, state_dir=self.state, send=send)
        self.assertEqual(len(self.sent), 2)
        self.assertIn(INDEX, self.sent[0])
        self.assertIn(entering, self.sent[1])

    def test_only_future_deadlines_warn_even_on_the_first_scan(self):
        rows = [entry(id="expired", refresh_token_expires_at="2026-03-26T11:59:59Z"),
                entry(id="now", refresh_token_expires_at="2026-03-26T12:00:00Z"),
                entry(id="future", auth_index="abcdef0123456789",
                      refresh_token_expires_at="2026-03-26T12:00:00.000000001Z")]
        self.run_body(body(*rows))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("abcdef0123456789", self.sent[0])

    def test_credentials_already_requiring_sign_in_stay_silent(self):
        self.run_body(body(entry(id="unknown", requires_sign_in=True),
                           entry(id="known", requires_sign_in=True, refresh_token_expires_at=BOUNDARY)))
        self.assertEqual(self.sent, [])

    def test_preview_uses_a_short_fingerprint_and_leaves_no_state(self):
        row = entry(refresh_token_expires_at=BOUNDARY, auth_index="synthetic\nsecret")
        self.run_body(body(row), preview=True)
        self.run_body(body(row), preview=True)
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0], self.sent[1])
        self.assertRegex(self.sent[0], r"fingerprint [0-9a-f]{12}\b")
        self.assertNotIn("synthetic", self.sent[0])

    def test_partial_or_malformed_response_cannot_send_or_repeat_a_delivered_warning(self):
        row = entry(refresh_token_expires_at=BOUNDARY)
        self.run_body(body(row))
        for bad in (
            b"not-json-secret", b'{"files":[]}', b'{"observed_at":"bad","files":[]}',
            b'{"observed_at":"2026-03-26T12:00:00Z","files":{}}',
            body(entry(id="new", refresh_token_expires_at=BOUNDARY), {"provider": "claude"}),
            body(row | {"requires_sign_in": "false"}), body(row, row),
            body(row | {"account_type": []}), body(row | {"id": 0}),
            body(row)[:-1] + b', "has_more":true}',
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(CheckError, "^invalid credential list$"):
                    self.run_body(bad)
        self.run_body(body(row))
        self.assertEqual(len(self.sent), 1)

    def test_unsafe_state_directory_fails_before_delivery(self):
        os.chmod(self.state, 0o755)
        with self.assertRaises(CheckError):
            self.run_body(body(entry(refresh_token_expires_at=BOUNDARY)))
        self.assertEqual(self.sent, [])

    def test_management_origin_rejects_embedded_secrets_and_insecure_transport(self):
        self.assertEqual(management_origin(ORIGIN), ORIGIN)
        for url in ("http://proxy.invalid", "https://user:secret@proxy.invalid",
                    ORIGIN + "?key=secret", ORIGIN + "/auth/file", ORIGIN + "#secret",
                    ORIGIN + "\n", "https://proxy.invalid:65536"):
            with self.subTest(url=url), self.assertRaises(CheckError):
                management_origin(url)
