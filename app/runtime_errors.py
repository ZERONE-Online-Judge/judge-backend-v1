"""Public reason codes only. Output from the submitted program is untrusted."""

import re

# Always return a constant, never a line of stderr, a value or a file name.
_EXCEPTIONS = {name: name for name in (
    "IndexError", "KeyError", "ZeroDivisionError", "ValueError", "TypeError",
    "NameError", "UnboundLocalError", "AttributeError", "RecursionError",
    "EOFError", "OverflowError", "ImportError", "ModuleNotFoundError",
    "FileNotFoundError", "AssertionError", "SyntaxError", "MemoryError",
    "RangeError", "ReferenceError", "NullPointerException", "ArithmeticException",
    "IndexOutOfBoundsException", "ArrayIndexOutOfBoundsException",
    "StringIndexOutOfBoundsException", "NumberFormatException",
    "InputMismatchException", "NoSuchElementException", "StackOverflowError",
    "IllegalArgumentException", "NullReferenceException", "IndexOutOfRangeException",
    "DivideByZeroException", "FormatException", "OverflowException",
    "std::out_of_range", "std::invalid_argument", "std::bad_alloc", "std::length_error",
)}
_SIGNALS = {
    "6": "SIGABRT", "7": "SIGBUS", "8": "SIGFPE", "11": "SIGSEGV",
    "4": "SIGILL", "13": "SIGPIPE",
}
_SIGNATURES = (
    ("Segmentation fault", "SIGSEGV"),
    ("Floating point exception", "SIGFPE"),
    ("Bus error", "SIGBUS"),
    ("thread 'main' panicked at", "Panic"),
    ("panic: runtime error: index out of range", "OutOfBounds"),
    ("panic: runtime error: integer divide by zero", "DivisionByZero"),
    ("panic: runtime error: invalid memory address", "NullPointerException"),
    ("index out of bounds:", "OutOfBounds"),
    ("attempt to divide by zero", "DivisionByZero"),
    ("fatal error: stack overflow", "StackOverflowError"),
    ("free(): double free", "DoubleFree"),
    ("free(): invalid pointer", "InvalidPointer"),
)
_CODES = frozenset(_EXCEPTIONS) | set(_SIGNALS.values()) | {code for _, code in _SIGNATURES}
_EXCEPTION = re.compile(
    r'^(?:Exception in thread "[^"]*" |Caused by: |Unhandled exception\. )?'
    r'(?:(?:java\.(?:lang|util)|kotlin|System)\.)?([A-Za-z]+)(?::|$)'
)
_CPP = re.compile(r"^terminate called after throwing an instance of ['‘](std::[a-z_]+)['’]")
_SIGNAL = re.compile(r"^(?:Caught fatal signal|Killed by signal|Received signal) (\d+)(?:\s|$)")


def public_runtime_reason(code):
    """Validate a previously stored category again at the public boundary."""
    return code if isinstance(code, str) and code in _CODES else None


def runtime_reason(message):
    """Recognize bounded diagnostics from the existing run without re-execution."""
    if not isinstance(message, str):
        return None
    for raw in reversed(message[-4096:].splitlines()):
        line = raw.strip()
        match = _EXCEPTION.match(line) or _CPP.match(line)
        if match and match[1] in _EXCEPTIONS:
            return _EXCEPTIONS[match[1]]
        signal = _SIGNAL.match(line)
        if signal and signal[1] in _SIGNALS:
            return _SIGNALS[signal[1]]
        for prefix, code in _SIGNATURES:
            if line.startswith(prefix):
                return code
    return None
