"""Pillow discovers its optional PNG/JPEG codecs at runtime."""
from importlib.util import find_spec

hiddenimports = ["PIL.ImageTk", "PIL.PngImagePlugin", "PIL.JpegImagePlugin"] if find_spec("PIL") else []
