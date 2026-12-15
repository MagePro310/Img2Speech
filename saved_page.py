"""Durable copy of the most recently captured page, kept across restarts."""

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path


class SavedPageStore:
    """Keep one page: its JPEG, plus the OCR sentences once they are complete.

    The text is tied to its image by digest, so OCR finishing late for an older
    page can never be read back as the text of a newer one.
    """

    def __init__(self, directory):
        self.directory = Path(directory).expanduser()
        self.image_path = self.directory / "last_page.jpg"
        self.text_path = self.directory / "last_page.json"
        self._lock = threading.Lock()

    def _write(self, path, data):
        """Replace `path` atomically so a power cut leaves the old or new file."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}-", dir=self.directory
        )
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        directory = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _read_image(self):
        try:
            data = self.image_path.read_bytes()
        except OSError:
            return None
        return data if data.startswith(b"\xff\xd8") else None

    def save_image(self, source):
        """Store a new page and return the digest its text must be saved with."""
        data = Path(source).read_bytes()
        with self._lock:
            self._write(self.image_path, data)
            self.text_path.unlink(missing_ok=True)
        return hashlib.sha256(data).hexdigest()

    def save_text(self, digest, sentences):
        """Store complete OCR text; return False if its image was replaced."""
        with self._lock:
            image = self._read_image()
            if image is None or hashlib.sha256(image).hexdigest() != digest:
                return False
            data = {"image_sha256": digest, "sentences": list(sentences)}
            self._write(
                self.text_path, json.dumps(data, ensure_ascii=False).encode("utf-8")
            )
            return True

    def load(self):
        """Return (image path, digest, sentences or None), or None if no page."""
        with self._lock:
            image = self._read_image()
            if image is None:
                return None
            digest = hashlib.sha256(image).hexdigest()
            return self.image_path, digest, self._load_text(digest)

    def _load_text(self, digest):
        try:
            data = json.loads(self.text_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("image_sha256") != digest:
            return None
        sentences = data.get("sentences")
        if (not isinstance(sentences, list) or not sentences
                or not all(isinstance(item, str) and item.strip()
                           for item in sentences)):
            return None
        return sentences
