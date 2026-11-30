"""Resolve the one song database used by startup, fact queries and sync."""
from pathlib import Path


def resolve_song_database(music_config=None, data_dir="./data") -> dict[str, str]:
    config = (music_config or {}).get("song_database") or {}
    folder = config.get("db_folder") or str(Path(data_dir) / "song_knowledge")
    filename = config.get("db_file") or "knowledge_db.db"
    return {"db_folder": str(Path(folder).resolve()), "db_file": str(filename)}
