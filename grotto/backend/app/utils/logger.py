"""
logger.py

Colored console logging. Docker keeps the output.

Example:
    from app.utils.logger import setup_logger

    # Create a logger for your module
    logger = setup_logger(__name__)

    # Use standard logging methods
    logger.debug("Debugging information")
    logger.info("General information")
    logger.warning("Warning message")
    logger.error("Error occurred", exc_info=True)

"""

import logging
import sys

from app.config import CURRENT_LOGGING_CONFIG


class CustomFormatter(logging.Formatter):
    """
    Custom formatter with ANSI color codes for console output.

    Applies different colors to log messages based on severity level:
    - DEBUG: Grey
    - INFO: Blue
    - WARNING: Yellow
    - ERROR: Red
    - CRITICAL: Bold Red
    """

    # Color codes
    grey = "\x1b[38;21m"
    blue = "\x1b[38;5;39m"
    yellow = "\x1b[38;5;226m"
    red = "\x1b[38;5;196m"
    bold_red = "\x1b[31;1m"
    reset = "\x1b[0m"

    format_str = (
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s (%(filename)s:%(lineno)d)"
    )

    FORMATS = {
        logging.DEBUG: grey + format_str + reset,
        logging.INFO: blue + format_str + reset,
        logging.WARNING: yellow + format_str + reset,
        logging.ERROR: red + format_str + reset,
        logging.CRITICAL: bold_red + format_str + reset,
    }

    def format(self, record):
        """
        Format a log record with appropriate color coding.

        Args:
            record: LogRecord instance to format.

        Returns:
            Formatted and colored log string.
        """
        log_fmt = self.FORMATS.get(record.levelno)
        formatter = logging.Formatter(log_fmt, datefmt="%Y-%m-%d %H:%M:%S")
        return formatter.format(record)


def setup_logger(
    name: str,
    log_level: str = CURRENT_LOGGING_CONFIG["log_level"],
) -> logging.Logger:
    """
    Set up a logger with colored console output.

    Args:
        name: Name of the logger (typically __name__ from calling module).
        log_level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
                   Defaults to value from application config.

    Returns:
        Configured Logger instance ready for use.
    """
    # Create logger
    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, log_level.upper()))

    # Remove existing handlers
    logger.handlers = []

    # Console Handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(CustomFormatter())
    logger.addHandler(console_handler)

    return logger
