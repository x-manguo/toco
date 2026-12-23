"""Toco tool layer: localization, text input, actions, and read-only forensic tools."""

from toco.tools.actions import ActionTools
from toco.tools.hooks import NoopPreTapCheck, PreTapCheck, PreTapCheckResult
from toco.tools.locate import (
    CoordLocatorBackend,
    Decision1LocatorBackend,
    LocalModelLocatorStub,
    LocateResult,
    LocatorBackend,
    LocatorRegistry,
    OcrLocatorStub,
)
from toco.tools.readonly import ReadonlyTools
from toco.tools.recorder import RunRecorder
from toco.tools.text_input import (
    ClipboardBridgeStrategy,
    ClipboardCtrlVStrategy,
    GboardChipStrategy,
    TextInputContext,
    TextInputMethod,
    TextInputOutcome,
    TextInputRegistry,
    TextInputStrategy,
    TypingStrategyStub,
)

__all__ = [
    "ActionTools",
    "ClipboardBridgeStrategy",
    "ClipboardCtrlVStrategy",
    "CoordLocatorBackend",
    "Decision1LocatorBackend",
    "GboardChipStrategy",
    "LocalModelLocatorStub",
    "LocateResult",
    "LocatorBackend",
    "LocatorRegistry",
    "NoopPreTapCheck",
    "OcrLocatorStub",
    "PreTapCheck",
    "PreTapCheckResult",
    "ReadonlyTools",
    "RunRecorder",
    "TextInputContext",
    "TextInputMethod",
    "TextInputOutcome",
    "TextInputRegistry",
    "TextInputStrategy",
    "TypingStrategyStub",
]
