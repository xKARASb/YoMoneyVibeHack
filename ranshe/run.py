"""One command for the precheck story on every business in the synthetic schedule."""

import sys
from pathlib import Path

from ranshe.channels import DeliveryLog
from ranshe.errors import PrecheckError
from ranshe.interpret import build_reader
from ranshe.money import money_string, rate_label
from ranshe.schedule import default_fixture_path, load_businesses
from ranshe.story import Report, run_business
from ranshe.yookassa import build_invoicer


def print_report(report: Report, stdout) -> None:
    business = report.business
    pool = ", ".join(
        f"{item.person.name} ({item.person.id})" for item in report.pool
    )
    # channel is on events
    channels = []
    seen = set()
    for event in report.events:
        if event.kind == "open" and event.client_id not in seen:
            seen.add(event.client_id)
            channels.append(f"{event.client_name}={event.channel}:{event.mode}")
    excluded = ", ".join(f"{item.name} ({item.reason})" for item in report.excluded) or "none"
    lines = [
        f"business: {business.name}",
        f"business_id: {business.id}",
        f"kind: {business.kind}",
        f"schedule: synthetic-yclients",
        f"service: {business.service.name}",
        f"service_price: {money_string(business.service.price)} {business.service.currency}",
        f"deposit_rate: {rate_label(business.deposit_rate)}",
        f"amount: {report.amount_label}",
        f"slot: {business.freed.starts_at.isoformat()}",
        f"pool: {pool}",
        f"parallel_openings: {sum(1 for event in report.events if event.kind == 'open')}",
        f"channels: {', '.join(channels)}",
        f"excluded: {excluded}",
        f"declined: {', '.join(report.declined)}",
        f"winner: {report.winner}",
        f"invoice_mode: {report.invoice_mode}",
        f"payment: {report.payment_mode}",
        f"link: {report.link}",
        f"told_slot_gone: {', '.join(report.told_slot_gone)}",
        "contact: parallel",
    ]
    if report.invoice_mode == "dry-run":
        lines.append(
            "warning: DRY-RUN — счёт ЮKassa не создавался, списания нет. Ссылка поддельная."
        )
    if any(event.channel == "telegram" and event.mode == "dry-run" for event in report.events):
        lines.append(
            "warning: DRY-RUN — Telegram не отправлен, нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID."
        )
    lines.append("--- dialogue ---")
    for event in report.events:
        lines.append(
            f"{event.kind} {event.client_name} [{event.channel}/{event.mode}]: {event.text}"
        )
    lines.append("--- end ---")
    stdout.write("\n".join(lines) + "\n")
    if hasattr(stdout, "flush"):
        stdout.flush()


def run_fixture(path: Path, env, *, now=None, transport=None) -> tuple[Report, ...]:
    businesses = load_businesses(path, now=now)
    invoicer = build_invoicer(env)
    reader = build_reader(env)
    reports = []
    for business in businesses:
        reports.append(
            run_business(
                business,
                invoicer=invoicer,
                log=DeliveryLog(env, transport=transport),
                reader=reader,
            )
        )
    return tuple(reports)


def main(argv=None, env=None, stdout=None, stderr=None) -> int:
    if env is None:
        env = __import__("os").environ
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
    try:
        path = Path(env.get("RANSHE_FIXTURE") or default_fixture_path())
        reports = run_fixture(path, env)
        selected = set(argv) if argv else set()
        shown = 0
        stdout.write("Раньше — precheck\n")
        for report in reports:
            if selected and report.business.kind not in selected and report.business.id not in selected:
                continue
            print_report(report, stdout)
            shown += 1
        if shown == 0:
            raise PrecheckError("Нет такого бизнеса в фикстуре. Запустите без аргумента, чтобы пройти оба.")
        return 0
    except PrecheckError as error:
        stderr.write(f"error: {error}\n")
        return 1
