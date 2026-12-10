"""Genera un episodio del podcast y actualiza el feed RSS.

Uso:
  python tools/make_episode.py --date 2026-12-10 --title "..." \
      --script guion.txt --notes notas.md

- guion.txt: texto que se leerá en voz alta (sin enlaces ni emojis).
- notas.md: resumen escrito con enlaces; va como descripción del episodio.

Crea episodes/AAAA-MM-DD.mp3, actualiza episodes.json y vuelve a escribir
feed.xml. Conserva solo los últimos MAX_EPISODES episodios.
"""

from __future__ import annotations

import argparse
import email.utils
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import wave
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
EPISODES_DIR = ROOT / "episodes"
EPISODES_JSON = ROOT / "episodes.json"
CONFIG_JSON = ROOT / "podcast.json"
FEED_XML = ROOT / "feed.xml"
MAX_EPISODES = 30

VOICE = "es_MX-claude-high"
VOICE_URL = (
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
    "es/es_MX/claude/high/es_MX-claude-high.onnx"
)
MODELS_DIR = Path.home() / ".piper" / "models"
CHILE = ZoneInfo("America/Santiago")


def ensure_voice() -> Path:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    model = MODELS_DIR / f"{VOICE}.onnx"
    for path, url in ((model, VOICE_URL), (Path(f"{model}.json"), VOICE_URL + ".json")):
        if not path.exists() or path.stat().st_size == 0:
            print(f"Descargando {path.name}...", flush=True)
            tmp = path.with_suffix(path.suffix + ".part")
            urllib.request.urlretrieve(url, tmp)
            tmp.replace(path)
    return model


def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        sys.exit("Falta ffmpeg: instala ffmpeg o 'pip install imageio-ffmpeg'.")


def clean_script(text: str) -> str:
    """Quita lo que no debe leerse en voz alta."""
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)  # enlaces markdown
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_#`>|]", "", text)
    text = re.sub(r"[\U0001F300-\U0001FAFF☀-➿]", "", text)  # emojis
    lines = [ln.strip() for ln in text.splitlines()]
    # Piper hace una pausa por línea: unimos líneas de un mismo párrafo.
    paragraphs, current = [], []
    for ln in lines:
        if ln:
            current.append(ln)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(paragraphs) + "\n"


def synthesize(script: str, mp3_path: Path) -> int:
    model = ensure_voice()
    ffmpeg = find_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        txt = Path(tmp) / "guion.txt"
        wav = Path(tmp) / "voz.wav"
        txt.write_text(clean_script(script), encoding="utf-8")
        subprocess.run(
            [
                sys.executable, "-m", "piper",
                "-m", str(model),
                "-i", str(txt),
                "-f", str(wav),
                "--length-scale", "0.94",
                "--sentence-silence", "0.35",
            ],
            check=True,
        )
        with wave.open(str(wav)) as w:
            seconds = round(w.getnframes() / w.getframerate())
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error", "-i", str(wav),
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ac", "1", "-ar", "22050", "-c:a", "libmp3lame", "-b:a", "40k",
                str(mp3_path),
            ],
            check=True,
        )
    return seconds


def markdown_to_html(md: str) -> str:
    out, in_list = [], False
    for raw in md.splitlines():
        line = html.escape(raw.strip(), quote=False)
        line = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', line)
        line = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", line)
        is_item = line.startswith("- ")
        if in_list and not is_item:
            out.append("</ul>")
            in_list = False
        if not line:
            continue
        if is_item:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{line[2:]}</li>")
        elif line.startswith("#"):
            out.append(f"<p><b>{line.lstrip('#').strip()}</b></p>")
        else:
            out.append(f"<p>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def cdata(text: str) -> str:
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def fmt_duration(seconds: int) -> str:
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def build_feed(cfg: dict, episodes: list[dict]) -> str:
    base = cfg["base_url"].rstrip("/")
    esc = lambda s: html.escape(s, quote=True)  # noqa: E731
    items = []
    for ep in episodes:
        url = f"{base}/episodes/{ep['file']}"
        items.append(
            "    <item>\n"
            f"      <title>{esc(ep['title'])}</title>\n"
            f"      <description>{cdata(ep['description_html'])}</description>\n"
            f"      <content:encoded>{cdata(ep['description_html'])}</content:encoded>\n"
            f"      <enclosure url=\"{esc(url)}\" length=\"{ep['bytes']}\" type=\"audio/mpeg\"/>\n"
            f"      <guid isPermaLink=\"false\">{esc(ep['guid'])}</guid>\n"
            f"      <pubDate>{ep['pub_date']}</pubDate>\n"
            f"      <itunes:duration>{fmt_duration(ep['seconds'])}</itunes:duration>\n"
            "      <itunes:episodeType>full</itunes:episodeType>\n"
            "      <itunes:explicit>false</itunes:explicit>\n"
            "    </item>"
        )
    now = email.utils.format_datetime(datetime.now(timezone.utc))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{esc(cfg['title'])}</title>\n"
        f"    <link>{esc(base)}/</link>\n"
        f"    <atom:link href=\"{esc(base)}/feed.xml\" rel=\"self\" type=\"application/rss+xml\"/>\n"
        f"    <language>{esc(cfg['language'])}</language>\n"
        f"    <description>{esc(cfg['description'])}</description>\n"
        f"    <itunes:summary>{esc(cfg['description'])}</itunes:summary>\n"
        f"    <itunes:author>{esc(cfg['author'])}</itunes:author>\n"
        "    <itunes:owner>\n"
        f"      <itunes:name>{esc(cfg['owner_name'])}</itunes:name>\n"
        f"      <itunes:email>{esc(cfg['owner_email'])}</itunes:email>\n"
        "    </itunes:owner>\n"
        f"    <itunes:image href=\"{esc(base)}/cover.jpg\"/>\n"
        "    <image>\n"
        f"      <url>{esc(base)}/cover.jpg</url>\n"
        f"      <title>{esc(cfg['title'])}</title>\n"
        f"      <link>{esc(base)}/</link>\n"
        "    </image>\n"
        "    <itunes:category text=\"News\">\n"
        "      <itunes:category text=\"Business News\"/>\n"
        "    </itunes:category>\n"
        "    <itunes:explicit>false</itunes:explicit>\n"
        "    <itunes:type>episodic</itunes:type>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        + "\n".join(items)
        + "\n  </channel>\n</rss>\n"
    )


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--date", required=True, help="AAAA-MM-DD, fecha de Chile")
    p.add_argument("--title", required=True)
    p.add_argument("--script", required=True, type=Path)
    p.add_argument("--notes", required=True, type=Path)
    p.add_argument("--feed-only", action="store_true", help="Solo regenerar feed.xml")
    args = p.parse_args()

    cfg = json.loads(CONFIG_JSON.read_text(encoding="utf-8"))
    episodes = json.loads(EPISODES_JSON.read_text(encoding="utf-8")) if EPISODES_JSON.exists() else []

    if not args.feed_only:
        day = datetime.strptime(args.date, "%Y-%m-%d").date()
        mp3 = EPISODES_DIR / f"{day.isoformat()}.mp3"
        seconds = synthesize(args.script.read_text(encoding="utf-8"), mp3)
        published = datetime.combine(day, time(7, 0), CHILE)
        episodes = [e for e in episodes if e["file"] != mp3.name]
        episodes.append(
            {
                "file": mp3.name,
                "title": args.title,
                "description_html": markdown_to_html(args.notes.read_text(encoding="utf-8")),
                "bytes": mp3.stat().st_size,
                "seconds": seconds,
                "guid": f"resumen-economico-{day.isoformat()}",
                "pub_date": email.utils.format_datetime(published),
            }
        )
        print(f"Audio: {mp3.name}, {fmt_duration(seconds)}, {mp3.stat().st_size // 1024} KB")

    episodes.sort(key=lambda e: e["file"], reverse=True)
    for old in episodes[MAX_EPISODES:]:
        path = EPISODES_DIR / old["file"]
        if path.exists():
            path.unlink()
            print(f"Borrado episodio antiguo: {old['file']}")
    episodes = episodes[:MAX_EPISODES]

    EPISODES_JSON.write_text(json.dumps(episodes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    FEED_XML.write_text(build_feed(cfg, episodes), encoding="utf-8")
    print(f"feed.xml actualizado con {len(episodes)} episodios.")


if __name__ == "__main__":
    os.chdir(ROOT)
    main()
