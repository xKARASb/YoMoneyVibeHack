"""One command. It drives the FastAPI app, which keeps the schedule in SQLite."""

import os
import sys
import tempfile
import warnings
from pathlib import Path

warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated",
)
from fastapi.testclient import TestClient

from ranshe.app import create_app
from ranshe.config import server_env
from ranshe.demo import play
from ranshe.errors import PrecheckError
from ranshe.schedule import default_fixture_path


def print_report(report: dict, stdout) -> None:
    opens = [event for event in report["events"] if event["kind"] == "open"]
    channels = ", ".join(
        f"{event['client_name']}={event['channel']}:{event['mode']}" for event in opens
    )
    pool = ", ".join(f"{item['client_name']} ({item['client_id']})" for item in report["pool"])
    excluded = ", ".join(
        f"{item['name']} ({item['reason']})" for item in report["excluded"]
    ) or "none"
    lines = [
        f"business: {report['business_name']}",
        f"business_id: {report['business_id']}",
        f"kind: {report['kind']}",
        f"schedule: {report['schedule']}",
        f"service: {report['service']}",
        f"service_price: {report['service_price']}",
        f"deposit_rate: {report['deposit_rate']}",
        f"amount: {report['amount']}",
        f"slot: {report['slot']}",
        f"pool: {pool}",
        f"parallel_openings: {len(opens)}",
        f"channels: {channels}",
        f"excluded: {excluded}",
        f"declined: {', '.join(report['declined'])}",
        f"winner: {report['winner']}",
        f"payment_mode: {report['payment_mode']}",
        f"paid: {report['paid']}",
        f"link: {report['link']}",
        f"told_slot_gone: {', '.join(report['told_slot_gone'])}",
        "contact: parallel",
    ]
    if report["payment_mode"] == "dry-run":
        lines.append(
            "warning: DRY-RUN — платёж ЮKassa не создавался, списания нет. Ссылка поддельная."
        )
    if any(event["channel"] == "telegram" and event["mode"] == "dry-run" for event in report["events"]):
        lines.append(
            "warning: DRY-RUN — Telegram не отправлен, нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID."
        )
    lines.append("--- dialogue ---")
    for event in report["events"]:
        who = event["client_name"] or "—"
        lines.append(f"{event['kind']} {who} [{event['channel']}/{event['mode']}]: {event['text']}")
    lines.append("--- end ---")
    stdout.write("\n".join(lines) + "\n")
    if hasattr(stdout, "flush"):
        stdout.flush()


def main(argv=None, env=None, stdout=None, stderr=None) -> int:
    if env is None:
        env = server_env()
    if stdout is None:
        stdout = sys.stdout
    if stderr is None:
        stderr = sys.stderr
    if stdout is sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    fd, db_path = tempfile.mkstemp(prefix="ranshe-", suffix=".sqlite")
    os.close(fd)
    try:
        path = Path(env.get("RANSHE_FIXTURE") or default_fixture_path())
        app = create_app(db_path, path, env=env)
        try:
            with TestClient(app) as client:
                reports = play(client, path, only=set(argv) if argv else None)
            stdout.write("Раньше — precheck\n")
            for report in reports:
                print_report(report, stdout)
            return 0
        finally:
            app.state.store.conn.close()
    except PrecheckError as error:
        stderr.write(f"error: {error}\n")
        return 1
    finally:
        try:
            os.remove(db_path)
        except OSError:
            pass
