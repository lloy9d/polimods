#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Збірник модпаків POLI
Парсить modlist.txt, завантажує моди та пакує у два архіви:
  - poli-lite.zip
  - poli-fusion.zip
"""

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests


# ── Константи ──────────────────────────────────────────────────────────────────
MODLIST_DEFAULT  = Path("modlist.txt")
DIST_DEFAULT     = Path("dist")
MAX_WORKERS      = 8
DOWNLOAD_TIMEOUT = 120
MAX_RETRIES      = 3
USER_AGENT       = "POLI-PackBuilder/1.1"

SECTION_LITE   = "POLI LITE"
SECTION_FUSION = "POLI FUSION"

_TAG_PATTERN = re.compile(r"\s*\[(CF|Q|O|REQ|OPT)\]", re.IGNORECASE)
_CACHE_LOCK  = threading.Lock()


# ── Парсинг ────────────────────────────────────────────────────────────────────
def parse_name_and_tags(name_raw: str) -> tuple[str, bool, bool | None]:
    """
    Витягує чисту назву моду та теги:
      [CF]          -> завантаження з CurseForge
      [Q] / [REQ]   -> обов'язковий мод (required = True)
      [O] / [OPT]   -> опціональний мод (required = False)
    """
    cf     = bool(re.search(r"\[CF\]", name_raw, re.IGNORECASE))
    is_req = bool(re.search(r"\[(Q|REQ)\]", name_raw, re.IGNORECASE))
    is_opt = bool(re.search(r"\[(O|OPT)\]", name_raw, re.IGNORECASE))

    required: bool | None
    if is_opt:
        required = False
    elif is_req:
        required = True
    else:
        required = None

    clean_name = re.sub(r"\s+", " ", _TAG_PATTERN.sub("", name_raw)).strip()
    return clean_name, cf, required


def parse_modlist(path: Path) -> tuple[list[dict], list[dict], str]:
    lite: list[dict] = []
    fusion: list[dict] = []
    section: str | None = None
    version = "unknown"

    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()

        if line.startswith("#"):
            if SECTION_LITE in line:
                section = "lite"
                if m := re.search(r"\[v\.(.+?)\]", line):
                    version = m.group(1).strip()
            elif SECTION_FUSION in line:
                section = "fusion"
            continue

        if not line or "|" not in line:
            continue

        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3:
            print(
                f"  [!] Рядок {lineno}: очікувалось 3 поля (Назва | Версія | URL), пропущено: {line}",
                file=sys.stderr,
            )
            continue

        if section is None:
            print(
                f"  [!] Рядок {lineno}: мод поза секцією POLI LITE / POLI FUSION, пропущено: {parts[0]}",
                file=sys.stderr,
            )
            continue

        name_raw, ver, url = parts
        name, cf, required = parse_name_and_tags(name_raw)
        entry = {
            "name":     name,
            "version":  ver,
            "url":      url,
            "cf":       cf,
            "required": required,
            "section":  section,
        }

        if section == "lite":
            lite.append(entry)
        elif section == "fusion":
            fusion.append(entry)

    return lite, fusion, version


# ── Завантаження та кеш ────────────────────────────────────────────────────────
def _load_url_index(index_path: Path) -> dict[str, str]:
    if not index_path.exists():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_url_index(index_path: Path, index: dict[str, str]) -> None:
    tmp = index_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(index_path)


def _filename_from_response(r: requests.Response, fallback_url: str) -> str:
    """Resolve the real filename from headers or the final redirect URL."""
    cd = r.headers.get("Content-Disposition", "")
    if cd:
        # RFC 5987: filename*=UTF-8''some%20file.jar
        m = re.search(r"filename\*=(?:UTF-8'')?([^\s;]+)", cd, re.IGNORECASE)
        if m:
            candidate = Path(urllib.parse.unquote(m.group(1).strip('"'))).name
            if candidate:
                return candidate
        # Plain: filename="somefile.jar"
        m = re.search(r'filename=["\']?([^"\';\r\n]+)["\']?', cd, re.IGNORECASE)
        if m:
            candidate = Path(urllib.parse.unquote(m.group(1).strip())).name
            if candidate:
                return candidate

    final_url = r.url
    segment = Path(urllib.parse.unquote(final_url.split("?")[0].rstrip("/").split("/")[-1])).name
    if "." in segment:
        return segment

    fallback = Path(urllib.parse.unquote(fallback_url.split("?")[0].rstrip("/").split("/")[-1])).name
    return fallback or "mod.jar"


def _download_one(
    entry: dict,
    dest: Path,
    url_index: dict[str, str],
    index_path: Path,
) -> tuple[dict, Path | None]:
    url = entry["url"]

    # 1. Швидка перевірка індексу URL -> ім'я файлу (рятує CurseForge URL без .jar в кінці)
    with _CACHE_LOCK:
        indexed_name = url_index.get(url)
    if indexed_name:
        cached = dest / indexed_name
        if cached.exists() and cached.stat().st_size > 0:
            print(f"  ↩  {entry['name']}  {entry['version']}  (кеш)")
            return entry, cached

    # 2. Оптимістична перевірка по URL тільки якщо він справді закінчується на .jar
    guessed_name = Path(urllib.parse.unquote(url.split("?")[0].rstrip("/").split("/")[-1])).name
    if guessed_name.lower().endswith(".jar"):
        guessed_path = dest / guessed_name
        if guessed_path.exists() and guessed_path.stat().st_size > 0:
            with _CACHE_LOCK:
                url_index[url] = guessed_name
                _save_url_index(index_path, url_index)
            print(f"  ↩  {entry['name']}  {entry['version']}  (кеш)")
            return entry, guessed_path

    # 3. Завантаження з ретраями та атомарним записом через .part
    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with requests.get(
                url,
                timeout=DOWNLOAD_TIMEOUT,
                headers={"User-Agent": USER_AGENT},
                stream=True,
            ) as r:
                if r.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                    raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
                r.raise_for_status()

                filename = _filename_from_response(r, url)
                target   = dest / filename

                if target.exists() and target.stat().st_size > 0:
                    with _CACHE_LOCK:
                        url_index[url] = filename
                        _save_url_index(index_path, url_index)
                    print(f"  ↩  {entry['name']}  {entry['version']}  (кеш)")
                    return entry, target

                tmp_target = dest / f"{filename}.{threading.get_ident()}.part"
                try:
                    with open(tmp_target, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1 << 16):
                            if chunk:
                                f.write(chunk)
                    tmp_target.replace(target)
                except Exception:
                    tmp_target.unlink(missing_ok=True)
                    raise

            with _CACHE_LOCK:
                url_index[url] = filename
                _save_url_index(index_path, url_index)

            print(f"  ✓  {entry['name']}  {entry['version']}  →  {filename}")
            return entry, target

        except Exception as exc:
            last_exc = exc
            if attempt < MAX_RETRIES:
                time.sleep(attempt * 1.5)

    print(f"  ✗  {entry['name']}: {last_exc}", file=sys.stderr)
    return entry, None


def download_all(mods: list[dict], dest: Path) -> dict[str, Path]:
    dest.mkdir(parents=True, exist_ok=True)
    index_path = dest / ".url_cache.json"
    url_index  = _load_url_index(index_path)
    results: dict[str, Path] = {}

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(_download_one, m, dest, url_index, index_path): m
            for m in mods
        }
        for fut in as_completed(futures):
            entry, path = fut.result()
            if path:
                results[entry["url"]] = path

    return results


# ── Пакування ──────────────────────────────────────────────────────────────────
def build_zip(zip_name: str, mods: list[dict], downloaded: dict[str, Path], dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    out_path = dest / zip_name
    missing: list[str] = []

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for mod in mods:
            path = downloaded.get(mod["url"])
            if path and path.exists():
                zf.write(path, path.name)
            else:
                missing.append(mod["name"])

    if missing:
        print(f"\n  [!] Відсутні у {zip_name}:", file=sys.stderr)
        for name in missing:
            print(f"      – {name}", file=sys.stderr)

    size_mb = out_path.stat().st_size / 1024 / 1024
    print(f"  → {zip_name}  ({size_mb:.1f} МБ,  {len(mods) - len(missing)} / {len(mods)} модів)")
    return out_path


# ── Утиліти ────────────────────────────────────────────────────────────────────
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ── version.json ───────────────────────────────────────────────────────────────
def write_version_json(
    version: str,
    lite: list[dict],
    fusion: list[dict],
    lite_path: Path,
    fusion_path: Path,
    modlist_path: Path,
    dest: Path,
) -> Path:
    all_mods = lite + fusion
    payload = {
        "version":         version,
        "modpack_version": version,
        "minecraft":       "1.21.1",
        "loader":          "NeoForge",
        "built_at":        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "manifest_hash":   sha256_file(modlist_path),
        "counts": {
            "lite":         len(lite),
            "fusion_extra": len(fusion),
            "total":        len(all_mods),
            "required":     sum(1 for m in all_mods if m["required"] is True),
            "optional":     sum(1 for m in all_mods if m["required"] is False),
        },
        "checksums": {
            "poli-lite":   sha256_file(lite_path),
            "poli-fusion": sha256_file(fusion_path),
        },
    }

    out = dest / "version.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  → {out.name}")
    return out


# ── Нотатки до релізу ──────────────────────────────────────────────────────────
def _kyiv_now_str() -> str:
    try:
        tz = ZoneInfo("Europe/Kyiv")
    except Exception:
        tz = timezone(timedelta(hours=2))
    return f"{datetime.now(tz).strftime('%d.%m.%Y %H:%M')} (Київ)"


def write_release_notes(
    lite: list[dict],
    fusion: list[dict],
    version: str,
    dest: Path,
) -> Path:
    built_at = _kyiv_now_str()

    def esc(text: str) -> str:
        return text.replace("|", "\\|")

    def req_label(req: bool | None) -> str:
        if req is True:
            return "Обов'язковий"
        if req is False:
            return "Опціональний"
        return "—"

    def mod_table(mods: list[dict]) -> str:
        rows = "\n".join(
            f"| {esc(m['name'])} | `{esc(m['version'])}` | {req_label(m['required'])} |"
            for m in mods
        )
        return f"| Мод | Версія | Статус |\n|---|---|---|\n{rows}"

    lite_req   = sum(1 for m in lite if m["required"] is True)
    lite_opt   = sum(1 for m in lite if m["required"] is False)
    fusion_opt = sum(1 for m in fusion if m["required"] is False)
    fusion_req = sum(1 for m in fusion if m["required"] is True)

    notes = f"""\
<sub>Minecraft 1.21.1 · NeoForge · POLI v{version}</sub>

> 🕐 Зібрано: {built_at}

---

<details>
<summary>📦 poli-lite.zip — базовий пакет · {len(lite)} модів ({lite_req} обов'язкових, {lite_opt} опціональних)</summary>

{mod_table(lite)}

</details>

---

<details>
<summary>⚡ poli-fusion.zip — повний пакет · {len(lite) + len(fusion)} модів (усі моди з poli-lite + {len(fusion)} додаткових: {fusion_req} обов'язкових, {fusion_opt} опціональних)</summary>

{mod_table(fusion)}

</details>
"""

    out = dest / "release_notes.md"
    out.write_text(notes, encoding="utf-8")
    print(f"  → {out.name}")
    return out


# ── Точка входу ────────────────────────────────────────────────────────────────
def main() -> None:
    modlist_path = Path(sys.argv[1]) if len(sys.argv) > 1 else MODLIST_DEFAULT
    dist_path    = Path(sys.argv[2]) if len(sys.argv) > 2 else DIST_DEFAULT
    cache_path   = dist_path / ".cache"

    if not modlist_path.exists():
        print(f"Помилка: файл '{modlist_path}' не знайдено.", file=sys.stderr)
        sys.exit(1)

    print("── Парсинг списку модів ──────────────────────────────────────────────")
    lite, fusion, version = parse_modlist(modlist_path)
    all_mods = lite + fusion
    req_cnt  = sum(1 for m in all_mods if m["required"] is True)
    opt_cnt  = sum(1 for m in all_mods if m["required"] is False)
    print(f"  Версія пакету : {version}")
    print(f"  LITE          : {len(lite)} модів")
    print(f"  FUSION (доп.) : {len(fusion)} модів")
    print(f"  Обов'язкових  : {req_cnt} | Опціональних: {opt_cnt}")

    print("\n── Завантаження модів ───────────────────────────────────────────────")
    downloaded = download_all(all_mods, cache_path)

    failed = len(all_mods) - len(downloaded)
    if failed > 0:
        print(f"\n  [!] Не вдалося завантажити: {failed} модів", file=sys.stderr)

    print("\n── Пакування ────────────────────────────────────────────────────────")
    lite_path   = build_zip("poli-lite.zip",   lite,     downloaded, dist_path)
    fusion_path = build_zip("poli-fusion.zip", all_mods, downloaded, dist_path)

    print("\n── Генерація метаданих ──────────────────────────────────────────────")
    write_version_json(version, lite, fusion, lite_path, fusion_path, modlist_path, dist_path)
    write_release_notes(lite, fusion, version, dist_path)

    # Передача версії у GitHub Actions environment
    if gh_env := os.environ.get("GITHUB_ENV"):
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"PACK_VERSION={version}\n")
        print(f"\n  PACK_VERSION={version}  →  GITHUB_ENV")

    if failed > 0:
        sys.exit(1)

    print("\n── Готово ───────────────────────────────────────────────────────────")


if __name__ == "__main__":
    main()
