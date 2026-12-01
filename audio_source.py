"""Audio source abstraction + factory.

bot.py talks to every audio source through the :class:`AudioSource`
interface defined here, and never reaches into a plugin module with
``getattr(module, "SOME_NAME", default)`` itself. Two kinds of plugin file
in SOURCES_DIR are supported side by side:

1. **Legacy / module-style** (all the files that ship today). A flat file
   exposing SOURCE_TYPE, DESCRIPTION, discover(), build_command() and,
   optionally, probe_signal(), REQUIRED_PACKAGES, SUPPORTED_ACTIONS,
   scan_range() and SCAN_* constants. :class:`ModuleSource` adapts these to
   :class:`AudioSource` unchanged -- no existing plugin has to be edited.

2. **Class-style.** A file that defines a subclass of :class:`AudioSource`
   and points to it with a module-level ``SOURCE_CLASS = MySource``. It only
   overrides what it needs; everything else comes from the defaults here.

:class:`SourceFactory` is the single place that turns "whatever a plugin
file exposes" into an :class:`AudioSource`.
"""

from dataclasses import dataclass


# Frequency-scan policy used when a source doesn't declare its own. These
# are only *defaults* for sources that support the "scan_range" action but
# don't say what band to sweep; they live here (not in bot.py) so bot.py
# has no band-specific numbers in it.
DEFAULT_SCAN_START_MHZ = 88.0
DEFAULT_SCAN_END_MHZ = 108.0
DEFAULT_SCAN_MAX_SPAN_MHZ = 60.0


@dataclass(frozen=True)
class ScanPolicy:
    """Band limits a source wants applied to a bare `channel scan` request."""
    start_mhz: float = DEFAULT_SCAN_START_MHZ
    end_mhz: float = DEFAULT_SCAN_END_MHZ
    max_span_mhz: float = DEFAULT_SCAN_MAX_SPAN_MHZ


class AudioSource:
    """Base class / interface for an audio source.

    Subclasses must set SOURCE_TYPE and implement discover() and
    build_command() (a shell pipeline that writes raw s16le/48kHz/stereo PCM
    to the FIFO). bot.py is the only thing that launches that pipeline, so
    its stderr capture, watchdog and process-group teardown apply to every
    source the same way.
    """

    SOURCE_TYPE: str = ""
    DESCRIPTION: str = ""
    # Declarative only -- bot.py is the only thing that ever installs
    # anything, and only for names on the admin allowlist.
    REQUIRED_PACKAGES = ()
    # Optional actions this source supports (e.g. "scan_range"). An action
    # is only offered if it is listed here AND a callable of that name
    # exists on the source.
    SUPPORTED_ACTIONS = ()
    SCAN_DEFAULT_START_MHZ = DEFAULT_SCAN_START_MHZ
    SCAN_DEFAULT_END_MHZ = DEFAULT_SCAN_END_MHZ
    SCAN_MAX_SPAN_MHZ = DEFAULT_SCAN_MAX_SPAN_MHZ

    # -- identity / metadata -------------------------------------------------
    @property
    def source_type(self) -> str:
        return self.SOURCE_TYPE

    @property
    def description(self) -> str:
        return self.DESCRIPTION or self.SOURCE_TYPE

    @property
    def required_packages(self):
        return self.REQUIRED_PACKAGES

    # -- required behavior ---------------------------------------------------
    def discover(self) -> list:
        """One dict per currently-available instance ([] if none). Must not
        raise; the caller treats a raise as 'unavailable for this scan'."""
        return []

    def build_command(self, instance: dict, frequency: str, fifo_pipe: str) -> str:
        """Shell pipeline that writes raw PCM into fifo_pipe."""
        raise NotImplementedError(f"{type(self).__name__} must implement build_command()")

    # -- optional capabilities ----------------------------------------------
    def has_probe(self) -> bool:
        """True if this source can tell whether an instance is receiving
        live signal (see probe_signal)."""
        return type(self).probe_signal is not AudioSource.probe_signal

    def probe_signal(self, instance: dict) -> tuple:
        """Returns (status, detail); status is 'signal' / 'silent' /
        'error'. Only called if has_probe() is True."""
        raise NotImplementedError

    def get_action(self, name: str):
        """Returns the callable implementing optional action `name`, or
        None if this source doesn't list it in SUPPORTED_ACTIONS or doesn't
        actually provide it."""
        if name not in (self.SUPPORTED_ACTIONS or ()):
            return None
        fn = getattr(self, name, None)
        return fn if callable(fn) else None

    def scan_policy(self) -> ScanPolicy:
        return ScanPolicy(self.SCAN_DEFAULT_START_MHZ, self.SCAN_DEFAULT_END_MHZ, self.SCAN_MAX_SPAN_MHZ)


class ModuleSource(AudioSource):
    """Adapts a legacy module-style plugin to the AudioSource interface.

    Every lookup mirrors what bot.py used to do inline with getattr() and a
    default, so behavior for existing plugins is unchanged.
    """

    def __init__(self, module, source_type: str = None):
        self._module = module
        self._source_type = source_type or getattr(module, "SOURCE_TYPE", None) or ""

    @property
    def module(self):
        return self._module

    @property
    def source_type(self) -> str:
        return self._source_type

    @property
    def description(self) -> str:
        return getattr(self._module, "DESCRIPTION", self._source_type)

    @property
    def required_packages(self):
        return getattr(self._module, "REQUIRED_PACKAGES", [])

    def discover(self) -> list:
        return self._module.discover()

    def build_command(self, instance: dict, frequency: str, fifo_pipe: str) -> str:
        return self._module.build_command(instance, frequency=frequency, fifo_pipe=fifo_pipe)

    def has_probe(self) -> bool:
        return callable(getattr(self._module, "probe_signal", None))

    def probe_signal(self, instance: dict) -> tuple:
        return self._module.probe_signal(instance)

    def get_action(self, name: str):
        if name not in (getattr(self._module, "SUPPORTED_ACTIONS", None) or ()):
            return None
        fn = getattr(self._module, name, None)
        return fn if callable(fn) else None

    def scan_policy(self) -> ScanPolicy:
        return ScanPolicy(
            getattr(self._module, "SCAN_DEFAULT_START_MHZ", DEFAULT_SCAN_START_MHZ),
            getattr(self._module, "SCAN_DEFAULT_END_MHZ", DEFAULT_SCAN_END_MHZ),
            getattr(self._module, "SCAN_MAX_SPAN_MHZ", DEFAULT_SCAN_MAX_SPAN_MHZ),
        )


class SourceFactory:
    """Turns whatever a plugin file exposes into an AudioSource."""

    @staticmethod
    def source_class(module):
        """The AudioSource subclass a module declares via SOURCE_CLASS, or
        None if it is a legacy module-style plugin (or declares something
        that isn't an AudioSource subclass)."""
        cls = getattr(module, "SOURCE_CLASS", None)
        if isinstance(cls, type) and issubclass(cls, AudioSource):
            return cls
        return None

    @staticmethod
    def create(module, source_type: str = None) -> AudioSource:
        """Builds a fresh AudioSource for a plugin module: an instance of
        its SOURCE_CLASS if it declares one, otherwise a ModuleSource
        adapter around the legacy module."""
        cls = SourceFactory.source_class(module)
        if cls is not None:
            return cls()
        return ModuleSource(module, source_type)

    @staticmethod
    def wrap(obj, source_type: str = None) -> AudioSource:
        """Idempotent create(): an AudioSource passes straight through, a
        plugin module is converted. Lets callers accept either."""
        if isinstance(obj, AudioSource):
            return obj
        return SourceFactory.create(obj, source_type)
