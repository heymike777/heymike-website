#!/usr/bin/env python3
"""Burn speech captions into an MP4 and save a matching SRT for editing.

Requires FFmpeg, ffprobe and Pillow (`python3 -m pip install Pillow`).
Set OPENAI_API_KEY to transcribe with Whisper, or pass --srt to render offline.
OpenAI has scheduled the shutdown of whisper-1 for February 26, 2027.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont


TRANSCRIPTIONS_URL = "https://api.openai.com/v1/audio/transcriptions"
MAX_UPLOAD_BYTES = 25_000_000
DEFAULT_FONTS = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "DejaVuSans-Bold.ttf",
)
TIMESTAMP = r"\d{2,}:\d{2}:\d{2}[,.]\d{3}"


@dataclass
class Cue:
    start: int
    end: int
    text: str


def probe(path):
    result = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path),
    ])
    streams = json.loads(result)["streams"]
    video = next((stream for stream in streams if stream["codec_type"] == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("The input has no video stream.")
    audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
    width, height = video["width"], video["height"]
    rotation = next((side["rotation"] for side in video.get("side_data_list", [])
                     if "rotation" in side), 0)
    if round(rotation / 90) % 2:
        width, height = height, width
    return width, height, audio


def transcribe(audio_path, api_key, language, prompt):
    if audio_path.stat().st_size >= MAX_UPLOAD_BYTES:
        raise ValueError("The extracted audio exceeds Whisper's 25 MB upload limit. Trim or split the video.")

    boundary = uuid4().hex
    fields = {"model": "whisper-1", "response_format": "srt"}
    if language:
        fields["language"] = language
    if prompt:
        fields["prompt"] = prompt
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.extend([
        (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
         'filename="audio.m4a"\r\nContent-Type: audio/mp4\r\n\r\n').encode(),
        audio_path.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    request = Request(TRANSCRIPTIONS_URL, data=b"".join(parts), headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with urlopen(request, timeout=600) as response:
            return response.read().decode("utf-8-sig")
    except HTTPError as error:
        try:
            message = json.load(error)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = error.reason
        raise ValueError(f"Whisper API returned HTTP {error.code}: {str(message).replace(api_key, '[redacted]')}") from None
    except URLError as error:
        raise ValueError(f"Could not reach the Whisper API: {error.reason}") from None


def milliseconds(timestamp):
    hours, minutes, seconds, fraction = map(int, re.split(r"[:,.]", timestamp))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + fraction


def read_srt(text):
    cues = []
    for block in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").strip()):
        if not block:
            continue
        lines = block.splitlines()
        if lines[0].strip().isdigit():
            lines = lines[1:]
        timing = None
        if lines:
            timing = re.match(rf"^\s*({TIMESTAMP})\s*-->\s*({TIMESTAMP})(?:\s|$)", lines[0])
        if timing is None:
            raise ValueError("The transcription did not contain valid SRT timing.")
        start, end = map(milliseconds, timing.groups())
        caption = "\n".join(lines[1:]).strip()
        if start < end and caption:
            cues.append(Cue(start, end, caption))
    if not cues:
        raise ValueError("No timed speech was found.")

    # Give a newly starting caption priority when two cues overlap.
    cues.sort(key=lambda cue: cue.start)
    for current, following in zip(cues, cues[1:]):
        current.end = min(current.end, following.start)
    return [cue for cue in cues if cue.start < cue.end]


def srt_timestamp(milliseconds):
    seconds, fraction = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{fraction:03}"


def caption_font(size, font_path):
    for path in (str(font_path),) if font_path else DEFAULT_FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise ValueError("Could not load a bold font. Pass --font /path/to/font.ttf.")


def wrap_caption(text, font, max_width):
    lines = []
    for paragraph in text.splitlines():
        remaining = paragraph.strip()
        while remaining:
            cut = len(remaining)
            while cut > 1 and font.getlength(remaining[:cut]) > max_width:
                cut -= 1
            if cut < len(remaining) and " " in remaining[:cut + 1]:
                cut = remaining.rfind(" ", 0, cut + 1)
            lines.append(remaining[:cut])
            remaining = remaining[cut:].lstrip()
    return "\n".join(lines)


def build_overlay(staging, cues, width, height, font_path):
    scale = min(width, height)
    font = caption_font(max(10, round(scale * 0.053)), font_path)
    stroke = max(1, round(font.size * 0.055))
    spacing = round(font.size * 0.13)
    margin = max(3, round(height * 0.07))
    strip_width = min(width, 2 * round(width * 0.46))
    measurements = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    boxes = []
    for cue in cues:
        cue.text = wrap_caption(cue.text, font, strip_width - 4 * stroke)
        box = measurements.multiline_textbbox((0, 0), cue.text, font=font,
                                               spacing=spacing, stroke_width=stroke, align="center")
        boxes.append(box)
    strip_height = max(box[3] - box[1] for box in boxes) + 2 * stroke
    if strip_height + margin > height:
        raise ValueError("A caption is too tall for the video. Shorten it in the SRT or use a narrower font.")
    image = Image.new("RGBA", (strip_width, strip_height))
    image.save(staging / "blank.png")

    timeline = ["ffconcat version 1.0"]

    def frame(filename, duration=None):
        timeline.extend([f"file {filename}", "option framerate 1000"])
        if duration is not None:
            timeline.append(f"duration {duration / 1000:.3f}")

    cursor = 0
    for index, (cue, box) in enumerate(zip(cues, boxes)):
        if cursor < cue.start:
            frame("blank.png", cue.start - cursor)
        filename = f"cue-{index:06d}.png"
        image = Image.new("RGBA", (strip_width, strip_height))
        x = (strip_width - box[0] - box[2]) / 2
        y = strip_height - stroke - box[3]
        ImageDraw.Draw(image).multiline_text((x, y), cue.text, fill="white", font=font,
                                              stroke_width=stroke, stroke_fill="black",
                                              spacing=spacing, align="center")
        image.save(staging / filename)
        frame(filename, cue.end - cue.start)
        cursor = cue.end
    frame("blank.png")
    (staging / "captions.ffconcat").write_text("\n".join(timeline) + "\n", encoding="utf-8")
    return margin


def run(args):
    source = args.video.expanduser().resolve(strict=True)
    output = args.output or source.with_name(f"{source.stem}-captions.mp4")
    output = output.expanduser().absolute()
    if output.suffix.lower() != ".mp4":
        raise ValueError("The output filename must end in .mp4.")
    sidecar = output.with_suffix(".srt")
    for target in (output, sidecar):
        if target.exists() or target.is_symlink():
            raise ValueError(f"Output already exists: {target}. Choose a new name with --output.")
    if not output.parent.is_dir():
        raise ValueError(f"Output folder does not exist: {output.parent}")
    for executable in ("ffmpeg", "ffprobe"):
        if shutil.which(executable) is None:
            raise ValueError(f"{executable} is required and must be on PATH.")
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not args.srt and not api_key:
        raise ValueError("Set OPENAI_API_KEY, or pass --srt to render an existing subtitle file.")
    width, height, audio = probe(source)

    with tempfile.TemporaryDirectory(prefix=".captions-", dir=output.parent) as temp:
        staging = Path(temp)
        ffmpeg = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error"]
        if args.srt:
            raw_srt = args.srt.expanduser().read_text(encoding="utf-8-sig")
        else:
            if audio is None:
                raise ValueError("The input has no audio stream to transcribe.")
            print("Extracting audio and transcribing with Whisper…", flush=True)
            audio_path = staging / "audio.m4a"
            subprocess.run(ffmpeg + [
                "-i", str(source), "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
                "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "64k", str(audio_path),
            ], check=True)
            raw_srt = transcribe(audio_path, api_key, args.language, args.prompt)

        cues = read_srt(raw_srt)
        margin = build_overlay(staging, cues, width, height, args.font)
        srt_path = staging / "captions.srt"
        srt_path.write_text("\n".join(
            f"{index}\n{srt_timestamp(cue.start)} --> {srt_timestamp(cue.end)}\n{cue.text}\n"
            for index, cue in enumerate(cues, 1)
        ), encoding="utf-8")

        rendered = staging / "rendered.mp4"
        audio_args = ["-c:a", "copy"] if audio and audio["codec_name"] == "aac" else ["-c:a", "aac", "-b:a", "192k"]
        print(f"Rendering {len(cues)} captions…", flush=True)
        subprocess.run(ffmpeg + [
            "-i", str(source), "-f", "concat", "-safe", "0", "-i", str(staging / "captions.ffconcat"),
            "-filter_complex",
            f"[0:V:0][1:v]overlay=x=(W-w)/2:y=H-h-{margin},pad=ceil(iw/2)*2:ceil(ih/2)*2[v]",
            "-map", "[v]", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-fps_mode", "passthrough", *audio_args,
            "-movflags", "+faststart", str(rendered),
        ], check=True)

        os.link(srt_path, sidecar)
        try:
            os.link(rendered, output)
        except OSError:
            sidecar.unlink()
            raise

    print(output)
    print(sidecar)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, help="input video")
    parser.add_argument("-o", "--output", type=Path, help="output MP4 (default: VIDEO-captions.mp4)")
    parser.add_argument("--language", help="speech language such as en or ru (default: auto-detect)")
    parser.add_argument("--prompt", help="names or terms to help Whisper spell correctly")
    parser.add_argument("--srt", type=Path, help="use an existing SRT and skip transcription")
    parser.add_argument("--font", type=Path, help="TTF or OTF font to use for burned-in captions")
    try:
        run(parser.parse_args())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
