"""Dialogs and screen routing when the PIAB vMix preset file is missing."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox

from app.controller import PiabController
from app.controller.lock import AppLock
from app.controller.paths import DEFAULT_VMIX_PRESET_NAME, expected_vmix_preset_path
from app.controller.preflight import check_vmix_preset
from app.controller.types import PreflightCheck, PreflightReport
from app.gui.dialogs import manual_vmix_preset_prompt, missing_vmix_preset_notice
from app.gui.session_context import SessionContext
from app.gui.views.preflight_screen import PreflightScreen
from app.gui.views.recording_screens import VmixPresetScreen


class VmixPresetDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_launch_notice_names_preset_and_has_only_continue(self) -> None:
        path = expected_vmix_preset_path()
        box = missing_vmix_preset_notice(None, path)
        self.addCleanup(box.deleteLater)
        labels = [button.text() for button in box.buttons()]
        self.assertEqual(labels, ["Continue"])
        self.assertIsNone(box.button(QMessageBox.StandardButton.Ok))
        self.assertIsNone(box.button(QMessageBox.StandardButton.Cancel))
        self.assertIn(str(path), box.text())
        self.assertIn(path.name, box.text())
        self.assertIn(
            "supply a preset manually before recording begins",
            box.informativeText(),
        )
        self.assertEqual(box.icon(), QMessageBox.Icon.Information)

    def test_recording_prompt_offers_continue_and_back(self) -> None:
        path = expected_vmix_preset_path()
        box = manual_vmix_preset_prompt(None, path)
        self.addCleanup(box.deleteLater)
        buttons = {button.text(): button for button in box.buttons()}
        self.assertEqual(set(buttons), {"Continue", "Back"})
        self.assertIs(box.defaultButton(), buttons["Continue"])
        self.assertIs(box.escapeButton(), buttons["Back"])
        self.assertIn(str(path), box.text())
        self.assertIn("manually load one now and click Continue", box.informativeText())
        self.assertIn("click Back and get assistance", box.informativeText())

    def test_preflight_notice_does_not_disable_continue(self) -> None:
        screen = PreflightScreen(object())
        self.addCleanup(screen.deleteLater)
        report = PreflightReport(
            checks=[
                PreflightCheck(
                    "vmix_preset",
                    "warn",
                    f"vMix preset was not found: {expected_vmix_preset_path()}",
                ),
                PreflightCheck("ffmpeg", "ok", "ffmpeg and ffprobe found."),
            ]
        )
        with patch(
            "app.gui.views.preflight_screen.inform_missing_vmix_preset"
        ) as notice:
            screen._on_report(report)
        notice.assert_called_once()
        shown = notice.call_args.args[1]
        self.assertEqual(shown, expected_vmix_preset_path())
        self.assertTrue(screen._continue.isEnabled())
        self.assertIn("Recording is available.", screen._summary.text())

    def test_preflight_skips_notice_when_preset_is_present(self) -> None:
        screen = PreflightScreen(object())
        self.addCleanup(screen.deleteLater)
        report = PreflightReport(
            checks=[PreflightCheck("vmix_preset", "ok", "Preset found: preset.vmix")]
        )
        with patch(
            "app.gui.views.preflight_screen.inform_missing_vmix_preset"
        ) as notice:
            screen._on_report(report)
        notice.assert_not_called()


class VmixPresetScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _screen(self) -> tuple[VmixPresetScreen, PiabController, SessionContext]:
        root = Path(self._tmp.name)  # type: ignore[attr-defined]
        controller = PiabController(
            scan_root=root,
            work_root=root / "work",
            lock=AppLock(root / "lock.json"),
        )
        screen = VmixPresetScreen(controller)
        ctx = SessionContext(entry_path="record")
        screen.bind_context(lambda: ctx)
        return screen, controller, ctx

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_continue_skips_open_and_goes_to_camera_setup(self) -> None:
        screen, controller, ctx = self._screen()
        self.addCleanup(screen.deleteLater)
        seen: list[str] = []
        screen.navigate.connect(seen.append)
        with (
            patch(
                "app.gui.views.recording_screens.find_vmix_preset",
                return_value=None,
            ),
            patch(
                "app.gui.views.recording_screens.confirm_manual_vmix_preset",
                return_value=True,
            ),
            patch.object(controller, "open_vmix_preset_step") as opener,
            patch("app.gui.views.recording_screens.raise_app_window"),
        ):
            screen.on_enter()
        opener.assert_not_called()
        self.assertEqual(seen, ["B3"])
        self.assertTrue(ctx.manual_vmix_preset)
        self.assertTrue(controller._manual_vmix_preset)

    def test_back_returns_to_previous_vmix_screen(self) -> None:
        screen, controller, ctx = self._screen()
        self.addCleanup(screen.deleteLater)
        seen: list[str] = []
        screen.navigate.connect(seen.append)
        with (
            patch(
                "app.gui.views.recording_screens.find_vmix_preset",
                return_value=None,
            ),
            patch(
                "app.gui.views.recording_screens.confirm_manual_vmix_preset",
                return_value=False,
            ),
            patch.object(controller, "open_vmix_preset_step") as opener,
        ):
            screen.on_enter()
        opener.assert_not_called()
        self.assertEqual(seen, ["B1"])
        self.assertTrue(ctx.skip_vmix_auto_advance)
        self.assertFalse(ctx.manual_vmix_preset)
        self.assertFalse(controller._manual_vmix_preset)

    def test_already_recorded_and_resume_do_not_prompt(self) -> None:
        for entry in ("already_recorded", "resume"):
            with self.subTest(entry=entry):
                screen, _controller, ctx = self._screen()
                self.addCleanup(screen.deleteLater)
                ctx.entry_path = entry
                with (
                    patch(
                        "app.gui.views.recording_screens.find_vmix_preset",
                        return_value=None,
                    ),
                    patch(
                        "app.gui.views.recording_screens.confirm_manual_vmix_preset"
                    ) as prompt,
                    patch(
                        "app.gui.views.recording_screens.start_callable_worker"
                    ) as start,
                ):
                    screen.on_enter()
                prompt.assert_not_called()
                start.assert_called()

    def test_found_preset_auto_opens_without_prompt(self) -> None:
        screen, _controller, _ctx = self._screen()
        self.addCleanup(screen.deleteLater)
        found = expected_vmix_preset_path()
        with (
            patch(
                "app.gui.views.recording_screens.find_vmix_preset",
                return_value=found,
            ),
            patch(
                "app.gui.views.recording_screens.confirm_manual_vmix_preset"
            ) as prompt,
            patch("app.gui.views.recording_screens.start_callable_worker") as start,
        ):
            screen.on_enter()
        prompt.assert_not_called()
        start.assert_called()

    def test_preset_restored_after_launch_auto_opens(self) -> None:
        """A launch-time miss must not stick if the file is back before recording."""
        screen, controller, ctx = self._screen()
        self.addCleanup(screen.deleteLater)
        configs = Path(self._tmp.name) / "vMix Configs"
        configs.mkdir()
        preset = configs / DEFAULT_VMIX_PRESET_NAME
        with patch("app.controller.paths.DEFAULT_VMIX_PRESET_DIRS", (configs,)):
            launch = check_vmix_preset()
            self.assertNotEqual(launch.status, "ok")
            self.assertFalse(preset.exists())
            preset.write_text("preset", encoding="utf-8")
            with (
                patch(
                    "app.gui.views.recording_screens.confirm_manual_vmix_preset"
                ) as prompt,
                patch(
                    "app.gui.views.recording_screens.start_callable_worker"
                ) as start,
            ):
                screen.on_enter()
        prompt.assert_not_called()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[1], controller.open_vmix_preset_step)
        self.assertFalse(ctx.manual_vmix_preset)
        self.assertFalse(controller._manual_vmix_preset)


if __name__ == "__main__":
    unittest.main()
