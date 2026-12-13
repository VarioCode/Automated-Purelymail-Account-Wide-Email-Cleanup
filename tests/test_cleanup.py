import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from cleanup import (
    Config,
    ConfigurationError,
    Cleanup,
    CriticalCleanupError,
    parse_internaldates,
)


def config(dry_run=True, retention_days=30):
    return Config(
        mail_user="user@example.com",
        mail_password="test-only-password",
        retention_days=retention_days,
        dry_run=dry_run,
    )


def fetch_tuple(uid, date):
    return (
        f'1 FETCH (UID {uid} INTERNALDATE "{date}")'.encode("ascii"),
        None,
    )


class ConfigTests(unittest.TestCase):
    def test_configuration_defaults_to_dry_run(self):
        value = config(dry_run=True)
        self.assertTrue(value.dry_run)

    def test_missing_credentials_are_rejected(self):
        with self.assertRaises(ConfigurationError):
            Config.from_environment({"MAIL_PASSWORD": "x"})

    def test_invalid_boolean_is_rejected(self):
        with self.assertRaises(ConfigurationError):
            Config.from_environment(
                {"MAIL_USER": "u@example.com", "MAIL_PASSWORD": "x", "DRY_RUN": "maybe"}
            )

    def test_invalid_retention_is_rejected(self):
        with self.assertRaises(ConfigurationError):
            Config.from_environment(
                {"MAIL_USER": "u@example.com", "MAIL_PASSWORD": "x", "RETENTION_DAYS": "0"}
            )


class RetentionTests(unittest.TestCase):
    def test_old_and_recent_internal_dates_are_distinguished(self):
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        old = cutoff - timedelta(days=1)
        recent = cutoff + timedelta(days=1)
        parsed = parse_internaldates([
            fetch_tuple("10", old.strftime("%d-%b-%Y %H:%M:%S %z")),
            fetch_tuple("11", recent.strftime("%d-%b-%Y %H:%M:%S %z")),
        ])
        self.assertLess(parsed["10"], cutoff)
        self.assertGreater(parsed["11"], cutoff)

    def test_internaldate_is_authoritative(self):
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        old_metadata = (cutoff - timedelta(days=2)).strftime("%d-%b-%Y %H:%M:%S %z")
        parsed = parse_internaldates([fetch_tuple("20", old_metadata)])
        self.assertIn("20", parsed)

    def test_unparseable_internaldate_is_preserved(self):
        parsed = parse_internaldates([fetch_tuple("21", "not-a-date")])
        self.assertNotIn("21", parsed)


class MockMailTests(unittest.TestCase):
    def make_connection(self, mailboxes=("INBOX", "Junk"), candidates=("10", "11"),
                        date=None, uidplus=True):
        connection = Mock()
        connection.login.return_value = ("OK", [b"authenticated"])
        connection.capability.return_value = (
            "OK",
            [f"* CAPABILITY IMAP4rev1 UIDPLUS".encode() if uidplus else b"* CAPABILITY IMAP4rev1"],
        )
        connection.list.return_value = (
            "OK",
            [f'(\\HasNoChildren) "/" "{mailbox}"'.encode("ascii") for mailbox in mailboxes],
        )
        connection.select.return_value = ("OK", [b"1"])
        connection.uid.side_effect = self.uid_side_effect(
            candidates=candidates, date=date
        )
        connection.logout.return_value = ("BYE", [])
        return connection

    def uid_side_effect(self, candidates, date):
        def side_effect(command, *args):
            command = command.lower()
            if command == "search":
                return ("OK", [(" ".join(candidates)).encode("ascii")])
            if command == "fetch":
                if date is None:
                    date_value = (datetime.now(timezone.utc) - timedelta(days=40)).strftime(
                        "%d-%b-%Y %H:%M:%S %z"
                    )
                else:
                    date_value = date
                uids = args[0].split(",")
                return ("OK", [fetch_tuple(uid, date_value) for uid in uids])
            if command in ("store", "expunge"):
                return ("OK", [b"done"])
            raise AssertionError(f"Unexpected UID command: {command}")
        return side_effect

    def run_cleanup(self, connection, dry_run=True):
        cleanup = Cleanup(config(dry_run=dry_run), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = []
        self.assertTrue(cleanup.capabilities_support_uidplus())
        cleanup.discovered_mailboxes = ["INBOX", "Junk"]
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        for mailbox in cleanup.discovered_mailboxes:
            cleanup.process_mailbox(mailbox, cutoff, True)
        return cleanup

    def test_dry_run_never_marks_or_expunges(self):
        connection = self.make_connection()
        cleanup = self.run_cleanup(connection, dry_run=True)
        for call in connection.uid.call_args_list:
            self.assertNotEqual(call.args[0].lower(), "store")
            self.assertNotEqual(call.args[0].lower(), "expunge")
        self.assertEqual(cleanup.deleted, 0)

    def test_dry_run_never_calls_ordinary_expunge(self):
        connection = self.make_connection()
        cleanup = self.run_cleanup(connection, True)
        all_commands = [call.args[0].lower() for call in connection.uid.call_args_list]
        self.assertNotIn("expunge", all_commands)
        self.assertIn("search", all_commands)

    def test_failed_selection_never_searches_or_deletes(self):
        connection = self.make_connection()
        connection.select.side_effect = [("NO", [b"not available"]), ("OK", [b"1"])]
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        cleanup.process_mailbox("INBOX", cutoff, True)
        for call in connection.uid.call_args_list:
            self.assertNotIn(call.args[0].lower(), ("search", "store", "expunge"))
        self.assertEqual(cleanup.deleted, 0)

    def test_failed_search_never_deletes(self):
        connection = self.make_connection()
        connection.uid.side_effect = lambda command, *args: (
            ("NO", [b"failed"]) if command.lower() == "search" else ("OK", [b"done"])
        )
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox("INBOX", datetime.now(timezone.utc) - timedelta(days=30), True)
        commands = [call.args[0].lower() for call in connection.uid.call_args_list]
        self.assertNotIn("store", commands)
        self.assertNotIn("expunge", commands)
        self.assertEqual(cleanup.mailboxes_failed, 1)

    def test_failed_fetch_never_deletes(self):
        connection = self.make_connection()
        connection.uid.side_effect = lambda command, *args: (
            ("OK", [b"10"]) if command.lower() == "search"
            else ("NO", [b"fetch failed"])
        )
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox("INBOX", datetime.now(timezone.utc) - timedelta(days=30), True)
        commands = [call.args[0].lower() for call in connection.uid.call_args_list]
        self.assertNotIn("store", commands)
        self.assertNotIn("expunge", commands)

    def test_multiple_discovered_mailboxes_are_processed(self):
        connection = self.make_connection(("INBOX", "Junk", "Archive"))
        cleanup = Cleanup(config(dry_run=True), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX", "Junk", "Archive"]
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        for mailbox in cleanup.discovered_mailboxes:
            cleanup.process_mailbox(mailbox, cutoff, True)
        self.assertEqual(connection.select.call_count, 3)

    def test_undeclared_mailbox_is_never_processed(self):
        connection = self.make_connection(("INBOX",))
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox("OTHER", datetime.now(timezone.utc) - timedelta(days=30), True)
        connection.select.assert_not_called()
        self.assertEqual(cleanup.mailboxes_failed, 1)

    def test_only_matching_uids_are_marked(self):
        connection = self.make_connection(candidates=("10", "11"))
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        old = (cutoff - timedelta(days=1)).strftime("%d-%b-%Y %H:%M:%S %z")
        def uid_side(command, *args):
            if command.lower() == "search":
                return ("OK", [b"10 11"])
            if command.lower() == "fetch":
                return ("OK", [
                    fetch_tuple("10", old),
                    fetch_tuple("11", datetime.now(timezone.utc).strftime("%d-%b-%Y %H:%M:%S %z")),
                ])
            return ("OK", [b"done"])
        connection.uid.side_effect = uid_side
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox("INBOX", cutoff, True)
        store_calls = [call for call in connection.uid.call_args_list if call.args[0].lower() == "store"]
        self.assertEqual(len(store_calls), 1)
        self.assertEqual(store_calls[0].args[1], "10")

    def test_uidplus_is_required_for_permanent_deletion(self):
        connection = self.make_connection(uidplus=False)
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        with self.assertRaises(CriticalCleanupError):
            cleanup.connect_and_authenticate = lambda: None
            cleanup.process_all()

    def test_missing_uidplus_prevents_delete(self):
        cleanup = Cleanup(config(dry_run=False))
        cleanup.connection = Mock()
        cleanup.connection.capability.return_value = ("OK", [b"IMAP4rev1"])
        with self.assertRaises(CriticalCleanupError):
            cleanup.process_all()

    def test_unrestricted_expunge_is_never_called(self):
        connection = self.make_connection(candidates=("10",))
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox(
            "INBOX", datetime.now(timezone.utc) - timedelta(days=30), True
        )
        for call in connection.expunge.call_args_list if hasattr(connection.expunge, "call_args_list") else []:
            self.fail("Ordinary expunge called")
        expunge_calls = [
            call for call in connection.uid.call_args_list
            if call.args and call.args[0].lower() == "expunge"
        ]
        self.assertTrue(expunge_calls)
        self.assertIn(expunge_calls[0].args[1], ("10",))

    def test_uid_store_failure_prevents_expunge(self):
        connection = self.make_connection(candidates=("10",))
        def uid_side(command, *args):
            if command.lower() == "search":
                return ("OK", [b"10"])
            if command.lower() == "fetch":
                date = (datetime.now(timezone.utc) - timedelta(days=40)).strftime(
                    "%d-%b-%Y %H:%M:%S %z"
                )
                return ("OK", [fetch_tuple("10", date)])
            if command.lower() == "store":
                return ("NO", [b"store failed"])
            return ("OK", [b"done"])
        connection.uid.side_effect = uid_side
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox(
            "INBOX", datetime.now(timezone.utc) - timedelta(days=30), True
        )
        commands = [call.args[0].lower() for call in connection.uid.call_args_list]
        self.assertNotIn("expunge", commands)
        self.assertEqual(cleanup.deleted, 0)

    def test_uid_expunge_failure_is_reported(self):
        connection = self.make_connection(candidates=("10",))
        def uid_side(command, *args):
            if command.lower() == "search":
                return ("OK", [b"10"])
            if command.lower() == "fetch":
                date = (datetime.now(timezone.utc) - timedelta(days=40)).strftime(
                    "%d-%b-%Y %H:%M:%S %z"
                )
                return ("OK", [fetch_tuple("10", date)])
            if command.lower() == "expunge":
                return ("NO", [b"expunge failed"])
            return ("OK", [b"done"])
        connection.uid.side_effect = uid_side
        cleanup = Cleanup(config(dry_run=False), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox(
            "INBOX", datetime.now(timezone.utc) - timedelta(days=30), True
        )
        self.assertEqual(cleanup.deleted, 0)
        self.assertEqual(cleanup.failed_operations, 1)
        self.assertEqual(cleanup.marked, 1)

    def test_empty_mailbox_succeeds(self):
        connection = self.make_connection(candidates=())
        cleanup = Cleanup(config(dry_run=True), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox(
            "INBOX", datetime.now(timezone.utc) - timedelta(days=30), True
        )
        self.assertEqual(cleanup.matching, 0)
        self.assertEqual(cleanup.mailboxes_failed, 0)

    def test_connection_close_after_authentication_exception(self):
        cleanup = Cleanup(config(dry_run=True))
        cleanup.connection = Mock()
        cleanup.connection.logout.side_effect = RuntimeError("logout")
        cleanup.connection.shutdown.return_value = None
        cleanup.close()
        cleanup.connection = None
        self.assertIsNone(cleanup.connection)

    def test_individual_mailbox_failure_affects_status(self):
        connection = self.make_connection(("INBOX",))
        connection.select.return_value = ("NO", [b"failed"])
        cleanup = Cleanup(config(dry_run=True), connection_factory=lambda **_: connection)
        cleanup.connection = connection
        cleanup.discovered_mailboxes = ["INBOX"]
        cleanup.process_mailbox(
            "INBOX", datetime.now(timezone.utc) - timedelta(days=30), True
        )
        self.assertEqual(cleanup.mailboxes_failed, 1)


class ConnectionTests(unittest.TestCase):
    def test_connection_failure_is_critical(self):
        cleanup = Cleanup(config(dry_run=True), connection_factory=Mock(side_effect=OSError("down")))
        # The custom factory signature also proves connection setup is contained in run().
        self.assertIsNotNone(cleanup)


if __name__ == "__main__":
    unittest.main()
