"""Запуск за розкладом (Планувальник завдань Windows) і команди керування. Викликати через agent.cmd:

.\\agent demo | production | stop | reset | log | status
.\\agent run [--dry-run] [--runs N]     один запуск у режимі з config.yaml

Коди виходу ті самі, що в src.main, плюс 4: інший запуск ще триває.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from src.config import DEFAULT_CONFIG, MODES, PROJECT_ROOT, Config, Schedule, load_config, load_schedule
from src.demo import announce_finish, demo_config, demo_step, is_announced, last_day, next_day, reset_demo
from src.lock import LockedError, run_lock
from src.main import run_agent, sandbox

TASK_NAME = "revenue-alert-agent"
SCHTASKS = Path(os.environ["SystemRoot"]) / "System32" / "schtasks.exe"


class Tee:
    """Пише у лог і в консоль. У Планувальнику консолі немає (pythonw), тоді лише у лог."""

    def __init__(self, *streams):
        self.streams = [stream for stream in streams if stream is not None]

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
            stream.flush()
        return len(text)

    def flush(self) -> None:
        pass


# --- запуск ------------------------------------------------------------------------------


def run_scheduled(config: Path, expected_mode: str | None) -> int:
    """Справжній запуск: lock, лог, режим із config.yaml. Жодна помилка не минає лог."""
    schedule = load_schedule(config)
    schedule.logs.mkdir(parents=True, exist_ok=True)
    _delete_old_logs(schedule)
    log = schedule.logs / f"{datetime.now():%Y-%m-%d_%H-%M-%S-%f}_{schedule.mode}.log"
    console = sys.stdout, sys.stderr
    with log.open("w", encoding="utf-8") as handle:
        sys.stdout, sys.stderr = Tee(handle, console[0]), Tee(handle, console[1])
        try:
            code = _run_mode(config, schedule, expected_mode)
        except LockedError as exc:
            print(f"Пропущено: {exc}")
            code = 4
        except Exception:  # noqa: BLE001 - у Планувальнику помилку видно лише в лозі
            traceback.print_exc()
            code = 1
        finally:
            print(f"Код виходу: {locals().get('code', 1)}")
            sys.stdout, sys.stderr = console
    return code


def _run_mode(config: Path, schedule: Schedule, expected_mode: str | None) -> int:
    if expected_mode not in (None, schedule.mode):
        print(f"Не запущено: у config.yaml mode: {schedule.mode}, а завдання створено для {expected_mode}.")
        print(f"Щоб перемкнути розклад, виконайте: .\\agent {schedule.mode}")
        return 1
    cfg = load_config(config)
    with run_lock(cfg):
        if schedule.mode == "demo":
            return _run_demo(demo_config(cfg, schedule), schedule, dry_run=False)
        # Єдине місце, де «сьогодні» це системна дата: режим production на прохання власника.
        return run_agent(cfg, date.today(), dry_run=False)


def _run_demo(cfg: Config, schedule: Schedule, dry_run: bool) -> int:
    """Наступний день, а після останнього дня історії: підсумок у Slack і вимкнення завдання."""
    last = last_day(cfg, schedule)
    code = demo_step(cfg, schedule, dry_run) if next_day(schedule) <= last else 0
    if next_day(schedule) > last:
        if not announce_finish(cfg, schedule, dry_run):
            return 3
        if not dry_run:
            stop()
    return code


def dry_run(config: Path, runs: int) -> int:
    """Без побічних ефектів: кілька запусків поспіль на одній тимчасовій копії, тож демо просувається по днях."""
    schedule, cfg = load_schedule(config), load_config(config)
    code = 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        folder = Path(name)
        if schedule.mode == "production":
            return run_agent(sandbox(cfg, folder), date.today(), dry_run=True)
        copy = sandbox(demo_config(cfg, schedule), folder)
        state = folder / "state.json"
        if schedule.state.exists():
            state.write_bytes(schedule.state.read_bytes())
        for number in range(1, runs + 1):
            print(f"\n########## dry-run {number} з {runs} ##########")
            code = max(code, _run_demo(copy, replace(schedule, state=state), dry_run=True))
            if is_announced(replace(schedule, state=state)):
                break
    return code


def _delete_old_logs(schedule: Schedule) -> None:
    oldest = time.time() - schedule.log_retention_days * 86400
    for path in schedule.logs.glob("*.log"):
        if path.stat().st_mtime < oldest:
            path.unlink(missing_ok=True)


# --- Планувальник завдань ----------------------------------------------------------------


def task_xml(schedule: Schedule, now: datetime) -> str:
    if schedule.mode == "demo":
        start = now + timedelta(minutes=1)
        trigger = (
            f"<TimeTrigger><Repetition><Interval>PT{schedule.interval_minutes}M</Interval></Repetition>"
            f"<StartBoundary>{start:%Y-%m-%dT%H:%M:%S}</StartBoundary></TimeTrigger>"
        )
    else:
        # Якщо сьогоднішній час уже минув, починаємо завтра: увімкнення саме по собі нічого не запускає.
        first = now + timedelta(days=f"{now:%H:%M}" >= schedule.production_time)
        trigger = (
            f"<CalendarTrigger><StartBoundary>{first:%Y-%m-%d}T{schedule.production_time}:00</StartBoundary>"
            "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>"
        )
    user = escape(f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}")
    # pythonw це той самий Python без вікна консолі, яке інакше спливало б під час кожного запуску.
    python = escape(str(PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>{trigger}</Triggers>
  <Principals><Principal id="Author">
    <UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{python}</Command>
    <Arguments>-m src.schedule run --mode {schedule.mode}</Arguments>
    <WorkingDirectory>{escape(str(PROJECT_ROOT))}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(SCHTASKS), *args], capture_output=True, encoding="oem", errors="replace", check=False)


def set_mode(config: Path, mode: str) -> None:
    """Міняє лише рядок mode:, решта файла з коментарями лишається як є."""
    text = config.read_bytes().decode("utf-8")
    text, count = re.subn(r"(?m)^mode:[ \t]*\w+", f"mode: {mode}", text)
    if count != 1:
        raise ValueError(f"у {config} має бути рівно один рядок mode:")
    config.write_bytes(text.encode("utf-8"))


def enable(config: Path, mode: str) -> int:
    if mode == "demo" and is_announced(load_schedule(config)):
        print("Демо вже дійшло до кінця історії. Спершу скиньте його: .\\agent reset")
        return 1
    set_mode(config, mode)
    schedule = load_schedule(config)
    with tempfile.TemporaryDirectory() as folder:
        xml = Path(folder) / "task.xml"
        xml.write_text(task_xml(schedule, datetime.now()), encoding="utf-16")
        result = _schtasks("/Create", "/TN", TASK_NAME, "/XML", str(xml), "/F")
    if result.returncode != 0:
        print(f"Не вдалося створити завдання: {(result.stderr or result.stdout).strip()}")
        return 1
    if mode == "demo":
        print(f"Демо увімкнено: кожні {schedule.interval_minutes} хв, перший запуск за хвилину.")
        print(f"Наступний день історії: {next_day(schedule)}")
    else:
        print(f"Production увімкнено: щодня о {schedule.production_time}, --as-of = сьогоднішня дата.")
        print("Свіжі CSV кладіть у data\\inbox. Без свіжих даних у Slack прийде попередження Data is stale.")
    return 0


def stop() -> int:
    if _schtasks("/Query", "/TN", TASK_NAME).returncode != 0:
        print("Розклад і так вимкнено")
        return 0
    result = _schtasks("/Delete", "/TN", TASK_NAME, "/F")
    print("Розклад вимкнено" if result.returncode == 0 else f"Не вдалося: {result.stderr.strip()}")
    return result.returncode


def reset(config: Path) -> int:
    schedule, cfg = load_schedule(config), load_config(config)
    try:
        with run_lock(cfg):
            reset_demo(cfg, schedule)
    except LockedError:
        print("Зараз триває запуск. Спробуйте ще раз за хвилину.")
        return 4
    print(f"Демо скинуто. Наступний запуск почне з {schedule.start_date}, алерти прийдуть у Slack знову.")
    return 0


def show_log(config: Path) -> int:
    logs = sorted(load_schedule(config).logs.glob("*.log"), key=lambda path: path.stat().st_mtime)
    if not logs:
        print("Логів ще немає")
        return 0
    print(f"{logs[-1]}\n")
    print(logs[-1].read_text(encoding="utf-8"))
    return 0


def status(config: Path) -> int:
    schedule = load_schedule(config)
    print(f"mode у config.yaml: {schedule.mode}")
    print(f"Наступний день демо: {next_day(schedule)}")
    result = _schtasks("/Query", "/TN", TASK_NAME, "/FO", "LIST")
    print(result.stdout.strip() if result.returncode == 0 else "Розклад вимкнено")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description="Запуск revenue-alert-agent за розкладом")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="увімкнути демо")
    commands.add_parser("production", help="перейти на production")
    commands.add_parser("stop", help="вимкнути розклад")
    commands.add_parser("reset", help="скинути демо на початок")
    commands.add_parser("log", help="показати останній лог")
    commands.add_parser("status", help="показати стан")
    run = commands.add_parser("run", help="один запуск зараз")
    run.add_argument("--mode", choices=MODES, help="режим, для якого створено завдання")
    run.add_argument("--dry-run", action="store_true", help="нічого не змінювати й не надсилати")
    run.add_argument("--runs", type=int, default=1, help="скільки днів демо програти в dry-run")
    args = parser.parse_args(argv)

    if args.command in MODES:
        return enable(args.config, args.command)
    if args.command == "run":
        if args.dry_run:
            return dry_run(args.config, args.runs)
        return run_scheduled(args.config, args.mode)
    if args.command == "stop":
        return stop()
    return {"reset": reset, "log": show_log, "status": status}[args.command](args.config)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
