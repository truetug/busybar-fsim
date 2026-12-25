"""Логика наблюдателя за прошивкой (ТЗ FS-11, пп. 4–6): когда собирать, когда краснеть, что помнить между запусками.

    python3 -m unittest discover -s tests

Без Docker и сети: всё внешнее подменено, время задаёт тест. Состояние между запусками проходит через JSON,
как в настоящем state.json.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import watch_firmware as watcher  # noqa: E402

Decision = watcher.Decision

HOUR = 60 * 60
DAY = 24 * HOUR
START = 1_798_200_000.0

OLD = {"build": "1.3.1", "ref": "refs/tags/1.3.1", "commit": "aaaa1111"}
BROKEN = {"build": "1.6.2", "ref": "refs/tags/1.6.2", "commit": "bc20972f"}
BROKEN_NEXT = {"build": "1.6.3", "ref": "refs/tags/1.6.3", "commit": "cccc3333"}
FIXED = {"build": "1.6.4", "ref": "refs/tags/1.6.4", "commit": "dddd4444"}

COMMIT_STAGES = ("build", "smoke", "recorder-test", "network-test", "stream-test")
NETWORK_STAGES = ("sync", "sd", "package", "push")
FAILURE_TRACES = ("failed_commit", "failed_stage", "alerted_at")

# Этапы, которые наблюдатель запускает внешней командой, узнаём по имени скрипта
STAGE_SCRIPTS = {
    "smoke_runtime.py": "smoke",
    "test_recorder.py": "recorder-test",
    "test_network.py": "network-test",
    "test_stream.py": "stream-test",
    "package_": "package",
}


def working_state(info: dict = OLD, now: float = START) -> dict:
    """Состояние цели, у которой последняя сборка рабочая."""
    return watcher.state_after_success(info, f"fsim-runtime:release-{info['commit']}", now)


def last_working(known: dict) -> dict:
    """Поля последней рабочей сборки."""
    return {key: known.get(key) for key in ("commit", "build", "image")}


class DecideTest(unittest.TestCase):
    """Решение по состоянию цели."""

    def broken_state(self) -> dict:
        """Рабочая 1.3.1, сломанная 1.6.2; тревога подана в START."""
        return watcher.state_after_failure(working_state(), BROKEN["commit"], "build", START)

    def test_new_target_is_built(self) -> None:
        self.assertEqual(watcher.decide({}, BROKEN["commit"], START), Decision.BUILD)

    def test_processed_commit_is_unchanged_forever(self) -> None:
        for later in (0, HOUR, DAY, 30 * DAY):
            with self.subTest(later=later):
                self.assertEqual(watcher.decide(working_state(), OLD["commit"], START + later), Decision.UNCHANGED)

    def test_new_commit_after_success_is_built(self) -> None:
        self.assertEqual(watcher.decide(working_state(), BROKEN["commit"], START + 1), Decision.BUILD)

    def test_reminder_boundary_is_exactly_one_day(self) -> None:
        known = self.broken_state()
        expected = {
            0: Decision.WAIT,
            HOUR: Decision.WAIT,
            DAY - 1: Decision.WAIT,
            DAY: Decision.REMIND,
            DAY + 1: Decision.REMIND,
            10 * DAY: Decision.REMIND,
        }
        for later, decision in expected.items():
            with self.subTest(later=later):
                self.assertEqual(watcher.decide(known, BROKEN["commit"], START + later), decision)

    def test_reminder_starts_a_new_day(self) -> None:
        known = watcher.state_after_reminder(self.broken_state(), START + DAY)
        self.assertEqual(watcher.decide(known, BROKEN["commit"], START + 2 * DAY - 1), Decision.WAIT)
        self.assertEqual(watcher.decide(known, BROKEN["commit"], START + 2 * DAY), Decision.REMIND)

    def test_new_commit_does_not_wait_for_the_reminder(self) -> None:
        for later in (1, DAY, 2 * DAY):
            with self.subTest(later=later):
                self.assertEqual(watcher.decide(self.broken_state(), FIXED["commit"], START + later), Decision.BUILD)

    def test_force_builds_in_any_state(self) -> None:
        network = watcher.state_after_failure(working_state(), BROKEN["commit"], "sync", START)
        cases = {
            "new": ({}, BROKEN, 0),
            "unchanged": (working_state(), OLD, HOUR),
            "wait": (self.broken_state(), BROKEN, HOUR),
            "remind": (self.broken_state(), BROKEN, DAY),
            "network": (network, BROKEN, HOUR),
        }
        for name, (known, info, later) in cases.items():
            with self.subTest(state=name):
                self.assertEqual(watcher.decide(known, info["commit"], START + later, force=True), Decision.BUILD)


class StateTest(unittest.TestCase):
    """Переходы состояния цели."""

    def test_success_records_the_build(self) -> None:
        known = watcher.state_after_success(BROKEN, "image:1", START)
        self.assertEqual(last_working(known), {"commit": "bc20972f", "build": "1.6.2", "image": "image:1"})
        self.assertEqual(known["status"], "ok")
        self.assertEqual(known["checked_at"], START)
        for key in FAILURE_TRACES:
            self.assertNotIn(key, known)

    def test_commit_failure_is_remembered_and_keeps_the_working_build(self) -> None:
        for stage in COMMIT_STAGES:
            with self.subTest(stage=stage):
                before = working_state()
                known = watcher.state_after_failure(before, BROKEN["commit"], stage, START + HOUR)
                self.assertEqual(last_working(known), last_working(before))
                self.assertEqual(known["status"], "failed")
                self.assertEqual(known["failed_commit"], BROKEN["commit"])
                self.assertEqual(known["failed_stage"], stage)
                self.assertEqual(known["alerted_at"], START + HOUR)

    def test_network_failure_does_not_blame_the_commit(self) -> None:
        for stage in NETWORK_STAGES:
            with self.subTest(stage=stage):
                before = working_state()
                known = watcher.state_after_failure(before, BROKEN["commit"], stage, START + HOUR)
                self.assertEqual(last_working(known), last_working(before))
                self.assertEqual(known["status"], "failed")
                self.assertNotEqual(known.get("failed_commit"), BROKEN["commit"])
                self.assertEqual(watcher.decide(known, BROKEN["commit"], START + HOUR + 1), Decision.BUILD)
                again = watcher.state_after_failure(known, BROKEN["commit"], stage, START + 2 * HOUR)
                self.assertEqual(again, known)

    def test_reminder_moves_only_the_alert_time(self) -> None:
        known = watcher.state_after_failure(working_state(), BROKEN["commit"], "smoke", START)
        reminded = watcher.state_after_reminder(known, START + DAY)
        self.assertEqual(reminded["alerted_at"], START + DAY)
        for key in ("commit", "build", "image", "status", "failed_commit", "failed_stage"):
            self.assertEqual(reminded[key], known[key], key)

    def test_transitions_do_not_modify_the_argument(self) -> None:
        known = working_state()
        before = copy.deepcopy(known)
        watcher.state_after_failure(known, BROKEN["commit"], "build", START + HOUR)
        watcher.state_after_reminder(known, START + HOUR)
        self.assertEqual(known, before)


class FailureSummaryTest(unittest.TestCase):
    """Строка для аннотации и тревоги."""

    def test_names_broken_and_working_versions(self) -> None:
        known = watcher.state_after_failure(working_state(), BROKEN["commit"], "build", START)
        summary = watcher.failure_summary("release", BROKEN, known)
        for part in ("release", "1.6.2", "1.3.1"):
            self.assertIn(part, summary)
        self.assertEqual(len(summary.splitlines()), 1)

    def test_target_without_a_working_build(self) -> None:
        known = watcher.state_after_failure({}, BROKEN["commit"], "build", START)
        summary = watcher.failure_summary("release", BROKEN, known)
        self.assertIn("1.6.2", summary)
        self.assertNotIn("None", summary)
        self.assertEqual(len(summary.splitlines()), 1)


class WatcherCase(unittest.TestCase):
    """Стенд: часы, CI и этапы подменены; тест задаёт версию в CI и этап, который ломается."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.now = START
        self.state: dict = {}
        self.versions = {"release": OLD, "dev": FIXED}
        self.broken_stage: str | None = None
        self.stages: list[str] = []
        self.commands: list[list[str]] = []
        self.output = ""

        # ::warning:: нужен в GitHub Actions; команда тревоги и реестр с машины разработчика — нет
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("FSIM_", "GITHUB_"))
        }
        self.patch(mock.patch.dict(os.environ, {**environment, "GITHUB_ACTIONS": "true"}, clear=True))
        self.patch(mock.patch.object(watcher.time, "time", lambda: self.now))
        self.patch(mock.patch.object(watcher, "resolve", self.resolve))
        self.patch(mock.patch.object(watcher, "sync_sources", self.stage("sync")))
        self.patch(mock.patch.object(watcher, "build", self.stage("build", self.work / "fsim")))
        self.patch(mock.patch.object(watcher, "make_sd", self.stage("sd", self.work / "sd.img")))
        self.patch(mock.patch.object(watcher, "publish", self.stage("push")))
        self.patch(mock.patch.object(watcher, "save_openapi", lambda *args, **kwargs: None))
        self.patch(mock.patch.object(watcher, "run", self.run_checked))
        self.patch(mock.patch.object(watcher.subprocess, "run", self.run_process))

    def patch(self, patcher) -> None:
        """Включить подмену до конца теста."""
        patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self, target: str) -> dict:
        """Версия цели в CI; исключение вместо версии — каталог сборок недоступен."""
        version = self.versions[target]
        if isinstance(version, Exception):
            raise version
        return dict(version)

    def stage(self, name: str, result: Path | None = None):
        """Подмена этапа-функции: записывает вызов и падает, если сломан именно он."""

        def call(*args, **kwargs) -> Path | None:
            self.stages.append(name)
            if self.broken_stage == name:
                raise RuntimeError(f"{name}: сломано тестом\nвторая строка лога")
            return result

        return call

    def command_fails(self, command) -> bool:
        """Записать внешнюю команду и сказать, должна ли она упасть."""
        words = [str(word) for word in command]
        self.commands.append(words)
        for script, name in STAGE_SCRIPTS.items():
            if any(script in word for word in words):
                self.stages.append(name)
                return self.broken_stage == name
        return self.broken_stage == "tag" and words[:2] == ["docker", "tag"]

    def run_checked(self, command, **kwargs) -> subprocess.CompletedProcess:
        """Подмена watcher.run: ненулевой код — исключение, как у настоящей."""
        if self.command_fails(command):
            raise RuntimeError("команда → код 1\nвторая строка лога")
        return subprocess.CompletedProcess(command, 0, "", "")

    def run_process(self, command, **kwargs) -> subprocess.CompletedProcess:
        """Подмена subprocess.run."""
        code = 1 if self.command_fails(command) else 0
        if code and kwargs.get("check"):
            raise subprocess.CalledProcessError(code, command, "", "сломано тестом")
        return subprocess.CompletedProcess(command, code, "", "")

    def launch(
        self,
        target: str = "release",
        force: bool = False,
        dry_run: bool = False,
        push: str | None = "ghcr.io/test",
    ) -> bool:
        """Один запуск наблюдателя для цели. Состояние после него проходит через JSON, как между job."""
        self.stages, self.commands = [], []
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            green = watcher.process(self.work, target, self.state, force, dry_run, push)
        self.output = captured.getvalue()
        self.state = json.loads(json.dumps(self.state))
        self.assertIsInstance(green, bool)
        return green

    def annotations(self, kind: str) -> list[str]:
        """Аннотации GitHub: команда действует только с начала строки."""
        return [
            line
            for line in self.output.splitlines()
            if line.startswith(f"::{kind}")
        ]

    def moved_tags(self) -> list[str]:
        """Теги current и stable, переехавшие в этом запуске."""
        return [
            words[-1]
            for words in self.commands
            if "tag" in words and words[-1].endswith(("-current", ":stable"))
        ]

    def assert_red(self, green: bool) -> None:
        self.assertFalse(green, self.output)

    def assert_green(self, green: bool) -> None:
        self.assertTrue(green, self.output)

    def assert_quiet(self, green: bool) -> None:
        """Зелёный запуск без сборки, но с предупреждением."""
        self.assert_green(green)
        self.assertEqual(self.stages, [])
        self.assertEqual(len(self.annotations("warning")), 1, self.output)


class ProcessTest(WatcherCase):
    """Последовательности запусков одной цели."""

    def make_working(self) -> None:
        """Первый запуск: 1.3.1 собралась; дальше в CI выходит 1.6.2."""
        self.assert_green(self.launch())
        self.now += HOUR
        self.versions["release"] = BROKEN

    def test_success_goes_through_every_stage(self) -> None:
        self.assert_green(self.launch())
        self.assertEqual(set(self.stages), {*COMMIT_STAGES, *NETWORK_STAGES})
        self.assertEqual(self.stages[-1], "push")
        self.assertTrue(self.moved_tags())
        known = self.state["release"]
        self.assertEqual((known["commit"], known["build"], known["status"]), (OLD["commit"], "1.3.1", "ok"))

    def test_without_push_nothing_is_published(self) -> None:
        self.assert_green(self.launch(push=None))
        self.assertNotIn("push", self.stages)
        self.assertEqual(self.state["release"]["status"], "ok")

    def test_processed_commit_is_skipped_silently(self) -> None:
        self.launch()
        before = copy.deepcopy(self.state)
        self.now += 2 * DAY
        self.assert_green(self.launch())
        self.assertEqual(self.stages, [])
        self.assertEqual(self.annotations("warning"), [])
        self.assertEqual(self.state, before)

    def test_broken_commit_alerts_once_a_day(self) -> None:
        for stage in COMMIT_STAGES:
            with self.subTest(stage=stage):
                self.state, self.now, self.broken_stage = {}, START, None
                self.versions["release"] = OLD
                self.make_working()
                self.broken_stage = stage
                failed_at = self.now
                self.assert_red(self.launch())
                self.assertIn(stage, self.stages)
                self.assertNotIn("push", self.stages)
                self.assertEqual(self.moved_tags(), [])
                self.assertTrue(self.annotations("error"), self.output)

                self.now = failed_at + HOUR
                before = copy.deepcopy(self.state)
                self.assert_quiet(self.launch())
                self.assertEqual(self.state, before)
                self.now = failed_at + DAY - 1
                self.assert_quiet(self.launch())

                self.now = failed_at + DAY
                self.assert_red(self.launch())
                self.assertEqual(self.stages, [])
                self.assertTrue(self.annotations("error"), self.output)
                self.now = failed_at + DAY + HOUR
                self.assert_quiet(self.launch())
                self.now = failed_at + 2 * DAY - 1
                self.assert_quiet(self.launch())
                self.now = failed_at + 2 * DAY
                self.assert_red(self.launch())

    def test_hourly_runs_are_red_once_a_day(self) -> None:
        self.make_working()
        self.broken_stage = "build"
        red_hours = []
        builds = 0
        for hour in range(3 * 24 + 1):
            if not self.launch():
                red_hours.append(hour)
            builds += self.stages.count("build")
            self.now += HOUR
        self.assertEqual(red_hours, [0, 24, 48, 72])
        self.assertEqual(builds, 1)

    def test_warning_and_alerts_name_both_versions(self) -> None:
        self.make_working()
        self.broken_stage = "smoke"
        for later, kind in ((0, "error"), (HOUR, "warning"), (DAY, "error")):
            with self.subTest(later=later):
                self.now = START + HOUR + later
                self.launch()
                annotations = self.annotations(kind)
                self.assertTrue(annotations, self.output)
                self.assertIn("1.6.2", annotations[0])
                self.assertIn("1.3.1", annotations[0])

    def test_first_ever_build_is_broken(self) -> None:
        self.versions["release"] = BROKEN
        self.broken_stage = "build"
        self.assert_red(self.launch())
        self.now += HOUR
        self.assert_quiet(self.launch())
        self.now += DAY
        self.assert_red(self.launch())
        self.broken_stage = None
        self.versions["release"] = FIXED
        self.assert_green(self.launch())
        self.assertEqual(self.state["release"]["commit"], FIXED["commit"])

    def test_new_commit_is_built_at_once_and_clears_the_failure(self) -> None:
        self.make_working()
        self.broken_stage = "build"
        self.launch()
        self.now += HOUR
        self.versions["release"], self.broken_stage = FIXED, None
        self.assert_green(self.launch())
        self.assertIn("build", self.stages)
        known = self.state["release"]
        self.assertEqual((known["commit"], known["build"], known["status"]), (FIXED["commit"], "1.6.4", "ok"))
        for key in FAILURE_TRACES:
            self.assertNotIn(key, known)
        self.now += 2 * DAY
        self.assert_green(self.launch())
        self.assertEqual(self.stages, [])
        self.assertEqual(self.annotations("warning"), [])

    def test_two_broken_commits_in_a_row_keep_the_working_build(self) -> None:
        self.make_working()
        working = last_working(self.state["release"])
        self.broken_stage = "build"
        self.assert_red(self.launch())
        self.now += HOUR
        self.versions["release"], self.broken_stage = BROKEN_NEXT, "stream-test"
        self.assert_red(self.launch())
        known = self.state["release"]
        self.assertEqual(last_working(known), working)
        self.assertEqual((known["failed_commit"], known["failed_stage"]), (BROKEN_NEXT["commit"], "stream-test"))

        # сутки отсчитываются от второго сбоя, а не от первого
        self.now += DAY - 1
        self.assert_quiet(self.launch())
        warning = self.annotations("warning")[0]
        self.assertIn("1.6.3", warning)
        self.assertIn("1.3.1", warning)
        self.now += 1
        self.assert_red(self.launch())

    def test_force_rebuilds_a_broken_commit(self) -> None:
        self.make_working()
        self.broken_stage = "build"
        self.launch()
        self.now += HOUR
        self.assert_red(self.launch(force=True))
        self.assertIn("build", self.stages)

        # повторный сбой под force — новая тревога: ожидание начинается заново
        self.now += DAY - 1
        self.assert_quiet(self.launch())
        self.broken_stage = None
        self.assert_green(self.launch(force=True))
        self.assertEqual(self.state["release"]["commit"], BROKEN["commit"])
        for key in FAILURE_TRACES:
            self.assertNotIn(key, self.state["release"])

    def test_force_rebuilds_a_working_commit(self) -> None:
        self.launch()
        self.now += HOUR
        self.assert_green(self.launch(force=True))
        self.assertIn("build", self.stages)

    def test_network_failure_is_red_and_retried_every_run(self) -> None:
        for stage in NETWORK_STAGES:
            with self.subTest(stage=stage):
                self.state, self.broken_stage = {}, None
                self.versions["release"] = OLD
                self.make_working()
                working = last_working(self.state["release"])
                self.broken_stage = stage
                self.assert_red(self.launch())
                first = copy.deepcopy(self.state)
                self.assertEqual(last_working(first["release"]), working)

                self.now += HOUR
                self.assert_red(self.launch())
                self.assertIn(stage, self.stages)
                self.assertEqual(self.state, first)

                self.now += HOUR
                self.broken_stage = None
                self.assert_green(self.launch())
                self.assertIn("build", self.stages)
                self.assertEqual(self.state["release"]["commit"], BROKEN["commit"])
                self.assertEqual(self.state["release"]["status"], "ok")

    def test_network_failure_after_forced_rebuild_of_a_working_commit(self) -> None:
        # commit в состоянии совпадает с CI, но последний проход не удался — коммит нельзя счесть обработанным
        self.launch()
        self.now += HOUR
        self.broken_stage = "push"
        self.assert_red(self.launch(force=True))
        self.now += HOUR
        self.broken_stage = None
        self.assert_green(self.launch())
        self.assertIn("push", self.stages)

    def test_network_failure_after_forced_rebuild_of_a_broken_commit(self) -> None:
        # force снял ожидание, до вердикта дело не дошло: следующий запуск пробует снова
        self.make_working()
        self.broken_stage = "build"
        self.launch()
        self.now += HOUR
        self.broken_stage = "sync"
        self.assert_red(self.launch(force=True))
        self.now += HOUR
        self.broken_stage = None
        self.assert_green(self.launch())
        self.assertIn("build", self.stages)

    def test_publish_failure_does_not_mark_the_commit_processed(self) -> None:
        self.versions["release"] = BROKEN
        self.broken_stage = "push"
        self.assert_red(self.launch())
        self.assertNotEqual(self.state["release"].get("commit"), BROKEN["commit"])
        self.now += HOUR
        self.assert_red(self.launch())
        self.assertEqual(self.stages.count("push"), 1)
        self.now += HOUR
        self.broken_stage = None
        self.assert_green(self.launch())
        self.assertEqual(self.state["release"]["commit"], BROKEN["commit"])

    def test_docker_tag_failure_does_not_blame_the_commit(self) -> None:
        """Проверки прошли, но Docker не перенёс теги: коммит исправен, следующий запуск собирает его снова."""
        self.versions["release"] = BROKEN
        self.broken_stage = "tag"
        self.assert_red(self.launch())
        self.assertNotIn("failed_commit", self.state["release"])
        self.now += HOUR
        self.broken_stage = None
        self.assert_green(self.launch())
        self.assertEqual(self.state["release"]["commit"], BROKEN["commit"])

    def test_missing_notify_command_keeps_the_failure(self) -> None:
        """Команды тревоги нет на диске: запуск красный, сбой всё равно запомнен."""
        self.versions["release"] = BROKEN
        self.broken_stage = "build"
        with (
            mock.patch.dict(os.environ, {"FSIM_WATCH_NOTIFY": "/no/such/notify"}),
            mock.patch.object(watcher.subprocess, "run", side_effect=FileNotFoundError("/no/such/notify")),
        ):
            self.assert_red(self.launch())
        self.assertEqual(self.state["release"]["failed_commit"], BROKEN["commit"])

    def test_state_of_the_previous_watcher_version(self) -> None:
        # старый state.json времени тревоги не хранит; тревога при этом не теряется навсегда
        self.state = {
            "release": {
                "commit": OLD["commit"],
                "build": OLD["build"],
                "status": "failed",
                "failed_commit": BROKEN["commit"],
            },
        }
        self.versions["release"] = BROKEN
        reds = 0
        for _ in range(25):
            reds += not self.launch()
            self.assertEqual(self.stages, [])
            self.now += HOUR
        self.assertIn(reds, (1, 2))
        self.versions["release"] = FIXED
        self.assert_green(self.launch())
        self.assertNotIn("failed_commit", self.state["release"])

    def test_unavailable_catalog_is_red_and_keeps_the_state(self) -> None:
        errors = (urllib.error.URLError("нет сети"), RuntimeError("каталог пуст"), TimeoutError("таймаут"))
        self.make_working()
        self.broken_stage = "build"
        self.launch()
        before = copy.deepcopy(self.state)
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.versions["release"] = error
                self.assert_red(self.launch())
                self.assertEqual(self.stages, [])
                self.assertEqual(self.state, before)

    def test_unavailable_catalog_for_a_new_target(self) -> None:
        self.versions["dev"] = urllib.error.URLError("нет сети")
        self.assert_red(self.launch("dev"))
        self.assertFalse(self.state.get("dev"))

    def test_targets_do_not_affect_each_other(self) -> None:
        self.make_working()
        self.broken_stage = "build"
        self.assert_red(self.launch("dev"))
        self.broken_stage = None
        dev = copy.deepcopy(self.state["dev"])
        self.assert_green(self.launch("release"))
        self.assertEqual(self.state["dev"], dev)
        self.now += HOUR
        self.assert_quiet(self.launch("dev"))

    def test_dry_run_builds_and_changes_nothing(self) -> None:
        broken = watcher.state_after_failure(working_state(), BROKEN["commit"], "build", START)
        cases = {
            "new target": ({}, 0),
            "new commit": ({"release": working_state()}, HOUR),
            "wait": ({"release": broken}, HOUR),
            "remind": ({"release": broken}, 2 * DAY),
        }
        self.versions["release"] = BROKEN
        for name, (state, later) in cases.items():
            for force in (False, True):
                with self.subTest(state=name, force=force):
                    self.state, self.now = copy.deepcopy(state), START + later
                    self.launch(dry_run=True, force=force)
                    self.assertEqual(self.stages, [])
                    self.assertEqual(self.commands, [])
                    self.assertEqual(self.state, state)
                    self.assertEqual(list(self.work.rglob("*.md")), [])


class StateFileTest(WatcherCase):
    """Запуск целиком: код выхода и state.json на диске."""

    def main(self, *args: str) -> int:
        """Запустить наблюдателя с аргументами; вернуть код выхода."""
        self.stages, self.commands = [], []
        captured = io.StringIO()
        argv = ["watch_firmware.py", "--work", str(self.work), *args]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            try:
                watcher.main()
                code = 0
            except SystemExit as stop:
                code = stop.code or 0
        self.output = captured.getvalue()
        return code

    def saved(self) -> bytes:
        return (self.work / "state.json").read_bytes()

    def test_state_file_survives_a_red_run(self) -> None:
        self.assertEqual(self.main("--targets", "release"), 0)
        self.versions["release"], self.broken_stage = BROKEN, "build"
        self.now += HOUR
        self.assertEqual(self.main("--targets", "release"), 2)
        self.assertEqual(json.loads(self.saved())["release"]["failed_commit"], BROKEN["commit"])

        # по изменению файла workflow решает, писать ли кэш: тихий запуск его не трогает
        before = self.saved()
        self.now += HOUR
        self.assertEqual(self.main("--targets", "release"), 0)
        self.assertEqual(self.stages, [])
        self.assertEqual(self.saved(), before)

        self.now += DAY
        self.assertEqual(self.main("--targets", "release"), 2)
        self.assertNotEqual(self.saved(), before)

    def test_repeated_network_failure_keeps_the_file(self) -> None:
        self.broken_stage = "sync"
        self.assertEqual(self.main("--targets", "release"), 2)
        before = self.saved()
        self.now += HOUR
        self.assertEqual(self.main("--targets", "release"), 2)
        self.assertEqual(self.saved(), before)

    def test_one_unavailable_target_does_not_stop_the_other(self) -> None:
        self.versions["dev"] = urllib.error.URLError("нет сети")
        self.assertEqual(self.main("--targets", "dev,release"), 2)
        self.assertEqual(json.loads(self.saved())["release"]["commit"], OLD["commit"])


if __name__ == "__main__":
    unittest.main()
