"""System clipboard through pyperclip (xclip/xsel/wl-clipboard on Linux). Both calls fail soft: the caller falls back to the in-app register."""
import pyperclip


def copy(text: str) -> bool:
    try:
        pyperclip.copy(text)
        return True
    except pyperclip.PyperclipException:
        return False


def paste() -> str | None:
    try:
        return pyperclip.paste()
    except pyperclip.PyperclipException:
        return None
