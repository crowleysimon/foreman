"""Shared UTC timestamp, numeric coercion, and directory-backed JSON record store helpers."""
from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Generic, TypeVar

import appstate

T = TypeVar("T")

UTC = timezone.utc
ISO_STAMP = "%Y-%m-%dT%H:%M:%SZ"
UID_STAMP = "%Y%m%dT%H%M%S%fZ"


def utc_stamp(when: datetime | None = None) -> str:
    """Format `when` (or current UTC time) as `YYYY-MM-DDTHH:MM:SSZ`."""
    if when is None:
        dt = datetime.now(UTC)
    elif when.tzinfo is None:
        dt = when.replace(tzinfo=UTC)
    else:
        dt = when.astimezone(UTC)
    return dt.strftime(ISO_STAMP)


def utc_uid_stamp(when: datetime | None = None) -> str:
    """Format `when` (or current UTC time) as compact `YYYYMMDDTHHMMSSffffffZ`."""
    if when is None:
        dt = datetime.now(UTC)
    elif when.tzinfo is None:
        dt = when.replace(tzinfo=UTC)
    else:
        dt = when.astimezone(UTC)
    return dt.strftime(UID_STAMP)


def parse_iso(text: object) -> datetime | None:
    """Parse an ISO-8601 timestamp into a UTC-aware `datetime`, or `None` if invalid."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def safe_int(value: object, *, default: int = 0, min_value: int | None = 0) -> int:
    """Coerce `value` to `int`, rejecting `bool` and out-of-range values."""
    if isinstance(value, bool):
        return default
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    if min_value is not None and n < min_value:
        return default
    return n


def safe_float(
    value: object,
    *,
    default: float = 0.0,
    min_value: float | None = 0.0,
    max_value: float | None = None,
) -> float:
    """Coerce `value` to finite `float`, rejecting `bool` and clamping optional upper bound."""
    if isinstance(value, bool):
        return default
    try:
        n = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(n):
        return default
    if min_value is not None and n < min_value:
        return default
    if max_value is not None and n > max_value:
        return max_value
    return n


def iso_from_ms(ms: object) -> str:
    """Convert positive epoch milliseconds to `utc_stamp`, or `''` if invalid/non-positive."""
    v = safe_int(ms, default=0, min_value=0)
    if v <= 0:
        return ""
    try:
        return datetime.fromtimestamp(v / 1000.0, UTC).strftime(ISO_STAMP)
    except (OverflowError, OSError, ValueError):
        return ""


def _resolve_dir(dir_fn: Callable[[], Path], directory: Path | None = None) -> Path:
    return Path(directory) if directory is not None else Path(dir_fn())


def _record_path(
    dir_fn: Callable[[], Path],
    rid: str,
    *,
    validate_id: Callable[[str], None] | None = None,
    stem_fn: Callable[[str], str] | None = None,
    directory: Path | None = None,
) -> Path:
    if validate_id is not None:
        validate_id(rid)
    stem = stem_fn(rid) if stem_fn is not None else rid
    return _resolve_dir(dir_fn, directory) / f"{stem}.json"


def save_record(
    dir_fn: Callable[[], Path],
    record: T,
    *,
    key_fn: Callable[[T], str] | None = None,
    validate_id: Callable[[str], None] | None = None,
    stem_fn: Callable[[str], str] | None = None,
    to_dict: Callable[[T], dict] | None = None,
    directory: Path | None = None,
) -> None:
    """Persist one dataclass record atomically inside `dir_fn()` (resolved at call time)."""
    rid = key_fn(record) if key_fn is not None else str(getattr(record, "id"))
    path = _record_path(
        dir_fn, rid, validate_id=validate_id, stem_fn=stem_fn, directory=directory,
    )
    payload = to_dict(record) if to_dict is not None else dataclasses.asdict(record)  # type: ignore[arg-type]
    appstate.write_json(path, payload)


def load_record(
    dir_fn: Callable[[], Path],
    cls: type[T],
    rid: str,
    *,
    label: str = "record",
    validate_id: Callable[[str], None] | None = None,
    stem_fn: Callable[[str], str] | None = None,
    prepare: Callable[[dict, Path], dict] | None = None,
    filter_unknown: bool = False,
    missing_ok: bool = False,
    return_none_on_type_error: bool = False,
    directory: Path | None = None,
) -> T | None:
    """Load and validate one JSON record from `dir_fn()` (resolved at call time)."""
    path = _record_path(
        dir_fn, rid, validate_id=validate_id, stem_fn=stem_fn, directory=directory,
    )
    raw = appstate.read_json(path, None, want=dict)
    if raw is None:
        if missing_ok:
            return None
        raise ValueError(f"{path}: no such {label}")
    data = dict(raw)
    if prepare is not None:
        data = prepare(data, path)
    if filter_unknown:
        allowed = {f.name for f in dataclasses.fields(cls)}  # type: ignore[arg-type]
        data = {k: v for k, v in data.items() if k in allowed}
    try:
        return cls(**data)
    except TypeError as exc:
        if return_none_on_type_error:
            return None
        raise ValueError(f"{path}: malformed {label} ({exc})") from exc


def list_record_ids(
    dir_fn: Callable[[], Path],
    *,
    reverse: bool = False,
    skip_prefixes: tuple[str, ...] = (),
    skip_suffixes: tuple[str, ...] = (),
    directory: Path | None = None,
) -> list[str]:
    """List non-hidden `.json` record stems in `dir_fn()` (resolved at call time)."""
    d = _resolve_dir(dir_fn, directory)
    if not d.is_dir():
        return []
    ids: list[str] = []
    for p in d.glob("[!.]*.json"):
        if skip_prefixes and any(p.name.startswith(pre) for pre in skip_prefixes):
            continue
        if skip_suffixes and any(p.stem.endswith(suf) for suf in skip_suffixes):
            continue
        ids.append(p.stem)
    return sorted(ids, reverse=reverse)


def load_all_records(
    dir_fn: Callable[[], Path],
    cls: type[T],
    *,
    label: str = "record",
    validate_id: Callable[[str], None] | None = None,
    stem_fn: Callable[[str], str] | None = None,
    prepare: Callable[[dict, Path], dict] | None = None,
    filter_unknown: bool = False,
    missing_ok: bool = False,
    return_none_on_type_error: bool = False,
    reverse: bool = False,
    skip_prefixes: tuple[str, ...] = (),
    skip_suffixes: tuple[str, ...] = (),
    sort_key: Callable[[T], object] | None = None,
    sort_reverse: bool = False,
    directory: Path | None = None,
) -> tuple[list[T], list[str]]:
    """Load all readable records from `dir_fn()`, returning `(good, bad_ids)`."""
    good: list[T] = []
    bad: list[str] = []
    for rid in list_record_ids(
        dir_fn,
        reverse=reverse,
        skip_prefixes=skip_prefixes,
        skip_suffixes=skip_suffixes,
        directory=directory,
    ):
        try:
            rec = load_record(
                dir_fn,
                cls,
                rid,
                label=label,
                validate_id=validate_id,
                stem_fn=stem_fn,
                prepare=prepare,
                filter_unknown=filter_unknown,
                missing_ok=missing_ok,
                return_none_on_type_error=return_none_on_type_error,
                directory=directory,
            )
        except (ValueError, OSError):
            bad.append(rid)
            continue
        if rec is not None:
            good.append(rec)
    if sort_key is not None:
        good.sort(key=sort_key, reverse=sort_reverse)  # type: ignore[arg-type]
    return good, bad


class JsonDirStore(Generic[T]):
    """Directory-backed JSON store for dataclass records.

    Resolves `dir_fn()` on every call so module-level directory globals
    can be monkeypatched in tests without recreating the store.
    """

    def __init__(
        self,
        dir_fn: Callable[[], Path],
        cls: type[T],
        *,
        label: str = "record",
        key_fn: Callable[[T], str] | None = None,
        validate_id: Callable[[str], None] | None = None,
        stem_fn: Callable[[str], str] | None = None,
        prepare: Callable[[dict, Path], dict] | None = None,
        filter_unknown: bool = False,
        missing_ok: bool = False,
        return_none_on_type_error: bool = False,
        reverse: bool = False,
        skip_prefixes: tuple[str, ...] = (),
        skip_suffixes: tuple[str, ...] = (),
        sort_key: Callable[[T], object] | None = None,
        sort_reverse: bool = False,
        to_dict: Callable[[T], dict] | None = None,
    ) -> None:
        self.dir_fn = dir_fn
        self.cls = cls
        self.label = label
        self.key_fn = key_fn
        self.validate_id = validate_id
        self.stem_fn = stem_fn
        self.prepare = prepare
        self.filter_unknown = filter_unknown
        self.missing_ok = missing_ok
        self.return_none_on_type_error = return_none_on_type_error
        self.reverse = reverse
        self.skip_prefixes = skip_prefixes
        self.skip_suffixes = skip_suffixes
        self.sort_key = sort_key
        self.sort_reverse = sort_reverse
        self.to_dict = to_dict

    def path(self, rid: str, *, directory: Path | None = None) -> Path:
        return _record_path(
            self.dir_fn,
            rid,
            validate_id=self.validate_id,
            stem_fn=self.stem_fn,
            directory=directory,
        )

    def save(self, record: T, *, directory: Path | None = None) -> None:
        save_record(
            self.dir_fn,
            record,
            key_fn=self.key_fn,
            validate_id=self.validate_id,
            stem_fn=self.stem_fn,
            to_dict=self.to_dict,
            directory=directory,
        )

    def load(self, rid: str, *, directory: Path | None = None) -> T | None:
        return load_record(
            self.dir_fn,
            self.cls,
            rid,
            label=self.label,
            validate_id=self.validate_id,
            stem_fn=self.stem_fn,
            prepare=self.prepare,
            filter_unknown=self.filter_unknown,
            missing_ok=self.missing_ok,
            return_none_on_type_error=self.return_none_on_type_error,
            directory=directory,
        )

    def list_ids(self, *, directory: Path | None = None) -> list[str]:
        return list_record_ids(
            self.dir_fn,
            reverse=self.reverse,
            skip_prefixes=self.skip_prefixes,
            skip_suffixes=self.skip_suffixes,
            directory=directory,
        )

    def load_all(self, *, directory: Path | None = None) -> tuple[list[T], list[str]]:
        return load_all_records(
            self.dir_fn,
            self.cls,
            label=self.label,
            validate_id=self.validate_id,
            stem_fn=self.stem_fn,
            prepare=self.prepare,
            filter_unknown=self.filter_unknown,
            missing_ok=self.missing_ok,
            return_none_on_type_error=self.return_none_on_type_error,
            reverse=self.reverse,
            skip_prefixes=self.skip_prefixes,
            skip_suffixes=self.skip_suffixes,
            sort_key=self.sort_key,
            sort_reverse=self.sort_reverse,
            directory=directory,
        )
