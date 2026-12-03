import hashlib
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytesseract
from PIL import Image, ImageOps, UnidentifiedImageError

from sync_receipts import process_raw_receipt_text


APP_DIR = Path(__file__).resolve().parent
DROP_FOLDER = APP_DIR / "receipt_drop"
PROCESSED_FOLDER = APP_DIR / "receipt_processed"
DB_PATH = APP_DIR / "kitchen_inventory.db"
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic"}
POLL_INTERVAL = 3

_stop_event = threading.Event()
_watcher_thread = None
_watcher_lock = threading.Lock()
_attempted_hashes = {}


def _configure_tesseract():
    configured_path = os.environ.get("TESSERACT_CMD")
    if configured_path:
        pytesseract.pytesseract.tesseract_cmd = configured_path
        if Path(configured_path).is_file():
            return
        raise FileNotFoundError(f"TESSERACT_CMD does not exist: {configured_path}")

    executable = shutil.which("tesseract")
    if executable:
        pytesseract.pytesseract.tesseract_cmd = executable
        return

    common_path = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / "tesseract.exe"
    if common_path.is_file():
        pytesseract.pytesseract.tesseract_cmd = str(common_path)
        return

    raise FileNotFoundError(
        "Tesseract OCR was not found. Install Tesseract or set TESSERACT_CMD."
    )


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as receipt_file:
        for chunk in iter(lambda: receipt_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _open_image(path):
    if path.suffix.lower() == ".heic":
        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except (ImportError, OSError) as error:
            raise ValueError(
                "HEIC decoding is unavailable on this system; convert the receipt to JPG or PNG."
            ) from error
    return Image.open(path)


def _is_imported(receipt_hash, db_path=DB_PATH):
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        try:
            row = conn.execute(
                "SELECT 1 FROM receipt_imports WHERE receipt_hash = ?",
                (receipt_hash,),
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error).lower():
                raise
            return False
        return row is not None
    finally:
        conn.close()


def process_receipt(path, db_path=DB_PATH, processed_folder=PROCESSED_FOLDER):
    path = Path(path)
    if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"Unsupported receipt image type: {path.suffix}")
    if path.stat().st_size <= 1024:
        raise ValueError("Receipt image is empty or incomplete.")

    digest = _file_hash(path)
    if _is_imported(digest, db_path):
        destination = _archive_to(path, processed_folder, duplicate=True)
        print(f"[=] Duplicate receipt skipped and archived to {destination}")
        return 0

    try:
        with _open_image(path) as image:
            image = ImageOps.exif_transpose(image)
            raw_text = pytesseract.image_to_string(image, config="--psm 6")
    except UnidentifiedImageError as error:
        raise ValueError(f"Cannot read receipt image: {path.name}") from error

    if not raw_text.strip():
        raise ValueError("OCR found no readable text; receipt left in the drop folder.")

    count = process_raw_receipt_text(
        raw_text,
        db_path=db_path,
        receipt_hash=digest,
        source_name=path.name,
    )
    if count == 0:
        if _is_imported(digest, db_path):
            destination = _archive_to(path, processed_folder, duplicate=True)
            print(f"[=] Duplicate receipt skipped and archived to {destination}")
            return 0
        raise ValueError(
            "OCR found text but no grocery line items; receipt left in the drop folder."
        )

    destination = _archive_to(path, processed_folder)
    print(f"[+] Imported {count} line items from {path.name}; archived to {destination}")
    return count


def _archive_to(path, processed_folder, duplicate=False):
    processed_folder = Path(processed_folder)
    processed_folder.mkdir(parents=True, exist_ok=True)
    destination = processed_folder / path.name
    if destination.exists():
        suffix = "_duplicate" if duplicate else ""
        destination = processed_folder / (
            f"{path.stem}{suffix}_{int(time.time())}{path.suffix}"
        )
    shutil.move(str(path), str(destination))
    return destination


def _process_pending_files():
    DROP_FOLDER.mkdir(parents=True, exist_ok=True)
    PROCESSED_FOLDER.mkdir(parents=True, exist_ok=True)
    for path in sorted(DROP_FOLDER.iterdir()):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            initial_stat = path.stat()
            if initial_stat.st_size <= 1024:
                continue
            time.sleep(0.5)
            current_stat = path.stat()
            if (initial_stat.st_size, initial_stat.st_mtime_ns) != (
                current_stat.st_size,
                current_stat.st_mtime_ns,
            ):
                continue
            digest = _file_hash(path)
            path_key = str(path.resolve())
            if _attempted_hashes.get(path_key) == digest:
                continue
            _attempted_hashes[path_key] = digest
            process_receipt(path)
        except FileNotFoundError:
            continue
        except Exception as error:
            print(f"[!] Receipt not imported: {path.name}: {error}")


def _watch():
    try:
        _configure_tesseract()
    except Exception as error:
        print(f"[!] Receipt watcher could not start: {error}")
        return

    DROP_FOLDER.mkdir(parents=True, exist_ok=True)
    PROCESSED_FOLDER.mkdir(parents=True, exist_ok=True)
    print(f"[*] Watching {DROP_FOLDER} for receipt images (local OCR; no Ollama required).")
    while not _stop_event.is_set():
        _process_pending_files()
        _stop_event.wait(POLL_INTERVAL)


def start_receipt_watcher():
    global _watcher_thread
    with _watcher_lock:
        if _watcher_thread and _watcher_thread.is_alive():
            return _watcher_thread
        _stop_event.clear()
        _watcher_thread = threading.Thread(
            target=_watch,
            name="receipt-watcher",
            daemon=True,
        )
        _watcher_thread.start()
        return _watcher_thread


def main():
    thread = start_receipt_watcher()
    try:
        while thread.is_alive():
            thread.join(timeout=1)
    except KeyboardInterrupt:
        _stop_event.set()
        thread.join()
        print("[*] Receipt watcher stopped.")


if __name__ == "__main__":
    main()
