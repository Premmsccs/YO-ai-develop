"""
logger.py — Centralized logging for G-Nani AI Backend
──────────────────────────────────────────────────────
• Logs to console  (colorized)
• Logs to logs/app.log  (rotating, 5 MB × 5 backups)
• Provides a log_tokens() helper for Gemini token tracking
"""

import logging
import logging.handlers
from pathlib import Path
from app.core.config import settings

# ─── Log file path ───────────────────────────────────────────
# Pointing to logs directory in the project root
ROOT_DIR = Path(__file__).parent.parent.parent
LOG_DIR  = ROOT_DIR / "logs"
LOG_FILE = LOG_DIR / "app.log"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# ─── Log level ──────────────────────
LOG_LEVEL = logging.INFO # Default

# ─── Formatters ──────────────────────────────────────────────
FILE_FORMAT    = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
CONSOLE_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"

DATE_FMT = "%Y-%m-%d %H:%M:%S"

# ─── ANSI color codes for console ────────────────────────────
_COLORS = {
    "DEBUG":    "\033[36m",   # Cyan
    "INFO":     "\033[32m",   # Green
    "WARNING":  "\033[33m",   # Yellow
    "ERROR":    "\033[31m",   # Red
    "CRITICAL": "\033[35m",   # Magenta
    "RESET":    "\033[0m",
}

class ColorFormatter(logging.Formatter):
    """Adds ANSI color to the levelname in console output."""
    def format(self, record):
        color  = _COLORS.get(record.levelname, _COLORS["RESET"])
        reset  = _COLORS["RESET"]
        record.levelname = f"{color}{record.levelname}{reset}"
        return super().format(record)


# ─── Root logger setup (runs once) ───────────────────────────
_root = logging.getLogger("gnani")
_root.setLevel(LOG_LEVEL)

if not _root.handlers:
    # ── Console handler ──
    _console_handler = logging.StreamHandler()
    _console_handler.setLevel(LOG_LEVEL)
    _console_handler.setFormatter(
        ColorFormatter(CONSOLE_FORMAT, datefmt=DATE_FMT)
    )
    _root.addHandler(_console_handler)

    # ── Rotating file handler ──
    _file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,   # 5 MB per file
        backupCount=5,               # keep last 5 rotations
        encoding="utf-8",
    )
    _file_handler.setLevel(logging.DEBUG)  # always capture DEBUG to file
    _file_handler.setFormatter(
        logging.Formatter(FILE_FORMAT, datefmt=DATE_FMT)
    )
    _root.addHandler(_file_handler)


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the 'gnani' namespace."""
    return _root.getChild(name.split(".")[-1])


# ─── Token tracking helper ───────────────────────────────────
_token_logger = get_logger("tokens")

def log_tokens(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int = 0,
    session_id: str = "",
    question: str = "",
):
    """
    Emit a structured token-usage log line.
    """
    total = total_tokens or (input_tokens + output_tokens)
    q_short = (question[:60] + "…") if len(question) > 60 else question
    parts = [
        f"[TOKENS] model={model}",
        f"in={input_tokens}",
        f"out={output_tokens}",
        f"total={total}",
    ]
    if session_id:
        parts.append(f"session={session_id}")
    if q_short:
        parts.append(f'q="{q_short}"')
    _token_logger.info(" | ".join(parts))
