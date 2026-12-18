"""One-time OTP login that produces the Eitaa account session JSON.

Run this on your own computer (or via the ``Eitaa account login`` GitHub
Actions workflow) once.  It asks for a phone number, sends the Eitaa
verification code (in-app / SMS / call) and prints a single JSON value that
must be stored as the GitHub secret ``EITAA_SESSION_JSON``.

The session JSON is equivalent to being signed in to that Eitaa account:
anyone who has it can read and write as that account.  Use a dedicated /
spare phone number if possible, keep the secret private, and delete the
local session file afterwards.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict

# The account token and the generated device id are what eitaa-cli needs from
# a stored session; the phone number is informational only.
REQUIRED_KEYS = ("token",)

# Short-lived (phone_code_hash) hand-off between the request-code and sign-in
# runs.  Deliberately NOT a dotfile: actions/upload-artifact@v4 skips hidden
# files unless asked otherwise.
CHALLENGE_FILE = "eitaa_login_challenge.json"


class EitaaSessionMissing(RuntimeError):
    """No usable Eitaa account session (missing, malformed, or without token)."""


def _generate_imei() -> str:
    """A device id in eitaa-cli's ``<16 chars>__web`` format."""
    import secrets
    import string

    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(16)) + "__web"


def clean_eitaa_env() -> None:
    """Drop empty ``EITAA_*`` variables before eitaa-cli reads them.

    eitaa-cli parses some settings from the environment and rejects an empty
    string (``EITAA_HTTP2 must be true or false``), which is exactly what a
    GitHub Actions expression produces when an optional Variable is not set.
    """
    if not hasattr(os, "environ"):
        return
    for key in list(os.environ):
        if key.startswith("EITAA_") and not os.environ[key].strip():
            os.environ.pop(key, None)


def _settings(profile_name: str, session_file: str, http2: str | None = None):
    """EitaaSettings with a Path session file (eitaa-cli expects a Path)."""
    from pathlib import Path as _Path

    clean_eitaa_env()
    from eitaa_cli.config import EitaaSettings

    settings = EitaaSettings(profile=profile_name, session_file=_Path(session_file).expanduser())
    if http2 is not None and http2 != "":
        settings.http2 = http2.strip().lower() not in ("0", "false", "no", "off")
    return settings


def normalize_session_document(raw: Dict[str, Any], profile: str) -> Dict[str, Any]:
    """Turn flat or profiles-shaped session data into eitaa-cli's document.

    The login helper prints a flat object (``token``, ``imei``, ...); a local
    ``eitaa_session.json`` written by eitaa-cli itself is
    ``{"active_profile": ..., "profiles": {name: {...}}}``.  Both are accepted.
    """
    profiles = raw.get("profiles")
    source: Dict[str, Any]
    if isinstance(profiles, dict) and profiles:
        active = raw.get("active_profile")
        chosen = profiles.get(active) if isinstance(active, str) else None
        if not isinstance(chosen, dict):
            chosen = next((item for item in profiles.values() if isinstance(item, dict)), None)
        if not isinstance(chosen, dict):
            raise EitaaSessionMissing("session data has no usable profile")
        source = dict(chosen)
    else:
        source = dict(raw)

    user = source.get("user")
    entry: Dict[str, Any] = {
        "phone_number": str(source.get("phone_number") or ""),
        "token": str(source.get("token") or ""),
        "imei": str(source.get("imei") or ""),
        "user": user if isinstance(user, dict) else None,
    }
    if not entry["token"]:
        raise EitaaSessionMissing("the Eitaa session has no account token (run the login again)")
    if not entry["imei"]:
        entry["imei"] = _generate_imei()
    return {"active_profile": profile, "profiles": {profile: entry}}


def _fail(message: str, code: int = 2, hint: str = "") -> int:
    print(f"❌ {message}", file=sys.stderr)
    # GitHub Actions turns "::error::" lines into job annotations, which stay
    # readable even when the raw log is not downloadable.
    flat = " ".join(str(message).split())
    print(f"::error title=Eitaa login::{flat}")
    if hint:
        flat_hint = " ".join(str(hint).split())
        print(f"❌ راهنما: {flat_hint}", file=sys.stderr)
        print(f"::error title=Eitaa login — راهنمای رفع مشکل::{flat_hint}")
    return code


def _annotate_exception(exc: BaseException) -> None:
    """Emit the exception chain as one-line GitHub annotations."""
    parts = []
    seen = []
    current: BaseException | None = exc
    while current is not None and len(seen) < 5:
        seen.append(current)
        text = " ".join(f"{type(current).__name__}: {current}".split())
        extra = getattr(current, "to_dict", None)
        if callable(extra):
            try:
                text += " | " + " ".join(str(extra()).split())
            except Exception:
                pass
        parts.append(text)
        current = current.__cause__ or current.__context__
    for part in parts:
        print(f"::error title=Eitaa login error::{part}")


_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_phone_input(raw: str) -> str:
    """Normalize an Eitaa phone number to digits (e.g. ``989121234567``).

    Accepts Persian/Arabic digits, spaces, dashes and ``+``/``00`` prefixes.
    Non-Iranian numbers are passed through unchanged, because Eitaa accepts
    other country codes too.
    """
    text = (raw or "").translate(_DIGITS)
    text = "".join(ch for ch in text if ch.isdigit() or ch == "+")
    if text.startswith("+"):
        text = text[1:]
    if text.startswith("00"):
        text = text[2:]
    if not text:
        raise ValueError("شمارهٔ ایتا خالی است")
    if len(text) == 11 and text.startswith("0"):
        text = "98" + text[1:]
    elif len(text) == 10 and text.startswith("9"):
        text = "98" + text
    if not 8 <= len(text) <= 15:
        raise ValueError(
            f"شمارهٔ ایتا معتبر نیست: {raw!r} — با فرمت 989121234567 یا 09121234567 وارد کنید"
        )
    return text


def normalize_otp_code(raw: str) -> str:
    """Normalize a verification code the user typed (Persian digits, spaces)."""
    text = (raw or "").translate(_DIGITS)
    text = "".join(ch for ch in text if ch.isdigit())
    if not text:
        raise ValueError("کد تأیید خالی یا نامعتبر است (فقط ارقام)")
    return text


def _flatten_profiles(document: Dict[str, Any]) -> Dict[str, Any]:
    """Turn ``{"profiles": {name: {...}}}`` into the flat session we store."""
    profiles = document.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        return {}
    active = document.get("active_profile")
    chosen = profiles.get(active) if isinstance(active, str) else None
    if chosen is None:
        chosen = next(iter(profiles.values()))
    if isinstance(chosen, dict):
        return dict(chosen)
    return {}


def _session_from_profile(profile: Any) -> Dict[str, Any]:
    payload = {
        "token": getattr(profile, "token", "") or "",
        "imei": getattr(profile, "imei", "") or "",
        "phone_number": getattr(profile, "phone_number", "") or "",
    }
    user = getattr(profile, "user", None)
    if isinstance(user, dict):
        payload["user"] = {
            key: user.get(key)
            for key in ("id", "username", "first_name", "last_name")
            if user.get(key) is not None
        }
    return payload


async def _login_async(phone_number: str, profile_name: str, session_file: str,
                       first_name: str, last_name: str) -> Dict[str, Any]:
    try:
        from eitaa_cli import EitaaClient
        from eitaa_cli.models import OtpCodeSettings
    except ImportError as exc:  # pragma: no cover - dependency hint
        raise RuntimeError(
            "The 'eitaa-cli' library is not installed. Install it with: "
            "python -m pip install 'eitaa-cli @ git+https://github.com/MokhtariF1/eitaa-cli.git@685a71e12d78cf58cb18074e08aad4c8e06981a0'"
        ) from exc

    settings = _settings(profile_name, session_file, os.environ.get("EITAA_HTTP2"))
    endpoint = (os.environ.get("EITAA_ENDPOINT") or "").strip()
    if endpoint:
        settings.endpoint = endpoint
    client = await EitaaClient.create(settings, require_auth=False)
    async with client:
        challenge = await client.auth.request_code(
            phone_number, settings=OtpCodeSettings(allow_app_hash=True)
        )
        print(
            f"📨 کد تأیید از طرف ایتا فرستاده شد (روش: {challenge.delivery.value}؛ "
            f"روش جایگزین: {challenge.next_delivery.value if challenge.next_delivery else '-'}).",
            file=sys.stderr,
        )
        code = os.environ.get("EITAA_OTP_CODE", "").strip()
        if not code:
            code = input("🔑 کد تأیید ایتا را وارد کنید: ").strip()
        result = await client.auth.sign_in(
            phone_number,
            challenge.phone_code_hash,
            code,
            profile_name=profile_name,
        )
        if (
            isinstance(result, dict)
            and result.get("_") == "auth.authorizationSignUpRequired"
        ):
            first = first_name.strip() or input("نام (برای ساخت حساب ایتا): ").strip()
            result = await client.auth.sign_up(
                phone_number,
                challenge.phone_code_hash,
                code,
                first,
                last_name.strip(),
                profile_name=profile_name,
            )
    return _session_from_profile(client.profile)


def run_login(phone_number: str, *, profile: str = "eitaa2bale",
              session_file: str = "eitaa_session.json",
              first_name: str = "", last_name: str = "") -> Dict[str, Any]:
    """Perform the OTP login and return the normalized session dictionary."""
    if not session_file:
        session_file = os.path.join(os.getcwd(), "eitaa_session.json")
    session = asyncio.run(
        _login_async(phone_number, profile, session_file, first_name, last_name)
    )
    token = str(session.get("token") or "")
    imei = str(session.get("imei") or "")
    if not token or not imei:
        raise RuntimeError(
            "login did not return a token; the Eitaa server may require a "
            "two-step password (not supported) or rejected the code"
        )
    return {
        "token": token,
        "imei": imei,
        "phone_number": str(session.get("phone_number") or phone_number),
        "user": session.get("user"),
        "profile": profile,
    }


def _seed_profile_imei(session_file: str, profile_name: str, phone_number: str = "",
                       imei: str = "") -> str:
    """Give the stored profile a stable device id (imei) and return it.

    eitaa-cli generates a random imei for a brand-new profile.  The OTP
    challenge is issued to the device that asked for the code, so the sign-in
    run (a fresh workspace, new random imei) must present the SAME imei that
    requested the code; otherwise Eitaa rejects the code with
    PHONE_CODE_INVALID even when the digits are right.
    """
    from pathlib import Path as _Path

    path = _Path(session_file).expanduser()
    document: Dict[str, Any] = {"active_profile": profile_name, "profiles": {}}
    if path.exists() and path.stat().st_size > 0:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("profiles"), dict):
                document = loaded
        except (OSError, ValueError):
            pass
    profiles = document.setdefault("profiles", {})
    entry = profiles.get(profile_name)
    if not isinstance(entry, dict):
        entry = {}
    updated = dict(entry)
    existing = str(entry.get("imei") or "")
    chosen = imei or existing or _generate_imei()
    updated["imei"] = chosen
    updated.setdefault("phone_number", "")
    updated.setdefault("token", "")
    updated.setdefault("user", None)
    if phone_number and not updated.get("phone_number"):
        updated["phone_number"] = phone_number
    if updated == entry and document.get("active_profile") == profile_name:
        return chosen
    profiles[profile_name] = updated
    document["active_profile"] = profile_name
    try:
        write_session_json(document, str(path))
    except OSError as exc:  # pragma: no cover - read-only filesystem
        print(f"⚠️ could not store the device id: {exc}", file=sys.stderr)
    return chosen


async def _request_code_async(phone_number: str, profile_name: str, session_file: str) -> Dict[str, str]:
    from eitaa_cli import EitaaClient
    from eitaa_cli.models import OtpCodeSettings

    phone_number = normalize_phone_input(phone_number)
    settings = _settings(profile_name, session_file, os.environ.get("EITAA_HTTP2"))
    endpoint = (os.environ.get("EITAA_ENDPOINT") or "").strip()
    if endpoint:
        settings.endpoint = endpoint
    imei = _seed_profile_imei(session_file, profile_name, phone_number)
    client = await EitaaClient.create(settings, require_auth=False)
    async with client:
        imei = client.profile.imei or imei
        challenge = await client.auth.request_code(
            phone_number, settings=OtpCodeSettings(allow_app_hash=True)
        )
    return {
        "phone_number": challenge.phone_number,
        "phone_code_hash": challenge.phone_code_hash,
        "delivery": challenge.delivery.value,
        "next_delivery": challenge.next_delivery.value if challenge.next_delivery else "",
        "timeout_seconds": str(challenge.timeout_seconds or ""),
        "code_length": str(challenge.code_length or ""),
        "imei": imei,
    }


async def _sign_in_async(phone_number: str, phone_code_hash: str, code: str,
                         profile_name: str, session_file: str,
                         first_name: str = "", last_name: str = "",
                         imei: str = "") -> Dict[str, Any]:
    from eitaa_cli import EitaaClient

    phone_number = normalize_phone_input(phone_number)
    settings = _settings(profile_name, session_file, os.environ.get("EITAA_HTTP2"))
    endpoint = (os.environ.get("EITAA_ENDPOINT") or "").strip()
    if endpoint:
        settings.endpoint = endpoint
    # Same device id as the request-code run (the challenge is bound to it).
    _seed_profile_imei(session_file, profile_name, phone_number, imei=imei)
    client = await EitaaClient.create(settings, require_auth=False)
    async with client:
        result = await client.auth.sign_in(
            phone_number, phone_code_hash, code, profile_name=profile_name
        )
        if isinstance(result, dict) and result.get("_") == "auth.authorizationSignUpRequired":
            result = await client.auth.sign_up(
                phone_number, phone_code_hash, code, first_name or "Eitaa",
                last_name, profile_name=profile_name,
            )
    session = _session_from_profile(client.profile)
    token = str(session.get("token") or "")
    if not token:
        raise RuntimeError("Eitaa did not return an account token for this code")
    return {
        "token": token,
        "imei": str(session.get("imei") or ""),
        "phone_number": str(session.get("phone_number") or phone_number),
        "user": session.get("user"),
        "profile": profile_name,
    }


def request_code(phone_number: str, *, profile: str = "eitaa2bale",
                 session_file: str = "eitaa_session.json") -> Dict[str, str]:
    """Step 1 of a non-interactive login: ask Eitaa to send the OTP."""
    return asyncio.run(_request_code_async(phone_number, profile, session_file))


def sign_in(phone_number: str, phone_code_hash: str, code: str, *,
            profile: str = "eitaa2bale", session_file: str = "eitaa_session.json",
            first_name: str = "", last_name: str = "", imei: str = "") -> Dict[str, Any]:
    """Step 2 of a non-interactive login: exchange the OTP for the session."""
    return asyncio.run(
        _sign_in_async(phone_number, phone_code_hash, code, profile, session_file,
                       first_name, last_name, imei)
    )


def interactive_login() -> int:
    """CLI entry: read the phone number, log in, print the JSON to copy."""
    phone = (
        os.environ.get("EITAA_PHONE")
        or os.environ.get("EITAA_PHONE_NUMBER")
        or ""
    ).strip()
    if not phone:
        phone = input("📞 شمارهٔ ایتا (مثال: ۰۹۱۲۱۲۳۴۵۶۷ یا +989121234567): ").strip()
    if not phone:
        return _fail("شماره‌ای وارد نشد.")
    profile = os.environ.get("EITAA_ACCOUNT_PROFILE", "eitaa2bale").strip() or "eitaa2bale"
    session_file = os.environ.get("EITAA_ACCOUNT_SESSION", "eitaa_session.json")
    first_name = os.environ.get("EITAA_FIRST_NAME", "")
    last_name = os.environ.get("EITAA_LAST_NAME", "")
    try:
        session = run_login(
            phone, profile=profile, session_file=session_file,
            first_name=first_name, last_name=last_name,
        )
    except Exception as exc:
        return _fail(f"ورود به ایتا ناموفق بود: {exc}")
    try:
        write_session_json(session, session_file)
    except OSError as exc:
        print(f"⚠️ could not write {session_file}: {exc}", file=sys.stderr)
    print("✅ ورود موفق بود. این JSON را کامل کپی کنید و به‌عنوان Secret گیت‌هاب با نام")
    print("   EITAA_SESSION_JSON ذخیره کنید (این مقدار مثل رمز عبور حساب ایتاست):")
    print()
    print(json.dumps(session, ensure_ascii=True))
    print()
    print("⚠️ فایل سشن محلی را بعد از کپی پاک کنید: " + str(session_file))
    return 0


def write_session_json(session: Dict[str, Any], path: str) -> None:
    """Write the normalized session where the account reader can pick it up."""
    import os as _os
    from pathlib import Path as _Path

    target = _Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = _os.open(str(target), _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
    with _os.fdopen(handle, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(session, ensure_ascii=True))
    _os.chmod(target, 0o600)


def session_from_env_or_file(session_file: str, profile: str = "eitaa2bale") -> Dict[str, Any]:
    """Load the stored session (file first, then EITAA_SESSION_JSON).

    Accepts both the flat format printed by :func:`interactive_login` and the
    full ``{"profiles": {name: {...}}}`` document written by eitaa-cli.
    """
    from pathlib import Path

    path = Path(session_file).expanduser()
    raw: Dict[str, Any] = {}
    if path.exists() and path.stat().st_size > 0:
        raw = json.loads(path.read_text(encoding="utf-8"))
    elif (os.environ.get("EITAA_SESSION_JSON") or "").strip():
        raw = json.loads(os.environ["EITAA_SESSION_JSON"])
    if not isinstance(raw, dict):
        raise RuntimeError("session data must be a JSON object")
    if isinstance(raw.get("profiles"), dict):
        flat = _flatten_profiles(raw)
    else:
        flat = dict(raw)
    normalized = normalize_session_document(flat, profile)
    return normalized["profiles"][profile]


def _cli_request_code(args: list[str]) -> int:
    if not args:
        return _fail("usage: account_login request-code PHONE")
    profile = os.environ.get("EITAA_ACCOUNT_PROFILE", "eitaa2bale").strip() or "eitaa2bale"
    try:
        challenge = request_code(args[0], profile=profile,
                                 session_file=os.environ.get("EITAA_ACCOUNT_SESSION", "eitaa_session.json"))
    except Exception as exc:
        import traceback
        traceback.print_exc()
        _annotate_exception(exc)
        return _fail(f"درخواست کد تأیید ناموفق بود: {exc}")
    print("📨 کد تأیید از طرف ایتا فرستاده شد.")
    print("   روش ارسال (delivery): " + challenge["delivery"])
    print("   روش جایگزین (next_delivery): " + (challenge["next_delivery"] or "-"))
    print("   زمان مجاز (timeout_seconds): " + (challenge["timeout_seconds"] or "-"))
    # Keep the short-lived challenge for the sign-in dispatch (the workflow
    # stores it as a temporary artifact).  The code hash is NOT printed: the
    # README flow asks only for the phone number and the OTP code, and a second
    # "request-code" run automatically produces a fresh, valid hash.
    if challenge.get("code_length"):
        print("   تعداد ارقام کد (code_length): " + challenge["code_length"])
    try:
        write_session_json(
            {"phone_code_hash": challenge["phone_code_hash"],
             "phone_number": challenge["phone_number"],
             "imei": challenge.get("imei", ""),
             "code_length": challenge.get("code_length", ""),
             "epoch": int(time.time()),
             "created_at": datetime.now(timezone.utc).isoformat()},
            CHALLENGE_FILE,
        )
    except OSError as exc:
        print(f"⚠️ could not save the login challenge file: {exc}", file=sys.stderr)
    print("ℹ️ حالا کد تأییدی که برایتان آمد را در مرحلهٔ بعد (step=sign-in) وارد کنید.")
    return 0


def _otp_hint(exc: BaseException) -> str:
    """A concrete next step for the common Eitaa OTP failures."""
    text = " ".join(str(exc).split()).upper()
    if "PHONE_CODE_EXPIRED" in text or "CODE_EXPIRED" in text:
        return ("کد تأیید منقضی شده است. مرحلهٔ request-code را تکرار کنید و بعد "
                "sign-in را سریع (کمتر از ۲ دقیقه) با کد تازه اجرا کنید.")
    if "PHONE_CODE_INVALID" in text or "CODE_INVALID" in text or "PHONE_CODE_EMPTY" in text:
        return ("کد واردشده پذیرفته نشد. کد ایتا فقط برای «آخرین» درخواست کد "
                "معتبر است و با هر request-code تازه، کدهای قبلی باطل می‌شوند. "
                "یعنی: اول request-code را اجرا کنید و صبر کنید کاملاً سبز شود؛ "
                "بعد کدی که «بعد از آن» در اپ/پیامک ایتا آمده را در sign-in بگذارید. "
                "اگر این کار را کردید و باز خطا داد، یک بار دیگر request-code و "
                "سریعاً sign-in را با کد تازه تکرار کنید.")
    if "PHONE_CODE_HASH" in text or "INVALID_CHALLENGE" in text:
        return ("شناسهٔ کد (phone_code_hash) با این کد هم‌خوان نیست. مرحلهٔ "
                "request-code را تکرار کنید و بلافاصله sign-in را اجرا کنید.")
    if "FLOOD" in text or "RATE" in text:
        return "ایتا موقتاً درخواست‌ها را محدود کرده است؛ چند دقیقه صبر کنید و دوباره تلاش کنید."
    return ""


def _cli_sign_in(args: list[str]) -> int:
    if len(args) < 2:
        return _fail("usage: account_login sign-in PHONE [PHONE_CODE_HASH] CODE [FIRST_NAME]")
    phone = args[0]
    # Accept both orders: "PHONE HASH CODE" and the workflow's "PHONE '' CODE".
    if len(args) >= 3:
        code_hash, code = args[1], args[2]
        first_name = args[3] if len(args) > 3 else os.environ.get("EITAA_FIRST_NAME", "")
    else:
        code_hash, code = "", args[1]
        first_name = os.environ.get("EITAA_FIRST_NAME", "")
    if not code:
        return _fail("کد تأیید (otp_code) خالی است.")
    try:
        code = normalize_otp_code(code)
    except ValueError as exc:
        return _fail(str(exc))
    # Only the digit count is logged: enough to spot a truncated paste without
    # ever printing the code itself.
    print(f"ℹ️ کد تأیید دریافت شد ({len(code)} رقم).")
    profile = os.environ.get("EITAA_ACCOUNT_PROFILE", "eitaa2bale").strip() or "eitaa2bale"
    session_file = os.environ.get("EITAA_ACCOUNT_SESSION", "eitaa_session.json")
    imei = (os.environ.get("EITAA_IMEI") or "").strip()
    expected_length = (os.environ.get("EITAA_CODE_LENGTH") or "").strip()
    if not imei:
        try:
            with open(CHALLENGE_FILE, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            imei = str(saved.get("imei") or "")
            if not expected_length:
                expected_length = str(saved.get("code_length") or "")
        except (OSError, ValueError):
            imei = ""
    if expected_length.isdigit() and int(expected_length) != len(code):
        print(
            "::warning title=Eitaa login::طول کد واردشده (" + str(len(code)) +
            " رقم) با کدی که ایتا اعلام کرده (" + expected_length +
            " رقم) فرق دارد؛ کد را از آخرین پیام ایتا دوباره کپی کنید."
        )
    try:
        if not code_hash:
            # No stored challenge: ask Eitaa for a fresh code.  The user must
            # then run sign-in again with the NEW code that arrives.
            challenge = request_code(phone, profile=profile, session_file=session_file)
            try:
                write_session_json(
                    {"phone_code_hash": challenge["phone_code_hash"],
                     "phone_number": challenge["phone_number"],
                     "imei": challenge.get("imei", ""),
                     "code_length": challenge.get("code_length", ""),
                     "epoch": int(time.time()),
                     "created_at": datetime.now(timezone.utc).isoformat()},
                    CHALLENGE_FILE,
                )
            except OSError:
                pass
            return _fail(
                "برای این شماره یک کد تازه فرستاده شد (" + challenge["delivery"] + "). "
                "لطفاً همین مرحله (step=sign-in) را دوباره با کد جدیدی که دریافت کردید اجرا کنید.",
                code=3,
            )
        session = sign_in(phone, code_hash, code, profile=profile,
                          session_file=session_file, first_name=first_name,
                          imei=imei)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        _annotate_exception(exc)
        return _fail(f"ورود به ایتا ناموفق بود: {exc}", hint=_otp_hint(exc))
    session_file = os.environ.get("EITAA_ACCOUNT_SESSION", "eitaa_session.json")
    keep_local = (os.environ.get("EITAA_KEEP_SESSION_FILE") or "").strip().lower() in ("1", "true", "yes", "on")
    if keep_local:
        try:
            write_session_json(session, session_file)
        except OSError as exc:
            print(f"⚠️ could not write the local session file ({exc}); continuing.", file=sys.stderr)
    # NOTE: the JSON is intentionally NOT passed through ::add-mask:: — the user
    # has to copy it out of the log.  The workflow stores it as a temporary
    # 1-day artifact as well and deletes that artifact after the secret is set.
    serialized = json.dumps(session, ensure_ascii=True)
    print("--- EITAA_SESSION_JSON START ---")
    print(serialized)
    print("--- EITAA_SESSION_JSON END ---")
    print("✅ ورود موفق بود. کل خط JSON بالا را کپی کنید و در Secret با نام")
    print("   EITAA_SESSION_JSON بگذارید؛ بعد از آن این اجرای Actions را پاک کنید.")
    return 0


async def _ping_async(session_file: str, profile_name: str) -> Dict[str, Any]:
    """Reach the Eitaa API without OTP: which endpoint answers help.getConfig?"""
    from eitaa_cli import EitaaClient, __version__ as cli_version
    from eitaa_cli.config import CLIENT_ENDPOINTS

    settings = _settings(profile_name, session_file, os.environ.get("EITAA_HTTP2"))
    client = await EitaaClient.create(settings, require_auth=False)
    result: Dict[str, Any] = {"eitaa_cli_version": cli_version,
                              "http2": settings.http2,
                              "endpoints_tried": len(CLIENT_ENDPOINTS)}
    async with client:
        config = await client.invoke("help.getConfig", {}, token="")
    result["ok"] = True
    result["config_keys"] = sorted(config.keys()) if isinstance(config, dict) else str(type(config))
    return result


def _cli_ping(args: list[str]) -> int:
    profile = os.environ.get("EITAA_ACCOUNT_PROFILE", "eitaa2bale").strip() or "eitaa2bale"
    session_file = os.environ.get("EITAA_ACCOUNT_SESSION", "eitaa_session.json")
    print(f"python: {sys.version.split()[0]}")
    try:
        result = asyncio.run(_ping_async(session_file, profile))
    except Exception as exc:
        import traceback
        traceback.print_exc()
        _annotate_exception(exc)
        return _fail(f"اتصال به سرور ایتا برقرار نشد: {exc}")
    print("::notice title=Eitaa ping::" + " ".join(json.dumps(result, ensure_ascii=False).split()))
    print("✅ اتصال به سرور ایتا برقرار است: " + json.dumps(result, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "request-code":
        return _cli_request_code(args[1:])
    if args and args[0] == "sign-in":
        return _cli_sign_in(args[1:])
    if args and args[0] == "ping":
        return _cli_ping(args[1:])
    return interactive_login()


if __name__ == "__main__":
    raise SystemExit(main())
