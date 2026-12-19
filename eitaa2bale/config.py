"""Configuration loading.

Settings come from (in order of priority): environment variables, a JSON
config file (``config.json`` by default), and built-in defaults. Bot tokens
are secrets and must live in environment variables / GitHub Secrets, never in
``config.json``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional


@dataclass
class ChannelPair:
    eitaa: str
    bale: str
    # Optional second destination. Bale remains the primary destination so
    # existing config files and state records keep working unchanged.
    rubika: str = ""


@dataclass
class Settings:
    channels: List[ChannelPair] = field(default_factory=list)
    bale_token: str = ""
    bale_api_base: str = "https://tapi.bale.ai"
    rubika_token: str = ""
    rubika_api_base: str = "https://botapi.rubika.ir"
    eitaa_base: str = "https://eitaa.com"
    # How the Eitaa channel is read:
    #   "account" -> through a signed-in Eitaa account session (default)
    #   "page"    -> legacy public-page scraper (emergency fallback only)
    eitaa_source: str = "account"
    # Path to the session file written once by ``python -m eitaa2bale.account_login``
    eitaa_account_session: str = "eitaa_session.json"
    eitaa_account_profile: str = "eitaa2bale"
    state_path: str = "state/state.json"
    # "skip"  -> first run only remembers the newest post, sends nothing
    # "all"   -> first run sends every post currently visible on the page
    # "latest:N" -> first run sends the newest N posts
    initial_sync: str = "skip"
    max_upload_mb: float = 45.0
    max_pages: int = 6          # how many history pages (50 posts each) to scan when catching up
    max_attempts: int = 3       # retries across runs for a failed post
    dry_run: bool = False
    send_latest: Optional[int] = None  # manual override: send newest N posts now
    attach_source_link: bool = False   # add a "source" footer to every post
    # Two-way parity with Bale's editMessageText / editMessageCaption /
    # deleteMessage: an Eitaa post that was edited or deleted after it was
    # forwarded is updated/removed on Bale too.
    propagate_edits: bool = True
    propagate_deletes: bool = True
    # Mirror the source channel's active pinned post to configured destinations.
    propagate_pins: bool = True
    # How many posts below the last forwarded one are re-read on every run to
    # look for edits / deletions.
    edit_window: int = 20

    @property
    def max_upload_bytes(self) -> int:
        return int(self.max_upload_mb * 1024 * 1024)

    def validate(self) -> None:
        if not self.channels:
            raise ValueError("No channels configured (see config.json or CHANNELS env)")
        for pair in self.channels:
            if not pair.eitaa or not pair.bale:
                raise ValueError(f"Incomplete channel pair: {pair!r}")
        if not self.dry_run and not self.bale_token:
            raise ValueError("BALE_BOT_TOKEN is not set (add it as a GitHub secret / env var)")
        source = (self.eitaa_source or "account").strip().lower()
        if source not in ("account", "page"):
            raise ValueError(f"EITAA_SOURCE must be 'account' or 'page' (got {self.eitaa_source!r})")


def _parse_channels_env(value: str) -> List[ChannelPair]:
    pairs: List[ChannelPair] = []
    for chunk in value.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" in chunk:
            src, dst = chunk.split(":", 1)
        elif "=" in chunk:
            src, dst = chunk.split("=", 1)
        elif ">" in chunk:
            src, dst = chunk.split(">", 1)
        else:
            raise ValueError(f"CHANNELS entry must look like eitaa_user:@bale_channel (got {chunk!r})")
        destination = dst.strip()
        if "|" in destination:
            bale, rubika = destination.split("|", 1)
        else:
            bale, rubika = destination, ""
        pairs.append(ChannelPair(src.strip().lstrip("@"), bale.strip(), rubika.strip()))
    return pairs


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def load_settings(config_path: Optional[str] = None) -> Settings:
    path = Path(config_path or os.environ.get("CONFIG_PATH") or "config.json")
    raw = {}
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))

    channels = [
        ChannelPair(
            eitaa=str(item["eitaa"]).lstrip("@"),
            bale=str(item["bale"]),
            rubika=str(item.get("rubika") or "").strip(),
        )
        for item in raw.get("channels", [])
    ]
    if os.environ.get("CHANNELS"):
        channels = _parse_channels_env(os.environ["CHANNELS"])

    send_latest_raw = os.environ.get("SEND_LATEST")
    send_latest = int(send_latest_raw) if send_latest_raw not in (None, "") else raw.get("send_latest")

    return Settings(
        channels=channels,
        bale_token=os.environ.get("BALE_BOT_TOKEN", ""),
        bale_api_base=os.environ.get("BALE_API_BASE", raw.get("bale_api_base", "https://tapi.bale.ai")),
        rubika_token=os.environ.get("RUBIKA_BOT_TOKEN", ""),
        rubika_api_base=(os.environ.get("RUBIKA_API_BASE")
                         or raw.get("rubika_api_base")
                         or "https://botapi.rubika.ir"),
        eitaa_base=os.environ.get("EITAA_BASE", raw.get("eitaa_base", "https://eitaa.com")),
        eitaa_source=(os.environ.get("EITAA_SOURCE") or raw.get("eitaa_source") or "account"),
        eitaa_account_session=os.environ.get(
            "EITAA_ACCOUNT_SESSION",
            os.environ.get("EITAA_SESSION_FILE", raw.get("eitaa_account_session", "eitaa_session.json")),
        ),
        eitaa_account_profile=os.environ.get(
            "EITAA_ACCOUNT_PROFILE", raw.get("eitaa_account_profile", "eitaa2bale")
        ),
        state_path=os.environ.get("STATE_PATH", raw.get("state_path", "state/state.json")),
        initial_sync=os.environ.get("INITIAL_SYNC", raw.get("initial_sync", "skip")),
        max_upload_mb=float(os.environ.get("MAX_UPLOAD_MB", raw.get("max_upload_mb", 45))),
        max_pages=int(os.environ.get("MAX_PAGES", raw.get("max_pages", 6))),
        max_attempts=int(os.environ.get("MAX_ATTEMPTS", raw.get("max_attempts", 3))),
        dry_run=_env_bool("DRY_RUN", bool(raw.get("dry_run", False))),
        send_latest=send_latest,
        attach_source_link=_env_bool("ATTACH_SOURCE_LINK", bool(raw.get("attach_source_link", False))),
        propagate_edits=_env_bool("PROPAGATE_EDITS", bool(raw.get("propagate_edits", True))),
        propagate_deletes=_env_bool("PROPAGATE_DELETES", bool(raw.get("propagate_deletes", True))),
        propagate_pins=_env_bool("PROPAGATE_PINS", bool(raw.get("propagate_pins", True))),
        edit_window=int(os.environ.get("EDIT_WINDOW", raw.get("edit_window", 20))),
    )
