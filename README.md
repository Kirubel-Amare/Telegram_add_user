# Telegram Group Invite Tool (Telethon)

An interactive Python CLI tool built with [Telethon](https://docs.telethon.dev/) to read phone numbers from `.xlsx`, `.csv`, or `.txt` files, check which numbers are registered on Telegram without permanently saving contacts, let you select eligible users, and invite them to an existing Telegram group with full error handling and reporting.

## Features

- **Flexible input formats**: Reads phone numbers from Excel (`.xlsx` / `.xlsm`), CSV (`.csv`), or plain text (`.txt`) files, automatically detecting the phone column and skipping headers/comments.
- **Phone validation & normalization**: Uses `phonenumbers` to validate numbers and normalize them to international E.164 format (with optional default region code for local numbers).
- **Temporary contact lookup (no permanent contacts saved)**: Records your existing personal contacts first, temporarily imports valid numbers in batches to resolve Telegram accounts, and immediately deletes newly imported contacts afterward (including in a `finally` cleanup block if interrupted).
- **Pre-invite eligibility filtering**: Flags invalid/duplicate numbers, unregistered numbers, deleted accounts, bots, and users already in the target group.
- **Interactive user selection**: Displays eligible users and lets you choose `all`, specific numbers/ranges (e.g. `1,3,5-10`), or `none`.
- **Group support & error handling**: Supports both Supergroups (`InviteToChannelRequest`) and Basic Groups (`AddChatUserRequest`), and handles `UserPrivacyRestrictedError`, `UserNotMutualContactError`, `UserChannelsTooMuchError`, `UserAlreadyParticipantError`, `FloodWaitError`, and `PeerFloodError`.
- **No automated messaging**: Never sends messages to anyone.
- **Detailed reports**: Saves timestamped `.csv`, `.txt`, and `.pdf` summaries inside `reports/`.

## Telegram API Limitations to Know

- **Phone discovery privacy**: If a user sets *Settings → Privacy and Security → Phone Number → Who can find me by my number* to **My Contacts** and does not have your number, Telegram will not return their account during lookup.
- **Group invite privacy**: Telegram does not reveal a user's *"Who can add me to groups"* privacy setting ahead of time. It is enforced when the invite is sent, at which point `UserPrivacyRestrictedError` is caught and recorded in the report.

## Prerequisites

- Python 3.10+ (tested on Ubuntu 24.04 with Python 3.12)
- Telegram API credentials (`api_id` and `api_hash`) from [my.telegram.org](https://my.telegram.org) (**API development tools**)

## Setup (Ubuntu 24.04)

1. **Create and activate a virtual environment:**

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

2. **Install dependencies:**

   ```bash
   pip install -r requirements.txt
   ```

3. **Configure API credentials securely:**

   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

   Edit `.env` and add your real values from `my.telegram.org`:

   ```env
   TELEGRAM_API_ID=your_numeric_api_id
   TELEGRAM_API_HASH=your_api_hash
   ```

## Usage

Run the interactive tool:

```bash
.venv/bin/python invite_to_group.py
```

You will be prompted to:

1. Enter the path to your `.xlsx`, `.csv`, or `.txt` file.
2. Enter an optional 2-letter default country code (e.g. `ET`, `US`, `GB`) if numbers do not already start with `+`.
3. Log in to Telegram (first run only — phone number, login code sent to your Telegram app, and 2FA password if enabled).
4. Choose the target group from your account's groups.
5. Review the eligible users and select which ones to invite (`all`, `1,3,5-8`, or `none`).

After completion, check the `reports/` directory for the generated CSV, TXT, and PDF reports.

## Running Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Security & Privacy

The following files are excluded via `.gitignore` and must **never** be committed or shared:

- `.env` (your `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`)
- `*.session` / `*.session-journal` (your active Telegram authorization session)
- `phone_numbers.*` and `*.xlsx` (contact spreadsheets/lists)
- `reports/` (invitation reports)
