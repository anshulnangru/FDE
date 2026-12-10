"""Audio parser plugins (WAV, MP3, OGG/Opus, FLAC, M4A): cloud transcription (ai.transcribe, Groq Whisper; nothing
runs locally). One segment per transcribed phrase: page 1, y = its time as a fraction of the recording,
`loc` = "00:00:05-00:00:09", conf = exp(avg_logprob). Phrases the model marks as probably not speech are dropped.

Environment: AUDIO_MAX_SECONDS (default 600; longer recordings are refused)."""

import math
import os
import re

from ingest.errors import IngestError
from ingest.registry import Limits, register
from ingest.schema import ParsedDocument, Segment

MAX_SECONDS = float(os.environ.get("AUDIO_MAX_SECONDS", "600"))
NO_SPEECH = 0.6  # Whisper's no_speech_prob above this: silence or noise, not words
# shortcut: cloud Whisper has no voice-activity filter and "hears" these on silence; a recording whose whole
# transcript is only such phrases has no speech. Upgrade to a provider with VAD if real calls get dropped.
SILENCE_PHRASES = {"thank you", "thank you very much", "thanks", "thanks for watching", "thank you for watching", "you",
                   "bye", "okay", "so", "subtitles by the amara org community", ""}
TOP, SPAN = 0.02, 0.83  # keep text above 0.88, where the invoice extractor treats text as a page footer
AUDIO_BRANDS = (b"M4A ", b"M4B ", b"M4P ", b"F4A ", b"F4B ")


def _mpeg_frame(h: bytes) -> bool:
    # frame sync (11 bits), a known MPEG version, layer II/III (layer I is unused and FF FE is a UTF-16 BOM),
    # not the "bad" bitrate index, not the reserved sample rate
    return (len(h) >= 4 and h[0] == 0xFF and h[1] & 0xE0 == 0xE0 and (h[1] >> 3) & 3 != 1 and (h[1] >> 1) & 3 in (1, 2)
            and h[2] >> 4 != 0xF and (h[2] >> 2) & 3 != 3)


def _m4a(h: bytes) -> bool:
    if h[4:8] != b"ftyp":
        return False
    box = h[8:min(int.from_bytes(h[:4], "big"), len(h))]  # major brand, version, compatible brands
    return any(box[i:i + 4] in AUDIO_BRANDS for i in range(0, len(box), 4))


CONTAINERS = {  # name: (mime, extension, magic test)
    "wav": ("audio/wav", "wav", lambda h: h[:4] == b"RIFF" and h[8:12] == b"WAVE"),
    "mp3": ("audio/mpeg", "mp3", lambda h: h.startswith(b"ID3") or _mpeg_frame(h)),
    "ogg": ("audio/ogg", "ogg", lambda h: h.startswith(b"OggS")),
    "flac": ("audio/flac", "flac", lambda h: h.startswith(b"fLaC")),
    "m4a": ("audio/mp4", "m4a", _m4a),
}


class AudioParser:
    version = "2+cloud-whisper"

    def __init__(self, name: str):
        self.name = f"audio-{name}"
        self.mime, self.extension, self._magic = CONTAINERS[name]

    def sniff(self, head: bytes) -> bool:
        return bool(self._magic(head))

    def parse(self, data: bytes, limits: Limits) -> ParsedDocument:
        import ai

        try:
            r = ai.transcribe(data, f"audio.{self.extension}", timeout=limits.ocr_timeout_s)
        except ai.Unavailable as e:
            raise IngestError("TRANSCRIPTION_UNAVAILABLE", f"Audio needs the cloud transcription service, which is unavailable: {e}") from None
        except ValueError as e:
            raise IngestError("CORRUPT", f"The audio cannot be decoded: {e}") from None
        duration = float(r.get("duration") or 0)
        if duration > MAX_SECONDS:
            raise IngestError("TOO_LARGE", f"The recording is longer than the {MAX_SECONDS:g}-second limit.")
        segs = []
        for p in r.get("segments") or []:
            text, start, end = (p.get("text") or "").strip(), float(p.get("start", 0)), float(p.get("end", 0))
            if not text or float(p.get("no_speech_prob") or 0) > NO_SPEECH or duration <= 0:
                continue
            y0, y1 = min(start / duration, 1.0), min(max(end, start) / duration, 1.0)
            segs.append(Segment(1, text, (0.05, TOP + y0 * SPAN, 0.95, TOP + max(y1, y0 + 1e-4) * SPAN),
                                round(min(max(math.exp(float(p.get("avg_logprob") or 0)), 0.0), 1.0), 3),
                                f"{_hms(start)}-{_hms(end)}"))
        if not segs or all(re.sub(r"[^a-z ]", "", s.text.lower()).strip() in SILENCE_PHRASES for s in segs):
            raise IngestError("NO_TEXT", "No speech could be transcribed from the recording.")
        return ParsedDocument(f"{self.name}/{self.version}", self.mime, 1, segs)


def _hms(t: float) -> str:
    t = int(t)
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


for _name in CONTAINERS:
    register(AudioParser(_name))
