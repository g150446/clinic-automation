"""Where captures go: destinations and path templates from capture_destinations.json.

The file is read again whenever it changes, so destinations, folders and file names can be changed
without restarting anything. A broken file keeps the last valid configuration in use.
"""

import json
import os
from pathlib import Path
import re
import tempfile
from string import Formatter
import unicodedata

HANDLERS = {"movacal", "movacal_box", "accounting", "archive"}
# Handlers that register in MobaCal for a patient (no folder of their own).
PATIENT_HANDLERS = {"movacal", "movacal_box"}
FIELDS = {"date", "year", "month", "category", "folder", "title", "vendor", "amount"}
UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')


class ConfigError(ValueError):
    pass


def template_fields(template):
    return {field for _, field, _, _ in Formatter().parse(template) if field is not None}


def parse(data):
    if not isinstance(data, dict) or not isinstance(data.get("destinations"), list):
        raise ConfigError("destinations の一覧がありません。")
    destinations = {}
    for raw in data["destinations"]:
        if not isinstance(raw, dict):
            raise ConfigError("送り先の形式が正しくありません。")
        ident = raw.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", ident):
            raise ConfigError(f"送り先の id が正しくありません: {ident!r}")
        if ident in destinations:
            raise ConfigError(f"送り先の id が重複しています: {ident}")
        handler = raw.get("handler")
        if handler not in HANDLERS:
            raise ConfigError(f"{ident}: handler は {', '.join(sorted(HANDLERS))} のどれかです。")
        categories = raw.get("categories", [])
        if isinstance(categories, list):
            categories = {name: name for name in categories}
        if (not isinstance(categories, dict) or not categories
                or not all(isinstance(k, str) and k.strip() and isinstance(v, str)
                           for k, v in categories.items())):
            raise ConfigError(f"{ident}: categories を確認してください。")
        new_folders = raw.get("new_folders", False)
        if not isinstance(new_folders, bool) or (new_folders and handler != "archive"):
            raise ConfigError(f"{ident}: new_folders は handler が archive の送り先だけで true にできます。")
        destination = {
            "id": ident, "handler": handler,
            "label": str(raw.get("label") or ident),
            "description": str(raw.get("description") or ""),
            "categories": categories,
            "new_folders": new_folders,
        }
        if handler not in PATIENT_HANDLERS:
            root = raw.get("root")
            if not isinstance(root, str) or not root.strip():
                raise ConfigError(f"{ident}: root（保存先のフォルダー）を指定してください。")
            destination["root"] = str(Path(root).expanduser())
            if not Path(destination["root"]).is_absolute():
                raise ConfigError(f"{ident}: root は絶対パスか ~/ で始めてください。")
            for key, default in (("path", "{folder}"), ("filename", "{date}_{title}")):
                template = raw.get(key, default)
                if not isinstance(template, str) or (key == "filename" and not template.strip()):
                    raise ConfigError(f"{ident}: {key} を確認してください。")
                unknown = template_fields(template) - FIELDS
                if unknown:
                    raise ConfigError(f"{ident}: {key} に使えない値があります: {', '.join(sorted(unknown))}")
                destination[key] = template
        destinations[ident] = destination
    if not destinations:
        raise ConfigError("送り先が1つもありません。")
    return destinations


class Destinations:
    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.stamp = None
        self.current = None

    def get(self):
        """Return (destinations, error). error is set only when a changed file could not be used."""
        try:
            stat = self.path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp == self.stamp:
                return self.current, None
            loaded = parse(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            if self.current is None:
                raise ConfigError(f"{self.path.name} を読み込めません: {exc}") from None
            message = f"{self.path.name} を読み込めないため、前の設定を使います: {exc}"
            try:
                self.stamp = (self.path.stat().st_mtime_ns, self.path.stat().st_size)
            except OSError:
                pass
            return self.current, message
        self.stamp, self.current = stamp, loaded
        return loaded, None


def clean(value, limit=60):
    text = unicodedata.normalize("NFKC", str(value))
    text = UNSAFE.sub("-", text)
    text = re.sub(r"\s+", " ", text).strip(" .-_")
    return text[:limit].strip(" .-_")


def template_values(category, folder, date, title="", vendor="", amount=""):
    year, month = (date.split("-") + ["", ""])[:2] if date else ("", "")
    values = {"date": date, "year": year, "month": month, "category": category, "folder": folder,
              "title": title, "vendor": vendor, "amount": amount}
    return {key: clean(value) or "不明" for key, value in values.items()}


def render(destination, values, suffix):
    """Absolute path for a file, always inside destination["root"]."""
    root = Path(destination["root"])
    parts = []
    for segment in destination["path"].split("/"):
        text = clean(segment.format_map(values), 120)
        if text and text not in {".", ".."}:
            parts.append(text)
    name = clean(destination["filename"].format_map(values), 120) or "capture"
    path = root.joinpath(*parts, name + suffix)
    if root.resolve() not in path.resolve().parents:
        raise ConfigError("保存先が root の外になります。")
    return path


def unique(path):
    candidate, number = path, 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{number}{path.suffix}")
        number += 1
    return candidate


def folder_choice(destination, name):
    """(category, is_new) for a folder name typed by a person or read from a comment; None if unusable.

    A name that matches an existing category or its folder reuses that category."""
    text = clean(name or "", 40)
    if not text or text in {".", ".."}:
        return None
    for category, folder in destination["categories"].items():
        if text in {clean(category, 40), clean(folder, 40)}:
            return category, False
    return text, True


def add_category(path, ident, name):
    """Add name (as its own folder) to a destination's categories in the JSON file. True if added."""
    path = Path(path).expanduser()
    data = json.loads(path.read_text(encoding="utf-8"))
    for raw in data.get("destinations", []):
        if raw.get("id") != ident:
            continue
        categories = raw.get("categories", [])
        if name in categories:
            return False
        if isinstance(categories, list):
            categories.append(name)
        else:
            categories[name] = name
        raw["categories"] = categories
        parse(data)  # never write a file that would not load
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temp, path)
        return True
    raise ConfigError(f"送り先 {ident} が {path.name} にありません。")
