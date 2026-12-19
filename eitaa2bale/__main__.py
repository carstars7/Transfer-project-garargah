"""Command line entry point.

Usage (via the wrapper script at the repo root)::

    python -m eitaa2bale --config config.json           # sync once (cron)
    python -m eitaa2bale --test-bale                     # check the Bale token
    python -m eitaa2bale --test-rubika                   # check the Rubika token
    python -m eitaa2bale --test-eitaa                    # read & list Eitaa posts (account)
    python -m eitaa2bale --account-login                 # one-time OTP login → session JSON
    python -m eitaa2bale --preview                       # show what would be sent
    python -m eitaa2bale --send-latest 1                  # forward the newest post now
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import List

from .bale import BaleClient, BaleError
from .config import load_settings
from .eitaa import build_eitaa_client
from .rubika import RubikaClient, RubikaError
from .state import State
from .sync import Syncer, format_post_text


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )


def cmd_account_login() -> int:
    from .account_login import interactive_login
    return interactive_login()


def cmd_test_bale(settings) -> int:
    if not settings.bale_token:
        print("❌ BALE_BOT_TOKEN is not set.")
        return 2
    client = BaleClient(settings.bale_token, api_base=settings.bale_api_base)
    try:
        me = client.get_me()
    except BaleError as exc:
        print(f"❌ Bale token check failed: {exc}")
        return 1
    print(f"✅ Bale bot is reachable: @{me.get('username')} (id {me.get('id')})")
    return 0


def cmd_test_rubika(settings) -> int:
    if not settings.rubika_token:
        print("❌ RUBIKA_BOT_TOKEN is not set.")
        return 2
    client = RubikaClient(settings.rubika_token, api_base=settings.rubika_api_base)
    try:
        me = client.get_me()
    except RubikaError as exc:
        print(f"❌ Rubika token check failed: {exc}")
        return 1
    print(f"✅ Rubika bot is reachable: {me.get('username') or me.get('bot_id') or me.get('bot_title')}")
    return 0


def cmd_test_eitaa(settings) -> int:
    client = build_eitaa_client(settings)
    rc = 0
    try:
        print(f"reader: {type(client).__name__} (source={settings.eitaa_source})")
        for pair in settings.channels:
            try:
                posts = client.fetch_latest(pair.eitaa, limit_pages=1)
            except Exception as exc:
                print(f"❌ [{pair.eitaa}] {exc}")
                rc = 1
                continue
            print(f"✅ [{pair.eitaa}] {len(posts)} post(s) found:")
            for post in posts[-5:]:
                media = ",".join(m.kind for m in post.media) or "-"
                one_line = (post.text or "").replace("\n", " ")[:60]
                print(f"   #{post.id:<6} [{post.published_at}] media={media:<12} {one_line}")
    finally:
        _close_quietly(client)
    return rc


def cmd_preview(settings) -> int:
    client = build_eitaa_client(settings)
    try:
        for pair in settings.channels:
            posts = client.fetch_latest(pair.eitaa, limit_pages=1)
            destinations = [f"Bale {pair.bale}"]
            if pair.rubika:
                destinations.append(f"Rubika {pair.rubika}")
            print(f"=== {pair.eitaa} → {' + '.join(destinations)} ({len(posts)} posts) ===")
            for post in posts[-5:]:
                text = format_post_text(post, settings)
                print(f"\n--- post #{post.id} ({post.published_at}) ---")
                print(text[:800] or "(no text)")
                for item in post.media:
                    print(f"  • media: {item.kind} downloadable={item.downloadable} title={item.title!r}")
                if post.unsupported:
                    print(f"  ! unsupported: {post.unsupported}")
    finally:
        _close_quietly(client)
    return 0


def _close_quietly(client) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eitaa2bale", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=None, help="path to config.json")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--test-bale", action="store_true", help="verify the Bale bot token")
    parser.add_argument("--test-rubika", action="store_true", help="verify the Rubika bot token")
    parser.add_argument("--test-eitaa", action="store_true", help="read the Eitaa channel (with the account) and list posts")
    parser.add_argument("--preview", action="store_true", help="print posts that would be sent")
    parser.add_argument("--send-latest", type=int, default=None, metavar="N",
                        help="send the newest N posts right now (keeps state consistent)")
    parser.add_argument("--dry-run", action="store_true", help="do everything except sending to destinations")
    parser.add_argument("--reset-state", action="store_true", help="delete the saved state first")
    parser.add_argument("--account-login", action="store_true",
                        help="sign in to an Eitaa account once (OTP) and print the session JSON")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    log = logging.getLogger("eitaa2bale")

    if args.account_login:
        return cmd_account_login()

    try:
        settings = load_settings(args.config)
    except Exception as exc:
        log.error("Configuration error: %s", exc)
        return 2

    if args.reset_state:
        import os
        if os.path.exists(settings.state_path):
            os.remove(settings.state_path)
            log.info("State file %s removed.", settings.state_path)

    if args.test_bale:
        return cmd_test_bale(settings)
    if args.test_rubika:
        return cmd_test_rubika(settings)
    if args.test_eitaa:
        return cmd_test_eitaa(settings)
    if args.preview:
        return cmd_preview(settings)

    if args.dry_run:
        settings.dry_run = True
    if args.send_latest is not None:
        settings.send_latest = args.send_latest

    try:
        settings.validate()
    except ValueError as exc:
        log.error("Configuration error: %s", exc)
        return 2

    if any(p.rubika for p in settings.channels) and not settings.rubika_token:
        log.warning("Rubika destination configured but RUBIKA_BOT_TOKEN is not set; "
                    "Rubika delivery is disabled until the Secret is added")

    # Health checks are informational. A temporary outage or invalid credential
    # on one destination must not prevent delivery attempts to the other.
    if not settings.dry_run and settings.bale_token:
        try:
            me = BaleClient(settings.bale_token, api_base=settings.bale_api_base).get_me()
            log.info("Bale bot: @%s", me.get("username"))
        except BaleError as exc:
            log.warning("Bale token preflight failed; continuing with other destinations: %s", exc)
    if not settings.dry_run and settings.rubika_token and any(p.rubika for p in settings.channels):
        try:
            me = RubikaClient(settings.rubika_token, api_base=settings.rubika_api_base).get_me()
            log.info("Rubika bot: %s", me.get("username") or me.get("bot_id") or "connected")
        except RubikaError as exc:
            log.warning("Rubika token preflight failed; continuing with other destinations: %s", exc)

    state = State.load(settings.state_path)
    syncer = Syncer(settings, state)
    try:
        stats = syncer.run()
    finally:
        _close_quietly(syncer.eitaa)
    log.info("Done. sent=%d rubika_sent=%d rubika_failed=%d edited=%d deleted=%d skipped=%d failed=%d",
             stats["sent"], stats.get("rubika_sent", 0), stats.get("rubika_failed", 0),
             stats.get("edited", 0), stats.get("deleted", 0),
             stats["skipped"], stats["failed"])
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
