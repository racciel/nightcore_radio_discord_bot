import re
import shutil
import sys
import time
import unicodedata
from pathlib import Path
from dotenv import load_dotenv
import os

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)
load_dotenv(BASE_DIR / ".env")

PLAYLIST_URL = os.getenv("PLAYLIST_URL")
OUTPUT_DIR = "Nightcore"
AUDIO_FORMAT = "mp3"
SLEEP_SECONDS = 8.0
COOKIES_FILE = BASE_DIR / "cookies.txt"
STRIP_CHARS = "~✪✔♪♫↬✗✧✮"
STRIP_BRACKETS = "「」『』【】〔〕《》〈〉"
KEEP_CHARS = "+"
JUNK_WORDS = [r"hd", r"edit", r"lyrics?(?:\s+video)?"]
BRACKET_PAIRS = [("(", ")"), ("[", "]"), ("【", "】"), ("「", "」"), ("『", "』"), ("（", "）")]
GENRE_TAGS = [
    (r"\b(nightcore|hardcore)\b", "Nightcore"),
    (r"\bnightstep\b", "Nightstep"),
]
LANGUAGES = [
    ("French",     r"fran[cç]ais(?:e)?|french"),
    ("Spanish",    r"espa[nñ]ol|spanish"),
    ("German",     r"deutsch|german"),
    ("Italian",    r"italiano|italian"),
    ("Portuguese", r"portugu[eê]s|portuguese"),
    ("Japanese",   r"japanese|日本語"),
    ("Korean",     r"korean|한국어"),
    ("Chinese",    r"chinese|mandarin|中文"),
    ("Russian",    r"russian|русский"),
    ("Polish",     r"polish|polski"),
]
DETECT_SCRIPTS = True          # set to False to turn that off
SCRIPT_LANGUAGES = [("Japanese", ("HIRAGANA", "KATAKANA")), ("Korean", ("HANGUL",))]
REMIX_PATTERN = r"\(([^)]*remix[^)]*)\)"
ROCK_PATTERN = r"\(rock version\)"
FEMALE_PATTERN = r"\((female(?: version)?)\)"
MALE_PATTERN = r"\((male(?: version)?)\)"
SV_PATTERN = r"switching vocals|\bsv\b"
UNAVAILABLE_TITLES = ("[private video]", "[deleted video]")

def _with_cookies(opts: dict) -> dict:
    if not COOKIES_FILE.is_file():
        raise FileNotFoundError(
            f"YouTube cookies not found: {COOKIES_FILE}"
        )

    print(f"Using cookies: {COOKIES_FILE}")
    print(f"Cookie file size: {COOKIES_FILE.stat().st_size} bytes")

    opts["cookiefile"] = str(COOKIES_FILE)
    return opts


_junk = "|".join(JUNK_WORDS)
_JUNK_RE = re.compile(  
    "|".join(rf"{re.escape(o)}\s*(?:{_junk})\s*{re.escape(c)}" for o, c in BRACKET_PAIRS),
    re.IGNORECASE,
)

def strip_symbols(text: str) -> str:
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in STRIP_CHARS or (cat in ("So", "Sm") and ch not in KEEP_CHARS):
            out.append(" ")
        elif cat in ("Cf", "Co", "Cn") or ch in "︎️":
            continue
        elif cat == "Cc":
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def find_language(working: str):
    for label, names in LANGUAGES:
        pattern = (
            rf"[(\[]\s*(?:version\s+)?(?:{names})(?:\s+(?:version|cover|lyrics?))?\s*[)\]]"
            rf"|\b(?:{names})\s+(?:version|cover)\b"
        )
        m = re.search(pattern, working, re.IGNORECASE)
        if m:
            return label, working.replace(m.group(0), " ", 1)

    if DETECT_SCRIPTS:
        for ch in working:
            if ch.isalpha():
                char_name = unicodedata.name(ch, "")
                for label, prefixes in SCRIPT_LANGUAGES:
                    if char_name.startswith(prefixes):
                        return label, working
    return "", working


def build_filename(title: str) -> str:
    # 1. Clean-up
    working = strip_symbols(title)
    working = _JUNK_RE.sub(" ", working)
    working = working.translate({ord(c): " " for c in STRIP_BRACKETS})

    # 2. Genre prefix
    genre = ""
    for pattern, label in GENRE_TAGS:
        if re.search(pattern, working, re.IGNORECASE):
            genre = label
            working = re.sub(pattern, " ", working, flags=re.IGNORECASE)
            break

    working = re.sub(r"([(\[])\s+", r"\1", working)
    working = re.sub(r"\s+([)\]])", r"\1", working)

    # 3. Tags
    language, working = find_language(working)

    remix = ""
    m = re.search(REMIX_PATTERN, working, re.IGNORECASE)
    if m:
        remix = m.group(1).strip()
        working = working.replace(m.group(0), " ")

    rock = ""
    if re.search(ROCK_PATTERN, working, re.IGNORECASE):
        rock = "rock version"
        working = re.sub(ROCK_PATTERN, " ", working, flags=re.IGNORECASE)

    gender = ""
    if re.search(FEMALE_PATTERN, working, re.IGNORECASE):
        gender = "female"
        working = re.sub(FEMALE_PATTERN, " ", working, flags=re.IGNORECASE)
    elif re.search(MALE_PATTERN, working, re.IGNORECASE):
        gender = "male"
        working = re.sub(MALE_PATTERN, " ", working, flags=re.IGNORECASE)

    sv = ""
    if re.search(SV_PATTERN, working, re.IGNORECASE):
        sv = "SV"
        working = re.sub(SV_PATTERN, " ", working, flags=re.IGNORECASE)

    clean_title = re.sub(r"\(\s*\)|\[\s*\]", " ", working)      # drop now-empty () / []
    clean_title = re.sub(r"\s{2,}", " ", clean_title).strip(" -–—|")

    tail = [
        f"({language})" if language else "",
        f"({remix})" if remix else "",
        f"({rock})" if rock else "",
        f"({gender})" if gender else "",
        f"[{sv}]" if sv else "",
    ]
    parts = [genre, clean_title] + tail
    return sanitize_filename(" ".join(p for p in parts if p))


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', " ", name)
    return re.sub(r"\s{2,}", " ", name).strip()


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, n = path.stem, path.suffix, 2
    while True:
        candidate = path.with_name(f"{stem} ({n}){suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def _archive_path(out_dir: str) -> Path:
    return Path(out_dir).parent / "archive.txt"


def _load_archive_ids(out_dir: str) -> set:
    path = _archive_path(out_dir)
    if not path.exists():
        return set()
    ids = set()
    for line in path.read_text().splitlines():
        bits = line.strip().split()
        if len(bits) == 2:
            ids.add(bits[1])
    return ids


def list_playlist(url: str) -> list[dict]:
    import yt_dlp

    opts = {
        "extract_flat": True,
        "quiet": True,
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(_with_cookies(opts)) as ydl:
        info = ydl.extract_info(url, download=False)
    return info.get("entries") or []


def download_playlist(url: str, out_dir: str, audio_format: str, sleep: float) -> None:
    import yt_dlp

    if not shutil.which("ffmpeg"):
        sys.exit(
            "ffmpeg not found, but it's required to extract/convert audio.\n"
        )

    Path(out_dir).mkdir(parents=True, exist_ok=True)

    entries = [e for e in list_playlist(url) if e.get("id")]
    archived = _load_archive_ids(str(Path(out_dir).parent))
    todo = [
        e for e in entries
        if e["id"] not in archived
        and (e.get("title") or "").strip().lower() not in UNAVAILABLE_TITLES
    ]
    print(f"{len(entries)} track(s) in the playlist, {len(todo)} new.")
    if not todo:
        return

    def progress_hook(d):
        if d["status"] == "downloading":
            done = d.get("downloaded_bytes")
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if done and total:
                print(f"\r    {done / total:.0%}", end="", flush=True)
        elif d["status"] == "finished":
            print("  -> converting...")

    for i, e in enumerate(todo, 1):
        vid_id = e["id"]
        name = build_filename(e.get("title") or "") or vid_id
        final = unique_path(Path(out_dir) / f"{name}.{audio_format}")
        print(f"\n[{i}/{len(todo)}] {final.name}")

        opts = {
            "format": "bestaudio/best",
            "outtmpl": final.with_suffix("").as_posix().replace("%", "%%") + ".%(ext)s",
            "download_archive": str(_archive_path(out_dir)),
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": "192",
            }],
            "ignoreerrors": True,
            "progress_hooks": [progress_hook],
            "quiet": True,
            "no_warnings": True,
            #"verbose": True,
        }
        with yt_dlp.YoutubeDL(_with_cookies(opts)) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={vid_id}"])

        if i < len(todo):
            time.sleep(sleep)

def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")   
    
    list_only = "--list-only" in sys.argv

    if list_only:
        archive_ids = _load_archive_ids(OUTPUT_DIR)
        entries = list_playlist(PLAYLIST_URL)
        print(f"Found {len(entries)} track(s):\n")
        for i, e in enumerate(entries, 1):
            title = e.get("title") or "unknown"
            if e.get("id") in archive_ids:
                tag = "  [already downloaded]"
            elif title.strip().lower() in UNAVAILABLE_TITLES:
                tag = "  [unavailable - skipped]"
            else:
                tag = ""
            name = build_filename(title) or e.get("id") or "unknown"
            print(f"  {i:3}. {title}  ->  {name}{tag}")
    else:
        download_playlist(PLAYLIST_URL, OUTPUT_DIR, AUDIO_FORMAT, SLEEP_SECONDS)
        print(f"\nDone. Files saved to ./{OUTPUT_DIR}/")

if __name__ == "__main__":
    main()