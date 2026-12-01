"""Tests for audio_source.py: the AudioSource interface, the legacy-module
adapter, SourceFactory, and class-style plugins loaded through bot.py."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import audio_source
import bot
from audio_source import (
    AudioSource, ModuleSource, ScanPolicy, SourceFactory,
    DEFAULT_SCAN_START_MHZ, DEFAULT_SCAN_END_MHZ, DEFAULT_SCAN_MAX_SPAN_MHZ,
)


class DummySource(AudioSource):
    SOURCE_TYPE = "dummy"
    DESCRIPTION = "Dummy"

    def discover(self):
        return [{"device": "d0"}]

    def build_command(self, instance, frequency, fifo_pipe):
        return f"echo {frequency} >> {fifo_pipe}"


class TestAudioSourceDefaults:
    def test_description_falls_back_to_type(self):
        class NoDesc(AudioSource):
            SOURCE_TYPE = "nodesc"
        assert NoDesc().description == "nodesc"

    def test_description_and_type_properties(self):
        s = DummySource()
        assert (s.source_type, s.description) == ("dummy", "Dummy")

    def test_base_discover_is_empty_and_build_command_not_implemented(self):
        assert AudioSource().discover() == []
        with pytest.raises(NotImplementedError):
            AudioSource().build_command({}, "94.9M", "/tmp/p")

    def test_required_packages_default_empty(self):
        assert list(DummySource().required_packages) == []

    def test_has_probe_false_unless_overridden(self):
        assert DummySource().has_probe() is False

        class Probing(DummySource):
            def probe_signal(self, instance):
                return ("signal", "ok")
        assert Probing().has_probe() is True

    def test_base_probe_signal_raises(self):
        with pytest.raises(NotImplementedError):
            DummySource().probe_signal({})

    def test_get_action_requires_listing_and_callable(self):
        class Scanner(DummySource):
            SUPPORTED_ACTIONS = ["scan_range"]

            def scan_range(self, *a, **k):
                return "scanned"
        assert Scanner().get_action("scan_range")() == "scanned"
        assert DummySource().get_action("scan_range") is None  # not listed

        class ListedButMissing(DummySource):
            SUPPORTED_ACTIONS = ["scan_range"]
        assert ListedButMissing().get_action("scan_range") is None  # listed, not implemented

    def test_scan_policy_defaults_and_overrides(self):
        assert DummySource().scan_policy() == ScanPolicy(
            DEFAULT_SCAN_START_MHZ, DEFAULT_SCAN_END_MHZ, DEFAULT_SCAN_MAX_SPAN_MHZ)

        class Air(DummySource):
            SCAN_DEFAULT_START_MHZ = 118.0
            SCAN_DEFAULT_END_MHZ = 137.0
            SCAN_MAX_SPAN_MHZ = 20.0
        assert Air().scan_policy() == ScanPolicy(118.0, 137.0, 20.0)


class TestModuleSourceAdapter:
    def _module(self, **extra):
        base = dict(
            SOURCE_TYPE="legacy", DESCRIPTION="Legacy",
            discover=lambda: [{"device": "x"}],
            build_command=lambda instance, frequency, fifo_pipe: f"cmd {frequency} {fifo_pipe}",
        )
        base.update(extra)
        return SimpleNamespace(**base)

    def test_basic_delegation(self):
        s = ModuleSource(self._module())
        assert s.source_type == "legacy" and s.description == "Legacy"
        assert s.discover() == [{"device": "x"}]
        assert s.build_command({}, "94.9M", "/p") == "cmd 94.9M /p"

    def test_explicit_type_wins_and_description_defaults_to_it(self):
        s = ModuleSource(SimpleNamespace(), "keyed")
        assert s.source_type == "keyed" and s.description == "keyed"

    def test_module_property_and_required_packages_default(self):
        mod = self._module()
        s = ModuleSource(mod)
        assert s.module is mod
        assert s.required_packages == []

    def test_required_packages_passed_through_raw(self):
        assert ModuleSource(self._module(REQUIRED_PACKAGES="oops")).required_packages == "oops"

    def test_probe_detection_and_call(self):
        assert ModuleSource(self._module()).has_probe() is False
        s = ModuleSource(self._module(probe_signal=lambda inst: ("signal", "hi")))
        assert s.has_probe() and s.probe_signal({}) == ("signal", "hi")

    def test_get_action(self):
        mod = self._module(SUPPORTED_ACTIONS=["scan_range"], scan_range=lambda: 1)
        assert ModuleSource(mod).get_action("scan_range")() == 1
        assert ModuleSource(self._module()).get_action("scan_range") is None
        assert ModuleSource(self._module(SUPPORTED_ACTIONS=["scan_range"])).get_action("scan_range") is None

    def test_scan_policy_from_module_or_defaults(self):
        assert ModuleSource(self._module()).scan_policy() == ScanPolicy()
        mod = self._module(SCAN_DEFAULT_START_MHZ=1.0, SCAN_DEFAULT_END_MHZ=2.0, SCAN_MAX_SPAN_MHZ=3.0)
        assert ModuleSource(mod).scan_policy() == ScanPolicy(1.0, 2.0, 3.0)



class TestSourceFactory:
    def test_create_legacy_module_gives_adapter(self):
        mod = SimpleNamespace(SOURCE_TYPE="legacy")
        assert isinstance(SourceFactory.create(mod), ModuleSource)

    def test_create_native_class(self):
        mod = SimpleNamespace(SOURCE_CLASS=DummySource)
        src = SourceFactory.create(mod)
        assert isinstance(src, DummySource)

    def test_non_audiosource_source_class_is_ignored(self):
        mod = SimpleNamespace(SOURCE_TYPE="x", SOURCE_CLASS=object)
        assert SourceFactory.source_class(mod) is None
        assert isinstance(SourceFactory.create(mod), ModuleSource)

    def test_bare_magicmock_is_treated_as_legacy(self):
        # A bare MagicMock auto-creates SOURCE_CLASS as a MagicMock, which must not be mistaken for a class.
        assert isinstance(SourceFactory.wrap(MagicMock(), "m"), ModuleSource)

    def test_wrap_is_idempotent(self):
        src = DummySource()
        assert SourceFactory.wrap(src) is src


NATIVE_PLUGIN = '''
from audio_source import AudioSource

class Tone(AudioSource):
    SOURCE_TYPE = "native_tone"
    DESCRIPTION = "Native Tone"
    REQUIRED_PACKAGES = ["ffmpeg"]
    def discover(self):
        return [{"device": "t0"}]
    def build_command(self, instance, frequency, fifo_pipe):
        return "echo native >> " + fifo_pipe

SOURCE_CLASS = Tone
'''


class TestNativePluginEndToEnd:
    def _dir(self, tmp_path, **files):
        d = tmp_path / "sources"
        d.mkdir()
        for name, code in files.items():
            (d / name).write_text(code)
        return str(d)

    def test_native_plugin_loads_discovers_and_spawns(self, tmp_path):
        d = self._dir(tmp_path, **{"native.py": NATIVE_PLUGIN})
        with patch("bot.SOURCES_DIR", d):
            modules = bot.load_source_modules()
            assert "native_tone" in modules
            catalog = bot.discover_hardware_profile(modules)
            entry = next(e for e in catalog if e["type"] == "native_tone")
            assert entry["description"] == "Native Tone" and entry["device"] == "t0"
            assert bot.collect_required_packages(modules) == {"ffmpeg": {"native_tone"}}

            with patch.object(bot, "stop_active_hardware_process"), \
                 patch("bot.subprocess.Popen", return_value=MagicMock()) as popen, \
                 patch("bot.CAPTURE_LOG_FILE", str(tmp_path / "capture.log")), \
                 patch("bot.FIFO_PIPE", "/tmp/fp"):
                bot.spawn_hardware_capture_stream(entry)
            assert popen.call_args[0][0] == "echo native >> /tmp/fp"

    def test_bad_source_class_is_skipped(self, tmp_path, capsys):
        d = self._dir(tmp_path, **{"bad.py": "SOURCE_CLASS = object\nSOURCE_TYPE='bad'\n"})
        with patch("bot.SOURCES_DIR", d):
            assert bot.load_source_modules() == {}
        assert "isn't an AudioSource subclass" in capsys.readouterr().out

    def test_native_class_without_type_is_skipped(self, tmp_path, capsys):
        code = ("from audio_source import AudioSource\n"
                "class T(AudioSource):\n    pass\nSOURCE_CLASS = T\n")
        d = self._dir(tmp_path, **{"notype.py": code})
        with patch("bot.SOURCES_DIR", d):
            assert bot.load_source_modules() == {}
        assert "no valid SOURCE_TYPE" in capsys.readouterr().out

    def test_empty_build_command_uses_fallback_tone(self, tmp_path):
        class EmptyCmd(DummySource):
            def build_command(self, *a, **k):
                return ""
        mod = SimpleNamespace(SOURCE_CLASS=EmptyCmd)
        with patch.object(bot, "load_source_modules", return_value={"dummy": mod}), \
             patch.object(bot, "stop_active_hardware_process"), \
             patch("bot.subprocess.Popen", return_value=MagicMock()) as popen, \
             patch("bot.CAPTURE_LOG_FILE", str(tmp_path / "capture.log")), \
             patch("bot.FIFO_PIPE", "/tmp/fp"):
            bot.spawn_hardware_capture_stream({"type": "dummy"})
        assert "ffmpeg" in popen.call_args[0][0]
