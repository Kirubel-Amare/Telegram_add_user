"""Interactive Telethon tool to check phone numbers and invite eligible users to a group."""

from __future__ import annotations

import asyncio
import csv
from dataclasses import dataclass
from datetime import datetime
import getpass
import os
from pathlib import Path
import sys
from typing import Any

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InputUserDeactivatedError,
    PeerFloodError,
    SessionPasswordNeededError,
    UserAlreadyParticipantError,
    UserChannelsTooMuchError,
    UserIdInvalidError,
    UserNotMutualContactError,
    UserPrivacyRestrictedError,
    UsersTooMuchError,
)
from telethon.tl.functions.channels import InviteToChannelRequest
from telethon.tl.functions.contacts import (
    DeleteContactsRequest,
    GetContactsRequest,
    ImportContactsRequest,
)
from telethon.tl.functions.messages import AddChatUserRequest
from telethon.tl.types import Channel, Chat, InputPhoneContact, InputUser, User

from pdf_report import PdfReportRow, generate_invite_pdf
from phone_loader import ParsedPhoneEntry, load_phone_numbers, parse_selection_input


BASE_DIR = Path(__file__).resolve().parent
SESSION_PATH = BASE_DIR / "telegram_session"
REPORTS_DIR = BASE_DIR / "reports"
LOOKUP_BATCH_SIZE = 20
LOOKUP_DELAY_SECONDS = 1.5
INVITE_DELAY_SECONDS = 6.0
MAX_AUTO_FLOOD_WAIT_SECONDS = 120


@dataclass
class CandidateRecord:
    """Tracks a single phone entry from input through lookup and invitation."""

    raw_input: str
    normalized_phone: str | None
    category: str
    status: str
    reason: str = ""
    user_id: int | None = None
    access_hash: int | None = None
    username: str = ""
    full_name: str = ""


def _format_user_name(user: User) -> str:
    """Build a display name from a Telegram User object."""
    parts = [p for p in (user.first_name or "", user.last_name or "") if p]
    return " ".join(parts).strip() or "(No name)"


def _load_credentials() -> tuple[int, str]:
    """Load and validate Telegram API credentials from .env."""
    env_path = BASE_DIR / ".env"
    load_dotenv(dotenv_path=env_path)

    raw_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not raw_id or not api_hash or raw_id == "12345678" or api_hash == "your_api_hash_here":
        print("\nMissing or placeholder Telegram API credentials in .env.")
        print(f"Create or edit {env_path} with your real TELEGRAM_API_ID and TELEGRAM_API_HASH.")
        sys.exit(1)

    if not raw_id.isdigit():
        print("\nTELEGRAM_API_ID in .env must be a numeric ID.")
        sys.exit(1)

    return int(raw_id), api_hash


async def _authenticate_client(client: TelegramClient) -> None:
    """Connect and interactively authenticate the user without storing passwords."""
    await client.connect()
    if await client.is_user_authorized():
        me = await client.get_me()
        print(f"Logged in as {_format_user_name(me)} (ID: {me.id}).")
        return

    print("\n--- Telegram Authentication ---")
    print("Your phone number, login code, and 2FA password stay only on this computer.")
    phone = input("Enter your Telegram phone number (with country code, e.g. +2519...): ").strip()
    await client.send_code_request(phone)
    code = input("Enter the login code sent to your Telegram app: ").strip()

    try:
        await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        password = getpass.getpass("Enter your Telegram 2FA password (input hidden): ")
        await client.sign_in(password=password)

    me = await client.get_me()
    print(f"Successfully logged in as {_format_user_name(me)}.")


async def _select_target_group(client: TelegramClient) -> Any:
    """List the user's groups and prompt them to choose one."""
    print("\nFetching your Telegram groups...")
    dialogs = await client.get_dialogs()
    groups = [d for d in dialogs if d.is_group]

    if not groups:
        print("No Telegram groups found on your account.")
        sys.exit(1)

    print("\nAvailable Telegram groups:")
    for idx, dialog in enumerate(groups, start=1):
        entity = dialog.entity
        kind = "Supergroup" if isinstance(entity, Channel) else "Basic Group"
        count = getattr(entity, "participants_count", None)
        count_str = f" | ~{count} members" if count is not None else ""
        print(f"  {idx:>2}. {dialog.name} [{kind}{count_str}]")

    while True:
        choice = input("\nEnter the number of the target group (or 'q' to quit): ").strip()
        if choice.lower() in {"q", "quit"}:
            sys.exit(0)
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(groups):
                selected = groups[idx - 1]
                print(f"Selected group: {selected.name}")
                return selected.entity
        print(f"Please enter a number between 1 and {len(groups)}.")


async def _cleanup_temporary_contacts(
    client: TelegramClient,
    contacts_to_delete: dict[int, InputUser],
) -> None:
    """Delete temporarily imported contacts so personal contacts remain unchanged."""
    if not contacts_to_delete:
        return
    all_users = list(contacts_to_delete.values())
    for i in range(0, len(all_users), 50):
        chunk = all_users[i : i + 50]
        try:
            await client(DeleteContactsRequest(id=chunk))
            for iu in chunk:
                contacts_to_delete.pop(iu.user_id, None)
        except FloodWaitError as exc:
            if exc.seconds <= MAX_AUTO_FLOOD_WAIT_SECONDS:
                print(f"Rate limit during contact cleanup; waiting {exc.seconds}s...")
                await asyncio.sleep(exc.seconds + 1)
                await client(DeleteContactsRequest(id=chunk))
                for iu in chunk:
                    contacts_to_delete.pop(iu.user_id, None)
            else:
                print(f"Warning: FloodWait ({exc.seconds}s) prevented deleting {len(chunk)} temporary contacts.")
        except Exception as exc:
            print(f"Warning: Error while cleaning up temporary contacts: {exc}")


async def _resolve_phone_numbers(
    client: TelegramClient,
    valid_entries: list[ParsedPhoneEntry],
    existing_contact_ids: set[int],
    existing_users_by_phone: dict[str, User],
    contacts_to_cleanup: dict[int, InputUser],
) -> dict[str, User]:
    """
    Temporarily import phone numbers in batches to check which are on Telegram,
    immediately deleting any newly added contacts afterward.
    """
    resolved_by_e164: dict[str, User] = {}

    for batch_start in range(0, len(valid_entries), LOOKUP_BATCH_SIZE):
        batch = valid_entries[batch_start : batch_start + LOOKUP_BATCH_SIZE]
        payload = [
            InputPhoneContact(
                client_id=batch_start + offset,
                phone=entry.normalized_e164 or "",
                first_name=f"TmpCheck_{batch_start + offset}",
                last_name="",
            )
            for offset, entry in enumerate(batch)
        ]

        result = None
        while result is None:
            try:
                result = await client(ImportContactsRequest(payload))
            except FloodWaitError as exc:
                if exc.seconds <= MAX_AUTO_FLOOD_WAIT_SECONDS:
                    print(f"Rate limit during number lookup; waiting {exc.seconds}s...")
                    await asyncio.sleep(exc.seconds + 1)
                else:
                    print(f"Lookup stopped due to long FloodWait ({exc.seconds}s).")
                    return resolved_by_e164

        users_by_id = {u.id: u for u in result.users if isinstance(u, User)}
        imported_by_client_id = {
            imp.client_id: users_by_id[imp.user_id]
            for imp in result.imported
            if imp.user_id in users_by_id
        }
        returned_by_digits = {
            u.phone.lstrip("+"): u for u in users_by_id.values() if getattr(u, "phone", None)
        }

        for offset, entry in enumerate(batch):
            cid = batch_start + offset
            e164 = entry.normalized_e164 or ""
            digits = e164.lstrip("+")

            user = imported_by_client_id.get(cid)
            if user is None:
                user = returned_by_digits.get(digits) or existing_users_by_phone.get(digits)
            if user is not None:
                resolved_by_e164[e164] = user

        # Queue and immediately delete newly imported contacts from this batch
        batch_cleanup: dict[int, InputUser] = {}
        for user in users_by_id.values():
            if user.id not in existing_contact_ids and user.access_hash is not None:
                iu = InputUser(user.id, user.access_hash)
                contacts_to_cleanup[user.id] = iu
                batch_cleanup[user.id] = iu

        await _cleanup_temporary_contacts(client, batch_cleanup)
        for uid in list(contacts_to_cleanup.keys()):
            if uid not in batch_cleanup:
                contacts_to_cleanup.pop(uid, None)

        if batch_start + LOOKUP_BATCH_SIZE < len(valid_entries):
            await asyncio.sleep(LOOKUP_DELAY_SECONDS)

    return resolved_by_e164


async def _fetch_existing_member_ids(client: TelegramClient, group_entity: Any) -> set[int] | None:
    """Fetch current member IDs of the target group if permitted."""
    try:
        participants = await client.get_participants(group_entity)
        return {p.id for p in participants}
    except Exception as exc:
        print(
            f"Note: Could not pre-fetch existing group members ({exc}). "
            "Duplicates will still be caught safely during invitation."
        )
        return None


def _build_records(
    valid_entries: list[ParsedPhoneEntry],
    invalid_entries: list[ParsedPhoneEntry],
    resolved_by_e164: dict[str, User],
    member_ids: set[int] | None,
) -> list[CandidateRecord]:
    """Categorize every input entry into eligible or non-eligible records."""
    records: list[CandidateRecord] = []

    for bad in invalid_entries:
        records.append(
            CandidateRecord(
                raw_input=bad.raw_value,
                normalized_phone=bad.normalized_e164,
                category="invalid",
                status="Skipped (Invalid/Duplicate)",
                reason=bad.error or "Invalid phone number",
            )
        )

    for entry in valid_entries:
        e164 = entry.normalized_e164 or ""
        user = resolved_by_e164.get(e164)
        if user is None:
            records.append(
                CandidateRecord(
                    raw_input=entry.raw_value,
                    normalized_phone=e164,
                    category="not_registered",
                    status="Not registered",
                    reason="Number not found on Telegram (or hidden by user's phone-discovery privacy)",
                )
            )
            continue

        username = f"@{user.username}" if user.username else ""
        full_name = _format_user_name(user)

        if user.deleted:
            records.append(
                CandidateRecord(
                    raw_input=entry.raw_value,
                    normalized_phone=e164,
                    category="deleted",
                    status="Skipped (Deleted account)",
                    reason="Account is deleted/deactivated",
                    user_id=user.id,
                    access_hash=user.access_hash,
                    username=username,
                    full_name=full_name,
                )
            )
        elif user.bot:
            records.append(
                CandidateRecord(
                    raw_input=entry.raw_value,
                    normalized_phone=e164,
                    category="bot",
                    status="Skipped (Bot account)",
                    reason="Account is a bot",
                    user_id=user.id,
                    access_hash=user.access_hash,
                    username=username,
                    full_name=full_name,
                )
            )
        elif member_ids is not None and user.id in member_ids:
            records.append(
                CandidateRecord(
                    raw_input=entry.raw_value,
                    normalized_phone=e164,
                    category="already_in_group",
                    status="Skipped (Already in group)",
                    reason="User is already a member of the target group",
                    user_id=user.id,
                    access_hash=user.access_hash,
                    username=username,
                    full_name=full_name,
                )
            )
        elif user.access_hash is None:
            records.append(
                CandidateRecord(
                    raw_input=entry.raw_value,
                    normalized_phone=e164,
                    category="invalid",
                    status="Failed (Missing access hash)",
                    reason="Telegram did not provide an access hash for this user",
                    user_id=user.id,
                    username=username,
                    full_name=full_name,
                )
            )
        else:
            records.append(
                CandidateRecord(
                    raw_input=entry.raw_value,
                    normalized_phone=e164,
                    category="eligible",
                    status="Eligible (Not yet invited)",
                    reason="Registered active user; subject to their group-invite privacy settings",
                    user_id=user.id,
                    access_hash=user.access_hash,
                    username=username,
                    full_name=full_name,
                )
            )

    return records


def _prompt_user_selection(eligible: list[CandidateRecord]) -> list[CandidateRecord]:
    """Show eligible users and let the user select which ones to invite."""
    print("\n--- Eligible Users to Invite ---")
    print("Note: Telegram only reveals 'Who can add me to groups' privacy blocks when inviting.")
    for idx, rec in enumerate(eligible, start=1):
        uname = f" ({rec.username})" if rec.username else ""
        print(f"  {idx:>2}. {rec.normalized_phone} | {rec.full_name}{uname}")

    while True:
        raw_sel = input(
            "\nSelect users to invite ('all', numbers/ranges like '1,3,5-8', or 'none' to cancel): "
        )
        try:
            indices = parse_selection_input(raw_sel, len(eligible))
            break
        except ValueError as exc:
            print(f"Invalid input: {exc}")

    if not indices:
        return []

    selected = [eligible[i] for i in indices]
    selected_set = set(indices)
    for idx, rec in enumerate(eligible):
        if idx not in selected_set:
            rec.status = "Not selected"
            rec.reason = "Excluded by user selection"

    confirm = input(f"\nYou selected {len(selected)} user(s). Proceed with invitations? [y/N]: ").strip().lower()
    if confirm not in {"y", "yes"}:
        for rec in selected:
            rec.status = "Cancelled"
            rec.reason = "Cancelled before sending invites"
        return []

    return selected


async def _invite_single_user(client: TelegramClient, group_entity: Any, rec: CandidateRecord) -> None:
    """Invite one user to either a Supergroup (Channel) or Basic Group (Chat)."""
    assert rec.user_id is not None and rec.access_hash is not None
    input_user = InputUser(rec.user_id, rec.access_hash)
    if isinstance(group_entity, Channel):
        await client(InviteToChannelRequest(channel=group_entity, users=[input_user]))
    elif isinstance(group_entity, Chat):
        await client(AddChatUserRequest(chat_id=group_entity.id, user_id=input_user, fwd_limit=50))
    else:
        raise ValueError(f"Unsupported group entity type: {type(group_entity).__name__}")


async def _invite_selected_users(
    client: TelegramClient,
    group_entity: Any,
    selected: list[CandidateRecord],
) -> None:
    """Invite selected users one by one with comprehensive error and flood handling."""
    total = len(selected)
    for pos, rec in enumerate(selected, start=1):
        label = f"{rec.normalized_phone} ({rec.full_name})"
        print(f"[{pos}/{total}] Inviting {label}...", end=" ", flush=True)

        attempts = 0
        while attempts < 2:
            attempts += 1
            try:
                await _invite_single_user(client, group_entity, rec)
                rec.status = "Invited"
                rec.reason = "Successfully added to group"
                print("SUCCESS")
                break
            except UserPrivacyRestrictedError:
                rec.status = "Failed (Privacy restricted)"
                rec.reason = "User's Telegram privacy settings block group invitations"
                print("FAILED (privacy restricted)")
                break
            except UserNotMutualContactError:
                rec.status = "Failed (Mutual contact required)"
                rec.reason = "User only allows mutual contacts to add them"
                print("FAILED (not mutual contact)")
                break
            except UserChannelsTooMuchError:
                rec.status = "Failed (Too many groups)"
                rec.reason = "User has reached Telegram's maximum group/channel limit"
                print("FAILED (user in too many groups)")
                break
            except UserAlreadyParticipantError:
                rec.status = "Skipped (Already in group)"
                rec.reason = "User was already a member of this group"
                print("SKIPPED (already in group)")
                break
            except (InputUserDeactivatedError, UserIdInvalidError):
                rec.status = "Failed (Invalid/deactivated user)"
                rec.reason = "User account is deactivated or invalid"
                print("FAILED (invalid/deactivated)")
                break
            except (ChatAdminRequiredError, ChatWriteForbiddenError) as exc:
                rec.status = "Failed (Permission denied)"
                rec.reason = f"Your account lacks permission to add users to this group ({exc})"
                print("ABORTED (no permission to add members)")
                for rem in selected[pos:]:
                    rem.status = "Not attempted"
                    rem.reason = "Stopped because account lacks group add-member permission"
                return
            except UsersTooMuchError:
                rec.status = "Failed (Group full)"
                rec.reason = "Target group has reached Telegram's maximum member limit"
                print("ABORTED (group is full)")
                for rem in selected[pos:]:
                    rem.status = "Not attempted"
                    rem.reason = "Stopped because target group is full"
                return
            except PeerFloodError:
                rec.status = "Failed (PeerFloodError)"
                rec.reason = "Telegram spam/rate-limit protection triggered; stopped to protect account"
                print("ABORTED (PeerFloodError - rate limited by Telegram)")
                for rem in selected[pos:]:
                    rem.status = "Not attempted"
                    rem.reason = "Stopped after PeerFloodError to protect your account"
                return
            except FloodWaitError as exc:
                if exc.seconds <= MAX_AUTO_FLOOD_WAIT_SECONDS and attempts < 2:
                    print(f"FLOOD WAIT ({exc.seconds}s), sleeping...", end=" ", flush=True)
                    await asyncio.sleep(exc.seconds + 1)
                    continue
                rec.status = f"Failed (FloodWait {exc.seconds}s)"
                rec.reason = f"Telegram required waiting {exc.seconds} seconds"
                print(f"ABORTED (FloodWait {exc.seconds}s)")
                for rem in selected[pos:]:
                    rem.status = "Not attempted"
                    rem.reason = f"Stopped due to FloodWait ({exc.seconds}s)"
                return
            except Exception as exc:
                rec.status = "Failed (Unexpected error)"
                rec.reason = str(exc)
                print(f"FAILED ({exc})")
                break

        if pos < total:
            await asyncio.sleep(INVITE_DELAY_SECONDS)


def _write_reports(records: list[CandidateRecord], group_name: str) -> tuple[Path, Path, Path]:
    """Write detailed CSV, TXT, and PDF reports and return their paths."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = REPORTS_DIR / f"invite_report_{stamp}.csv"
    txt_path = REPORTS_DIR / f"invite_report_{stamp}.txt"
    pdf_path = REPORTS_DIR / f"invite_report_{stamp}.pdf"

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["raw_input", "normalized_phone", "category", "status", "user_id", "username", "full_name", "reason"]
        )
        for rec in records:
            writer.writerow(
                [
                    rec.raw_input,
                    rec.normalized_phone or "",
                    rec.category,
                    rec.status,
                    rec.user_id or "",
                    rec.username,
                    rec.full_name,
                    rec.reason,
                ]
            )

    invited = [r for r in records if r.status == "Invited"]
    failed = [r for r in records if r.status.startswith("Failed")]
    skipped = [r for r in records if not (r.status == "Invited" or r.status.startswith("Failed"))]

    lines = [
        f"Telegram Group Invite Report - {datetime.now().isoformat(timespec='seconds')}",
        f"Target Group: {group_name}",
        "=" * 60,
        f"Total entries processed : {len(records)}",
        f"Successfully invited    : {len(invited)}",
        f"Failed attempts         : {len(failed)}",
        f"Skipped / Not selected  : {len(skipped)}",
        "",
        "--- Successful Invitations ---",
    ]
    if invited:
        for r in invited:
            lines.append(f"  [OK] {r.normalized_phone} | {r.full_name} {r.username}".strip())
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("--- Failed Attempts ---")
    if failed:
        for r in failed:
            lines.append(
                f"  [FAIL] {r.normalized_phone or r.raw_input} | {r.full_name} -> {r.status}: {r.reason}"
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("--- Skipped / Other ---")
    if skipped:
        for r in skipped:
            lines.append(
                f"  [SKIP] {r.normalized_phone or r.raw_input} | {r.status}: {r.reason}"
            )
    else:
        lines.append("  (none)")

    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    pdf_rows = [
        PdfReportRow(
            employee_name=r.full_name or r.raw_input,
            department="",
            phone_number=r.normalized_phone or r.raw_input,
            username=r.username,
            category=r.category,
            status=r.status,
            reason=r.reason,
        )
        for r in records
    ]
    generate_invite_pdf(pdf_rows, pdf_path, group_name=group_name)
    return csv_path, txt_path, pdf_path


async def main() -> None:
    """Run the interactive phone lookup and group invitation workflow."""
    api_id, api_hash = _load_credentials()

    print("=== Telegram Group Invite Tool ===")
    file_input = input("Enter path to your phone numbers file (.xlsx, .csv, or .txt): ").strip().strip("'\"")
    region_input = input(
        "Default country code if numbers lack '+' (e.g. ET, US, GB — or press Enter if all start with '+'): "
    ).strip()

    valid_entries, invalid_entries = load_phone_numbers(file_input, default_region=region_input or None)
    print(
        f"\nLoaded {len(valid_entries) + len(invalid_entries)} row(s): "
        f"{len(valid_entries)} valid unique number(s), {len(invalid_entries)} invalid/duplicate(s)."
    )
    if not valid_entries:
        print("No valid phone numbers found to check. Exiting.")
        return

    client = TelegramClient(str(SESSION_PATH), api_id, api_hash)
    contacts_to_cleanup: dict[int, InputUser] = {}
    group_name = "(Not selected)"
    records: list[CandidateRecord] = []

    try:
        await _authenticate_client(client)
        group_entity = await _select_target_group(client)
        group_name = getattr(group_entity, "title", str(group_entity.id))

        print("\nRecording your current personal contacts so none are altered...")
        existing = await client(GetContactsRequest(hash=0))
        existing_contact_ids = {u.id for u in existing.users if isinstance(u, User)}
        existing_users_by_phone = {
            u.phone.lstrip("+"): u
            for u in existing.users
            if isinstance(u, User) and getattr(u, "phone", None)
        }

        print(f"Checking {len(valid_entries)} valid phone number(s) on Telegram (without saving permanently)...")
        resolved_by_e164 = await _resolve_phone_numbers(
            client=client,
            valid_entries=valid_entries,
            existing_contact_ids=existing_contact_ids,
            existing_users_by_phone=existing_users_by_phone,
            contacts_to_cleanup=contacts_to_cleanup,
        )

        member_ids = await _fetch_existing_member_ids(client, group_entity)
        records = _build_records(valid_entries, invalid_entries, resolved_by_e164, member_ids)

        eligible = [r for r in records if r.category == "eligible"]
        print("\n--- Lookup Summary ---")
        print(f"  Invalid / Duplicate : {sum(1 for r in records if r.category == 'invalid')}")
        print(f"  Not on Telegram     : {sum(1 for r in records if r.category == 'not_registered')}")
        print(f"  Deleted / Bots      : {sum(1 for r in records if r.category in {'deleted', 'bot'})}")
        print(f"  Already in group    : {sum(1 for r in records if r.category == 'already_in_group')}")
        print(f"  Eligible to invite  : {len(eligible)}")

        if eligible:
            selected = _prompt_user_selection(eligible)
            if selected:
                print(f"\nStarting invitations to '{group_name}'...")
                await _invite_selected_users(client, group_entity, selected)
        else:
            print("\nNo eligible users found to invite.")

    finally:
        if contacts_to_cleanup and client.is_connected():
            print("\nEnsuring all temporary contacts are removed...")
            await _cleanup_temporary_contacts(client, contacts_to_cleanup)
        await client.disconnect()

    if records:
        csv_path, txt_path, pdf_path = _write_reports(records, group_name)
        invited_count = sum(1 for r in records if r.status == "Invited")
        failed_count = sum(1 for r in records if r.status.startswith("Failed"))
        print("\n=== Final Report ===")
        print(f"Successfully invited : {invited_count}")
        print(f"Failed               : {failed_count}")
        print(f"CSV report saved to  : {csv_path}")
        print(f"Text report saved to : {txt_path}")
        print(f"PDF report saved to  : {pdf_path}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        sys.exit(130)
