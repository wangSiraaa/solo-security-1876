"""fwstack：完全离线的固件栈检查与装板工具（仅依赖 Python 标准库）。"""
from .analyzer import analyze
from .deliver import build_config, load_config, save_config, verify_fingerprints
from .handover import (
    AlarmLedger,
    AlarmReceipt,
    CourseSession,
    HandoverError,
    ReviewManager,
    RestartVoucher,
    receipts_from_replay,
    run_scenario,
)
from .interpreter import ReplayError, replay
from .parser import parse_board_file, parse_program_file

__all__ = [
    "analyze",
    "build_config",
    "load_config",
    "save_config",
    "verify_fingerprints",
    "replay",
    "ReplayError",
    "parse_board_file",
    "parse_program_file",
    "AlarmLedger",
    "AlarmReceipt",
    "CourseSession",
    "ReviewManager",
    "RestartVoucher",
    "HandoverError",
    "receipts_from_replay",
    "run_scenario",
]
