"""Daily CSVs of pre-kick-off prices on the ``odds-archive`` branch (checked out as ``odds_archive/``).

Football snapshots are ``snapshots/<day>.csv``, tennis ``snapshots/tennis/<day>.csv``; see
football_core/data/odds_archive.py and tennis_core/data/odds_archive.py.
"""
import csv
import os
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import pandas as pd

ARCHIVE_ROOT = Path(os.environ.get("ODDS_ARCHIVE_DIR", Path(__file__).resolve().parent.parent / "odds_archive" / "snapshots"))


def append_rows(rows: List[Dict], columns: Sequence[str], archive_dir: Path) -> Optional[Path]:
    """Append rows to each row's capture day CSV (atomic on header upgrade); returns the last path."""
    if not rows:
        return None
    by_day: Dict[str, List[Dict]] = {}
    for row in rows:
        by_day.setdefault(str(row["captured_at"])[:10], []).append(row)
    last_path: Optional[Path] = None
    for day, day_rows in by_day.items():
        path = archive_dir / f"{day}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        if not new:  # a file written before a column was added: rewrite atomically with the wider header
            with open(path, newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                old_header, old_rows = reader.fieldnames or [], list(reader)
            if old_header != list(columns):
                import tempfile
                fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
                try:
                    with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
                        writer = csv.DictWriter(fh, fieldnames=list(columns), extrasaction="ignore")
                        writer.writeheader()
                        writer.writerows(old_rows)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_name, path)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except FileNotFoundError:
                        pass
                    raise
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(columns))
            if new:
                writer.writeheader()
            writer.writerows(day_rows)
        last_path = path
    return last_path


def load_days(days: Iterable[str], columns: Sequence[str], archive_dir: Path) -> pd.DataFrame:
    frames = [pd.read_csv(archive_dir / f"{d}.csv") for d in sorted(set(days)) if (archive_dir / f"{d}.csv").exists()]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=list(columns))


def last_before_start(snapshots: pd.DataFrame) -> pd.DataFrame:
    """Each match's rows (one per book) from its last snapshot before kick-off."""
    df = snapshots[snapshots["captured_at"] < snapshots["start"]]
    return df[df["captured_at"] == df.groupby("event_id")["captured_at"].transform("max")]
