#!/usr/bin/env python3
"""Safely remove old messages from a Purelymail account over IMAP."""

from __future__ import annotations

import imaplib
import logging
import os
import re
import ssl
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterable, Optional, Sequence


LOG = logging.getLogger("purelymail_cleanup")
TRUE_VALUES = {"true", "1", "yes", "on"}
FALSE_VALUES = {"false", "0", "no", "off"}
INTERNALDATE_RE = re.compile(r'INTERNALDATE\s+"([^"]+)"', re.IGNORECASE)
UID_RE = re.compile(r"\bUID\s+(\d+)\b", re.IGNORECASE)


class ConfigurationError(ValueError):
    pass


class CriticalCleanupError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    mail_user: str
    mail_password: str
    imap_host: str = "imap.purelymail.com"
    imap_port: int = 993
    retention_days: int = 30
    dry_run: bool = True
    all_folders: bool = True
    require_uidplus: bool = True

    @classmethod
    def from_environment(cls, environ: Optional[dict[str, str]] = None) -> "Config":
        env = os.environ if environ is None else environ
        mail_user = env.get("MAIL_USER", "").strip()
        mail_password = env.get("MAIL_PASSWORD", "")
        if not mail_user:
            raise ConfigurationError("MAIL_USER is required")
        if not mail_password:
            raise ConfigurationError("MAIL_PASSWORD is required")

        host = env.get("IMAP_HOST", "imap.purelymail.com").strip()
        if not host:
            raise ConfigurationError("IMAP_HOST cannot be empty")

        try:
            port = int(env.get("IMAP_PORT", "993"))
        except ValueError as exc:
            raise ConfigurationError("IMAP_PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise ConfigurationError("IMAP_PORT must be between 1 and 65535")

        try:
            retention_days = int(env.get("RETENTION_DAYS", "30"))
        except ValueError as exc:
            raise ConfigurationError("RETENTION_DAYS must be an integer") from exc
        if retention_days < 1:
            raise ConfigurationError("RETENTION_DAYS must be at least 1")

        dry_run = parse_bool(env, "DRY_RUN", True)
        all_folders = parse_bool(env, "ALL_FOLDERS", True)
        require_uidplus = parse_bool(env, "REQUIRE_UIDPLUS", True)

        return cls(
            mail_user=mail_user,
            mail_password=mail_password,
            imap_host=host,
            imap_port=port,
            retention_days=retention_days,
            dry_run=dry_run,
            all_folders=all_folders,
            require_uidplus=require_uidplus,
        )


def parse_bool(environ: dict[str, str], name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ConfigurationError(
        f"{name} must be one of: true/false, 1/0, yes/no, on/off"
    )


def decode_modified_utf7(value: str) -> str:
    # IMAP4 revised UTF-7 is close to, but not identical to, Python's utf-7 codec.
    try:
        encoded = value.replace("&-", "&")
        encoded = re.sub(r"&([^-]+)-", lambda m: "+" + m.group(1).replace(",", "/") + "-", encoded)
        return encoded.encode("ascii").decode("imap4-utf-7")
    except (UnicodeDecodeError, LookupError):
        return value


def parse_list_response(lines: Iterable[object]) -> list[str]:
    mailboxes: list[str] = []
    for line in lines:
        if not isinstance(line, (bytes, str)):
            continue
        text = line.decode("ascii", "replace") if isinstance(line, bytes) else line
        match = re.match(r'\([^)]*\)\s+(?:NIL|"(?:[^"\\]|\\.)*")\s+(?:"((?:[^"\\]|\\.)*)"|([^ ]+))', text)
        if not match:
            continue
        name = match.group(1) if match.group(1) is not None else match.group(2)
        name = name.replace('\\"', '"').replace("\\\\", "\\")
        if name:
            mailboxes.append(decode_modified_utf7(name))
    return mailboxes


def parse_search_uids(data: object) -> list[str]:
    if not data:
        return []
    if isinstance(data, (bytes, str)):
        chunks = [data]
    else:
        chunks = list(data)
    uids: list[str] = []
    for chunk in chunks:
        if not isinstance(chunk, (bytes, str)):
            continue
        text = chunk.decode("ascii", "replace") if isinstance(chunk, bytes) else chunk
        for uid in text.split():
            if uid.isdigit() and uid not in uids:
                uids.append(uid)
    return uids


def parse_internaldates(fetch_data: object) -> dict[str, datetime]:
    result: dict[str, datetime] = {}
    if not fetch_data:
        return result

    chunks: list[object]
    if isinstance(fetch_data, (bytes, str)):
        chunks = [fetch_data]
    else:
        chunks = list(fetch_data)

    for item in chunks:
        if isinstance(item, tuple):
            header = item[0]
            metadata = item[1]
        else:
            header = item
            metadata = None
        if isinstance(header, bytes):
            header_text = header.decode("ascii", "replace")
        elif isinstance(header, str):
            header_text = header
        else:
            continue

        uid_match = UID_RE.search(header_text)
        if not uid_match:
            continue
        uid = uid_match.group(1)
        date_match = INTERNALDATE_RE.search(header_text)
        if not date_match and metadata:
            metadata_text = metadata.decode("ascii", "replace") if isinstance(metadata, bytes) else str(metadata)
            date_match = INTERNALDATE_RE.search(metadata_text)
        if not date_match:
            continue
        try:
            parsed = parsedate_to_datetime(date_match.group(1))
        except (TypeError, ValueError, OverflowError):
            continue
        if parsed is None:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        result[uid] = parsed.astimezone(timezone.utc)
    return result


class Cleanup:
    def __init__(self, config: Config, connection_factory=imaplib.IMAP4_SSL):
        self.config = config
        self.connection_factory = connection_factory
        self.connection = None
        self.discovered_mailboxes: list[str] = []
        self.mailboxes_processed = 0
        self.mailboxes_failed = 0
        self.matching = 0
        self.marked = 0
        self.deleted = 0
        self.failed_operations = 0

    def connect_and_authenticate(self) -> None:
        LOG.info("Connecting to %s:%d...", self.config.imap_host, self.config.imap_port)
        context = ssl.create_default_context()
        try:
            if self.connection_factory is imaplib.IMAP4_SSL:
                self.connection = imaplib.IMAP4_SSL(
                    host=self.config.imap_host,
                    port=self.config.imap_port,
                    ssl_context=context,
                    timeout=30,
                )
            else:
                self.connection = self.connection_factory(
                    host=self.config.imap_host,
                    port=self.config.imap_port,
                    ssl_context=context,
                )
        except (OSError, ssl.SSLError, imaplib.IMAP4.error) as exc:
            raise CriticalCleanupError(f"IMAP connection failed: {type(exc).__name__}") from exc
        LOG.info("Connection successful.")

        try:
            status, _ = self.connection.login(
                self.config.mail_user,
                self.config.mail_password,
            )
        except imaplib.IMAP4.error as exc:
            raise CriticalCleanupError("IMAP authentication failed") from exc
        if status != "OK":
            raise CriticalCleanupError("IMAP authentication failed")
        LOG.info("Authentication successful.")

    def close(self) -> None:
        if self.connection is None:
            return
        try:
            self.connection.logout()
        except Exception:
            try:
                self.connection.shutdown()
            except Exception:
                pass
        finally:
            self.connection = None

    def capabilities_support_uidplus(self) -> bool:
        if self.connection is None:
            return False
        status, data = self.connection.capability()
        if status != "OK":
            raise CriticalCleanupError("Unable to read IMAP capabilities")
        text = " ".join(
            item.decode("ascii", "replace") if isinstance(item, bytes) else str(item)
            for item in (data or [])
        ).upper()
        available = "UIDPLUS" in re.split(r"\s+", text)
        LOG.info("UIDPLUS availability: %s", "AVAILABLE" if available else "UNAVAILABLE")
        return available

    def discover_mailboxes(self) -> list[str]:
        if self.connection is None:
            raise CriticalCleanupError("Not connected")
        status, data = self.connection.list()
        if status != "OK":
            raise CriticalCleanupError("Mailbox discovery failed")
        mailboxes = parse_list_response(data or [])
        self.discovered_mailboxes = mailboxes
        LOG.info("Discovered mailboxes: %d", len(mailboxes))
        return mailboxes

    def process_all(self) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.config.retention_days)
        LOG.info("Retention period: %d days", self.config.retention_days)
        LOG.info("Dry-run mode: %s", "ENABLED" if self.config.dry_run else "DISABLED")
        LOG.info("Account-wide cleanup: %s", "ENABLED" if self.config.all_folders else "DISABLED")

        uidplus = self.capabilities_support_uidplus()
        if not self.config.dry_run and not uidplus:
            raise CriticalCleanupError(
                "Permanent deletion requested but UIDPLUS is unavailable"
            )

        mailboxes = self.discover_mailboxes()
        for mailbox in mailboxes:
            self.process_mailbox(mailbox, cutoff, uidplus)

        return 0 if self.mailboxes_failed == 0 else 1

    def process_mailbox(self, mailbox: str, cutoff: datetime, uidplus: bool) -> None:
        if mailbox not in self.discovered_mailboxes:
            LOG.error("Refusing undeclared mailbox: %s", mailbox)
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return
        if self.connection is None:
            return

        LOG.info("----------------------------------------------------")
        LOG.info("Mailbox: %s", mailbox)
        try:
            status, _ = self.connection.select(mailbox)
        except Exception as exc:
            LOG.error("Mailbox selection failed: %s", type(exc).__name__)
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return
        if status != "OK":
            LOG.error("Mailbox selection failed")
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return
        LOG.info("Mailbox selected successfully.")
        self.mailboxes_processed += 1

        search_date = cutoff.strftime("%d-%b-%Y")
        try:
            status, data = self.connection.uid("search", None, f"BEFORE {search_date}")
        except Exception as exc:
            LOG.error("IMAP search failed: %s", type(exc).__name__)
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return
        if status != "OK":
            LOG.error("IMAP search failed")
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return

        candidate_uids = parse_search_uids(data)
        if not candidate_uids:
            LOG.info("Matching emails: 0")
            return

        try:
            status, fetch_data = self.connection.uid(
                "fetch", ",".join(candidate_uids), "(INTERNALDATE)"
            )
        except Exception as exc:
            LOG.error("UID fetch failed: %s", type(exc).__name__)
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return
        if status != "OK":
            LOG.error("UID fetch failed")
            self.mailboxes_failed += 1
            self.failed_operations += 1
            return

        verified_dates = parse_internaldates(fetch_data)
        eligible = [
            uid
            for uid in candidate_uids
            if uid in verified_dates and verified_dates[uid] < cutoff
        ]
        self.matching += len(eligible)
        LOG.info("Matching emails: %d", len(eligible))

        if not eligible:
            return
        if self.config.dry_run:
            LOG.info("Would delete: %d", len(eligible))
            return

        if not uidplus:
            LOG.error("Permanent deletion unavailable: UIDPLUS is required")
            self.mailboxes_failed += 1
            self.failed_operations += len(eligible)
            return

        self.delete_uids(eligible)

    def delete_uids(self, uids: Sequence[str]) -> None:
        for uid in uids:
            try:
                status, _ = self.connection.uid(
                    "store", uid, "+FLAGS.SILENT", "(\\Deleted)"
                )
            except Exception as exc:
                LOG.error("UID STORE failed for UID %s: %s", uid, type(exc).__name__)
                self.failed_operations += 1
                continue
            if status != "OK":
                LOG.error("UID STORE failed for UID %s", uid)
                self.failed_operations += 1
                continue
            self.marked += 1

            try:
                status, _ = self.connection.uid("expunge", uid)
            except Exception as exc:
                LOG.error("UID EXPUNGE failed for UID %s: %s", uid, type(exc).__name__)
                self.failed_operations += 1
                continue
            if status != "OK":
                LOG.error("UID EXPUNGE failed for UID %s", uid)
                self.failed_operations += 1
                continue
            self.deleted += 1

    def print_summary(self) -> None:
        LOG.info("====================================================")
        LOG.info("FINAL SUMMARY")
        LOG.info("Mailboxes discovered: %d", len(self.discovered_mailboxes))
        LOG.info("Mailboxes processed: %d", self.mailboxes_processed)
        LOG.info("Mailboxes failed: %d", self.mailboxes_failed)
        LOG.info("Total matching emails: %d", self.matching)
        LOG.info("Emails marked for deletion: %d", self.marked)
        LOG.info("Total emails deleted: %d", self.deleted)
        LOG.info("Failed operations: %d", self.failed_operations)
        LOG.info("Execution mode: %s", "DRY RUN" if self.config.dry_run else "DELETION")
        LOG.info(
            "Execution result: %s",
            "SUCCESS" if self.mailboxes_failed == 0 and self.failed_operations == 0 else "FAILURE",
        )
        LOG.info("====================================================")


def run(config: Optional[Config] = None) -> int:
    try:
        if config is None:
            config = Config.from_environment()
    except ConfigurationError as exc:
        LOG.error("Configuration error: %s", exc)
        return 2

    LOG.info("====================================================")
    LOG.info("PURELYMAIL ACCOUNT CLEANUP")
    LOG.info("====================================================")
    cleanup = Cleanup(config)
    try:
        cleanup.connect_and_authenticate()
        return cleanup.process_all()
    except CriticalCleanupError as exc:
        LOG.error("%s", exc)
        return 2
    except Exception as exc:
        LOG.error("Unexpected cleanup failure: %s", type(exc).__name__)
        return 2
    finally:
        cleanup.close()
        cleanup.print_summary()


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    return run()


if __name__ == "__main__":
    sys.exit(main())
