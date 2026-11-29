"""Bootstrap CLI to create an UrgentHelp admin user idempotently.

Usage:
    cd backend && uv run python -m scripts.create_admin \
        --phone 08012345678 \
        --full-name "UrgentHelp Admin" \
        --email admin@urgenthelp.com \
        --password "StrongAdminPassword123!"
"""

import argparse
import asyncio
import getpass
import sys
from datetime import UTC, datetime

import structlog
from app.core.logging import configure_logging
from app.core.security import hash_password
from app.core.validators import normalize_nigerian_phone
from app.db.session import AsyncSessionLocal, close_db
from app.modules.users.model import User
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)


async def create_admin_user(
    *,
    session: AsyncSession,
    phone: str,
    full_name: str,
    password: str,
    email: str | None = None,
) -> tuple[User, bool]:
    """Create an admin account if the phone number is not already registered.

    Returns ``(user, created)`` where ``created`` is ``False`` when an existing
    account with the normalized phone number is found.
    """
    normalized_phone = normalize_nigerian_phone(phone)
    cleaned_name = full_name.strip()
    if len(cleaned_name) < 2:
        raise ValueError("full_name must be at least 2 characters.")
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters.")

    normalized_email = email.strip().lower() if email and email.strip() else None

    existing_phone_res = await session.execute(select(User).where(User.phone == normalized_phone))
    existing_user = existing_phone_res.scalar_one_or_none()
    if existing_user is not None:
        logger.info(
            "admin_bootstrap_skipped_existing",
            user_id=str(existing_user.id),
            role=existing_user.role,
        )
        return existing_user, False

    if normalized_email is not None:
        existing_email_res = await session.execute(
            select(User).where(func.lower(User.email) == normalized_email)
        )
        if existing_email_res.scalar_one_or_none() is not None:
            raise ValueError(f"Email address '{normalized_email}' is already registered.")

    now = datetime.now(UTC)
    admin = User(
        phone=normalized_phone,
        email=normalized_email,
        email_verified_at=now if normalized_email is not None else None,
        full_name=cleaned_name,
        hashed_password=hash_password(password),
        role="admin",
        is_active=True,
        is_id_verified=True,
        is_phone_verified=True,
        phone_verified_at=now,
    )
    session.add(admin)
    await session.commit()
    await session.refresh(admin)

    logger.info(
        "admin_bootstrap_created",
        user_id=str(admin.id),
        phone_last4=normalized_phone[-4:],
        has_email=normalized_email is not None,
    )
    return admin, True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bootstrap an UrgentHelp admin account.")
    parser.add_argument("--phone", required=True, help="Nigerian phone number (e.g. 08012345678)")
    parser.add_argument("--full-name", required=True, help="Admin full name")
    parser.add_argument("--email", default=None, help="Optional admin email address")
    parser.add_argument(
        "--password",
        default=None,
        help="Admin password (min 8 chars). Prompts interactively if omitted.",
    )
    return parser


async def _run_cli(args: argparse.Namespace) -> int:
    password: str = (
        args.password if args.password is not None else getpass.getpass("Admin password: ")
    )
    async with AsyncSessionLocal() as session:
        user, created = await create_admin_user(
            session=session,
            phone=str(args.phone),
            full_name=str(args.full_name),
            password=password,
            email=str(args.email) if args.email is not None else None,
        )

    await close_db()
    if created:
        sys.stdout.write(f"Created admin user {user.id} ({user.phone}).\n")
    else:
        sys.stdout.write(
            f"Admin bootstrap skipped: user {user.id} ({user.phone}, role={user.role}) "
            "already exists.\n"
        )
    return 0


def main() -> int:
    configure_logging()
    parser = _build_parser()
    args = parser.parse_args()
    try:
        return asyncio.run(_run_cli(args))
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
