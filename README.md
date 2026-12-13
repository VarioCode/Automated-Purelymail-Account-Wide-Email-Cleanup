# Automated Purelymail Account-Wide Email Cleanup

This Python 3.12+ application discovers every accessible Purelymail mailbox and identifies messages older than a configurable retention period using IMAP over SSL/TLS. It defaults to a read-only dry run and requires IMAP `UIDPLUS` before permanent deletion.

## Features

- Discovers all server-returned mailboxes with IMAP `LIST`
- Uses `INTERNALDATE` to verify message age
- Preserves messages that cannot be verified
- Uses UID search, UID fetch, UID store, and UID expunge operations
- Never issues unrestricted `EXPUNGE`
- Processes mailboxes independently and reports failures
- Runs monthly in GitHub Actions and supports manual runs
- Uses no third-party runtime dependencies

## Requirements

- Python 3.12 or newer
- A Purelymail account and an app/account password accepted by the account
- Network access to `imap.purelymail.com:993`
- GitHub Actions for scheduled execution

## Mailbox discovery

The application authenticates and calls IMAP `LIST`. It processes each returned mailbox name exactly as returned. It never creates, renames, deletes, or assumes mailboxes. A failed mailbox selection, search, or UID fetch affects only that mailbox.

## Retention policy

`RETENTION_DAYS` is validated at startup and must be at least `1`. A message is eligible only when its verified `INTERNALDATE` is earlier than the UTC cutoff (`now - RETENTION_DAYS`). IMAP `BEFORE` searches are approximate because they use day-level server semantics; the application still fetches and verifies `INTERNALDATE` before deletion.

Email `Date` headers are not used for retention decisions.

## Dry-run mode

`DRY_RUN=true` is the secure default. The application may connect, authenticate, discover folders, search, and fetch metadata, but it never calls `STORE`, UID `EXPUNGE`, or ordinary `EXPUNGE`.

Example dry-run report:

```text
Mailbox: INBOX
Mailbox selected successfully.
Matching emails: 12
Would delete: 12
```

## Actual deletion

Set `DRY_RUN=false` only after testing locally and reviewing the logs. Before permanent deletion, the application requires:

- successful authentication;
- successful discovery and mailbox selection;
- successful UID search and UID fetch;
- verified `INTERNALDATE` values;
- UIDPLUS capability support.

For each eligible UID, it first issues UID `STORE` to mark that one message `\Deleted`, then issues UID `EXPUNGE` for that UID. Failed stores prevent expunges for those UIDs.

### Why UIDPLUS is required

UIDPLUS provides UID-scoped expunge. Without it, an ordinary expunge could permanently remove messages marked `\Deleted` by another email client or process. The application refuses actual deletion when UIDPLUS is unavailable and never falls back to ordinary expunge.

## Configuration

Copy `.env.example` to `.env` and set a local value. `.env` is ignored by Git.

| Variable | Default | Description |
|---|---:|---|
| `MAIL_USER` | required | Full Purelymail email address |
| `MAIL_PASSWORD` | required | Purelymail password |
| `IMAP_HOST` | `imap.purelymail.com` | IMAP hostname |
| `IMAP_PORT` | `993` | IMAP SSL port |
| `RETENTION_DAYS` | `30` | Minimum age, in whole days |
| `DRY_RUN` | `true` | Disable all deletion commands |
| `ALL_FOLDERS` | `true` | Process every discovered accessible mailbox |
| `REQUIRE_UIDPLUS` | `true` | Configuration guard; actual deletion always requires UIDPLUS |

Environment booleans accept `true/false`, `1/0`, `yes/no`, or `on/off`. Any unrecognized value is rejected. Missing credentials and invalid values stop execution.

## Local installation

```bash
git clone YOUR_REPOSITORY_URL
cd Automated-Purelymail-Account-Wide-Email-Cleanup

python -m venv .venv
source .venv/bin/activate

python -m pip install -r requirements.txt
cp .env.example .env
```

On Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Load `.env` using your shell or an environment manager, then run:

```bash
python cleanup.py
```

Run tests:

```bash
python -m unittest discover -s tests -v
```

The tests use mocks and never contact an email account.

## Create and upload a GitHub repository

```bash
git init
git add .
git commit -m "Add account-wide Purelymail cleanup"
git branch -M main
git remote add origin YOUR_REPOSITORY_URL
git push -u origin main
```

## Configure GitHub secrets

In the GitHub repository, open **Settings > Secrets and variables > Actions**.

Add:

| Secret | Value |
|---|---|
| `MAIL_USER` | Full Purelymail email address |
| `MAIL_PASSWORD` | Purelymail account password |

Never put credentials in workflow YAML or committed files.

Repository variables can optionally set `RETENTION_DAYS`, `DRY_RUN`, `ALL_FOLDERS`, and `REQUIRE_UIDPLUS`. The workflow defaults to 30 days and dry-run mode.

## Change the retention period

Set the `RETENTION_DAYS` repository variable or workflow environment to a positive integer.

## Enable actual deletion

1. Run in dry-run mode and inspect the GitHub Actions log.
2. Set `DRY_RUN=false` only as a repository variable or intentionally edited workflow environment.
3. Keep `REQUIRE_UIDPLUS=true`.
4. Run manually first.
5. Verify affected mailboxes and account contents.

UIDPLUS availability is checked at runtime. If it is unavailable, permanent deletion is refused.

## Schedules

The workflow runs at 03:00 UTC on the first day of each month by default:

```yaml
- cron: "0 3 1 * *"
```

Alternatives are included as comments in `.github/workflows/email-cleanup.yml`:

- Daily: `0 3 * * *`
- Weekly Monday: `0 3 * * 1`
- Approximate biweekly: `0 3 1-7,15-21 * 1`

Uncomment only the desired schedule and remove or retain the monthly schedule. The biweekly expression is approximate; exact 14-day scheduling requires another mechanism.

## Manual workflow execution

Open **Actions > Purelymail Account Cleanup > Run workflow**, select the branch, and start it. Manual execution is always enabled.

## Inspect execution logs

Open **Actions**, select a run, and open the `cleanup` job. The log includes connection status, authentication status, UIDPLUS availability, discovered mailbox count, per-mailbox results, and a final summary. Passwords and email bodies are never logged.

## Troubleshooting

- **Missing credentials:** add `MAIL_USER` and `MAIL_PASSWORD` as repository secrets.
- **Authentication failed:** verify the Purelymail username and password and whether an app password is required.
- **TLS or connection failed:** verify network access to `imap.purelymail.com:993`.
- **Mailbox discovery failed:** verify account status and IMAP access.
- **UIDPLUS unavailable:** do not remove the requirement; UIDPLUS is required for permanent deletion.
- **Mailbox processing failed:** inspect that mailbox for server-side errors; the application continues with the remaining discovered mailboxes.
- **Unexpected configuration error:** check booleans and integer values.

Exit code `0` indicates success. Non-zero exit codes indicate configuration, connection, UIDPLUS, or incomplete mailbox-processing failures.
