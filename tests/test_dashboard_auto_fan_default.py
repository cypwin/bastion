"""Auto-fan defaults ON, and stays overridable.

The CPU-triggered fan curve used to start disabled, so the thermal protection
sat idle until someone happened to find ``[f]``. It now starts enabled: the
capability is already gated behind deliberate system setup — ``scripts/`` from
a source install, nvidia-settings, X11, and either sudo NOPASSWD or Coolbits —
so anyone it can affect has opted in at the OS level, and ``_check_auto_fan``
returns immediately for everyone else.

These tests pin the three properties that make that safe: the default is on,
``--no-auto-fan`` turns it off, and an unavailable backend is still a hard
no-op regardless of the flag.
"""

from __future__ import annotations

from unittest.mock import patch

from bastion.dashboard.app import BastionDashboard


class TestDefault:
    def test_auto_fan_is_enabled_by_default(self) -> None:
        assert BastionDashboard()._auto_fan_enabled is True

    def test_explicit_false_is_respected(self) -> None:
        assert BastionDashboard(auto_fan=False)._auto_fan_enabled is False

    def test_no_speed_is_applied_before_the_first_poll(self) -> None:
        """Enabled != engaged. The curve still has to be driven by a reading."""
        app = BastionDashboard()
        assert app._auto_fan_speed is None
        assert app._auto_fan_state == "idle"


class TestCliFlag:
    @staticmethod
    def _parsed(argv: list[str]):
        import argparse

        from bastion.dashboard import main

        captured: dict[str, object] = {}

        class _StopError(Exception):
            pass

        def _fake_dashboard(**kwargs):
            captured.update(kwargs)
            raise _StopError

        with patch("bastion.dashboard.app.BastionDashboard", _fake_dashboard):
            try:
                main(argv)
            except _StopError:
                pass
            except argparse.ArgumentError:  # pragma: no cover
                raise
        return captured

    def test_default_argv_enables_auto_fan(self) -> None:
        assert self._parsed([]).get("auto_fan") is True

    def test_no_auto_fan_disables_it(self) -> None:
        assert self._parsed(["--no-auto-fan"]).get("auto_fan") is False


class TestUnavailableBackendIsStillANoOp:
    def test_check_auto_fan_returns_when_control_unavailable(self) -> None:
        """The default must not reach the fan hardware path on a machine that
        cannot drive fans — that is what makes defaulting ON acceptable."""
        app = BastionDashboard()
        with patch(
            "bastion.dashboard.app.fan_control_available", return_value=False
        ), patch.object(app, "_apply_auto_fan") as apply_mock:
            app._check_auto_fan({"gpu": {"temperature_c": 95}})
        apply_mock.assert_not_called()
