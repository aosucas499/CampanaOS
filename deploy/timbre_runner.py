#!/usr/bin/env python3
"""
CampanaOS - Ejecutor Puntual de Audio (Python 3.8-3.13+, modo systemd .timer)
Compatible con Ubuntu 20/22/24 y Raspberry Pi OS Bookworm/Trixie (32-bit armhf / 64-bit arm64).
Reproductor configurado: mpv (default)
"""

import argparse
import datetime
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "schedule.json"
AUDIO_DIR = BASE_DIR / "audio"
LOG_PATH = BASE_DIR / "timbre.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
    ],
)
logger = logging.getLogger("CampanaOS-Audio")


def synthesize_tone_wav(tone_id: str, preset: Optional[str], target_path: Path) -> None:
    """Genera un archivo WAV limpio si no se proporcionó un MP3/WAV personalizado."""
    if target_path.exists():
        return
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    sample_rate = 44100
    kind = preset or tone_id

    notes: List[tuple] = []
    if "westminster" in kind:
        seq = [659.25, 523.25, 587.33, 392.0]
        for idx, freq in enumerate(seq):
            notes.append((idx * 0.52, 1.3, freq, 0.5))
    elif "soft" in kind:
        for idx, freq in enumerate([523.25, 659.25, 783.99, 1046.5]):
            notes.append((idx * 0.25, 1.4, freq, 0.45))
    elif "recess" in kind:
        notes = [(0.0, 1.1, 880.0, 0.55), (0.32, 1.3, 1174.66, 0.55)]
    elif "evacuation" in kind:
        for idx in range(5):
            notes.append((idx * 0.7, 0.35, 880.0, 0.6))
            notes.append((idx * 0.7 + 0.35, 0.35, 620.0, 0.6))
    else:
        for idx in range(28):
            notes.append((idx * 0.075, 0.16, 1180.0 + (idx % 2) * 20.0, 0.42))

    total_duration = max((start + dur for start, dur, _, _ in notes), default=2.0)
    total_samples = int(sample_rate * total_duration)
    buffer = [0.0] * total_samples

    for start, dur, freq, amp in notes:
        s_idx = int(start * sample_rate)
        n_len = int(dur * sample_rate)
        for i in range(n_len):
            pos = s_idx + i
            if pos >= total_samples:
                break
            t = i / sample_rate
            env = math.exp(-2.8 * t) * min(1.0, t / 0.01)
            val = amp * env * (
                math.sin(2.0 * math.pi * freq * t)
                + 0.35 * math.sin(2.0 * math.pi * freq * 2.0 * t)
            )
            buffer[pos] += val

    with wave.open(str(target_path), "w") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        frames = bytearray()
        for sample in buffer:
            clamped = max(-0.98, min(0.98, sample))
            frames.extend(struct.pack("<h", int(clamped * 32767)))
        wav_file.writeframes(bytes(frames))


def detect_pulse_sink(output_dev: str) -> Optional[str]:
    """Detecta el sink activo en PipeWire (pipewire-pulse) / PulseAudio evitando HDMI cuando se pide Jack 3.5 mm."""
    if output_dev == "default" or not shutil.which("pactl"):
        return None
    try:
        res = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True, timeout=3)
        if res.returncode != 0:
            return None
        sinks: List[str] = []
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                sinks.append(parts[1])

        if output_dev == "hw:0,0":
            for sink in sinks:
                low = sink.lower()
                if "hdmi" not in low and any(k in low for k in ("headphone", "analog", "bcm2835", "lineout")):
                    return sink
        elif output_dev == "hdmi":
            for sink in sinks:
                if "hdmi" in sink.lower():
                    return sink
        elif output_dev == "usb-audio":
            for sink in sinks:
                if "usb" in sink.lower():
                    return sink
    except Exception:
        pass
    return None


def detect_alsa_device(output_dev: str) -> Optional[str]:
    """Resuelve la tarjeta ALSA real en /proc/asound/cards (en Pi 4 Trixie, Headphones suele ser tarjeta 1 o 2)."""
    if output_dev == "default":
        return None
    cards_path = Path("/proc/asound/cards")
    if cards_path.exists():
        try:
            text = cards_path.read_text(encoding="utf-8", errors="ignore")
            entries: List[tuple] = []
            for line in text.splitlines():
                m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]:\s*(.*)$", line)
                if m:
                    entries.append((m.group(1), m.group(2).strip(), m.group(3).lower()))

            if output_dev == "hw:0,0":
                for _, card_id, desc in entries:
                    low_id = card_id.lower()
                    if "hdmi" in low_id or "hdmi" in desc:
                        continue
                    if any(k in low_id or k in desc for k in ("headphone", "bcm2835", "analog", "pch")):
                        return "plughw:CARD={0},DEV=0".format(card_id)
                for _, card_id, desc in entries:
                    if "hdmi" not in card_id.lower() and "hdmi" not in desc:
                        return "plughw:CARD={0},DEV=0".format(card_id)
            elif output_dev == "hdmi":
                for _, card_id, desc in entries:
                    if "hdmi" in card_id.lower() or "hdmi" in desc:
                        return "plughw:CARD={0},DEV=0".format(card_id)
            elif output_dev == "usb-audio":
                for _, card_id, desc in entries:
                    if "usb" in card_id.lower() or "usb" in desc:
                        return "plughw:CARD={0},DEV=0".format(card_id)
        except Exception:
            pass
    return output_dev if output_dev.startswith("hw:") or output_dev.startswith("plughw:") else None


def build_player_command(
    backend: str,
    volume: int,
    output_dev: str,
    audio_path: Path,
    start_sec: float = 0.0,
    play_duration: float = 0.0,
) -> List[str]:
    pulse_sink = detect_pulse_sink(output_dev)
    alsa_dev = detect_alsa_device(output_dev)

    if backend == "mpv":
        cmd = ["mpv", "--no-video", "--really-quiet", "--volume={0}".format(volume)]
        if start_sec > 0:
            cmd.append("--start={0:.2f}".format(start_sec))
        if play_duration > 0:
            cmd.append("--length={0:.2f}".format(play_duration))
        if output_dev != "default":
            if pulse_sink:
                cmd.append("--audio-device=pulse/{0}".format(pulse_sink))
            elif alsa_dev:
                cmd.append("--audio-device=alsa/{0}".format(alsa_dev))
        cmd.append(str(audio_path))
        return cmd
    if backend == "paplay":
        cmd = ["paplay"]
        if pulse_sink:
            cmd.extend(["--device", pulse_sink])
        cmd.append(str(audio_path))
        return cmd
    if backend == "mpg123":
        return ["mpg123", "-q", str(audio_path)]
    cmd = ["aplay", "-q"]
    if alsa_dev:
        cmd.extend(["-D", alsa_dev])
    cmd.append(str(audio_path))
    return cmd


def trim_audio_segment(
    audio_path: Path,
    start_sec: float,
    play_duration: float,
    target_ext: str,
) -> Optional[Path]:
    """Recorta temporalmente el fragmento solicitado con ffmpeg para reproductores sin --start/--length."""
    if not shutil.which("ffmpeg") or (start_sec <= 0 and play_duration <= 0):
        return None
    tmp_dir = Path(tempfile.mkdtemp(prefix="campana-trim-"))
    out_path = tmp_dir / ("segment" + target_ext)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if start_sec > 0:
        cmd.extend(["-ss", "{0:.2f}".format(start_sec)])
    cmd.extend(["-i", str(audio_path)])
    if play_duration > 0:
        cmd.extend(["-t", "{0:.2f}".format(play_duration)])
    cmd.append("-vn")
    if target_ext == ".wav":
        cmd.extend(["-acodec", "pcm_s16le"])
    else:
        cmd.extend(["-acodec", "libmp3lame", "-q:a", "2"])
    cmd.append(str(out_path))
    try:
        res = subprocess.run(cmd, check=False, timeout=45)
        if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            return out_path
    except Exception as exc:
        logger.warning("ffmpeg no pudo recortar el fragmento: %s", exc)
    shutil.rmtree(str(tmp_dir), ignore_errors=True)
    return None


def play_audio(
    tone: Dict[str, Any],
    hardware: Dict[str, Any],
    start_sec: float = 0.0,
    play_duration: float = 0.0,
) -> bool:
    backend = str(hardware.get("audioBackend", "mpv"))
    volume = int(hardware.get("masterVolume", 85))
    output_dev = str(hardware.get("audioOutput", "default"))
    tone_id = str(tone.get("id", "classic-bell"))
    filename = str(tone.get("fileName") or "{0}.wav".format(tone_id))
    audio_path = AUDIO_DIR / filename

    safe_start = max(0.0, float(start_sec or 0.0))
    safe_dur = max(0.0, float(play_duration or 0.0))

    if not audio_path.exists():
        fallback_wav = AUDIO_DIR / "{0}.wav".format(tone_id)
        synthesize_tone_wav(tone_id, tone.get("synthPreset"), fallback_wav)
        audio_path = fallback_wav

    effective_path = audio_path
    effective_start = safe_start
    effective_dur = safe_dur
    trimmed_path: Optional[Path] = None

    if backend != "mpv" and (safe_start > 0 or safe_dur > 0):
        target_ext = ".mp3" if backend == "mpg123" else ".wav"
        trimmed_path = trim_audio_segment(audio_path, safe_start, safe_dur, target_ext)
        if trimmed_path is not None:
            effective_path = trimmed_path
            effective_start = 0.0
            effective_dur = 0.0

    run_timeout = max(90, int(safe_dur) + 25) if safe_dur > 0 else 300
    mpv_trim_args: List[str] = []
    if safe_start > 0:
        mpv_trim_args.append("--start={0:.2f}".format(safe_start))
    if safe_dur > 0:
        mpv_trim_args.append("--length={0:.2f}".format(safe_dur))

    try:
        cmd = build_player_command(backend, volume, output_dev, effective_path, effective_start, effective_dur)
        logger.info("Reproduciendo audio: %s", " ".join(cmd))

        try:
            res = subprocess.run(cmd, check=False, timeout=run_timeout)
            if res.returncode == 0:
                return True
            logger.warning("El reproductor '%s' devolvió código %s; probando fallback PipeWire/ALSA.", backend, res.returncode)
        except FileNotFoundError:
            logger.warning("Reproductor '%s' no encontrado; probando fallback PipeWire/ALSA.", backend)
        except Exception as exc:
            logger.warning("Error ejecutando '%s': %s", backend, exc)

        # Fallback 1: PipeWire / PulseAudio genérico (compartido en Trixie Desktop)
        try:
            res_pw = subprocess.run(
                ["mpv", "--no-video", "--really-quiet", "--ao=pulse", "--volume={0}".format(volume)]
                + mpv_trim_args
                + [str(audio_path)],
                check=False,
                timeout=run_timeout,
            )
            if res_pw.returncode == 0:
                return True
        except Exception:
            pass

        # Fallback 2: ALSA directo apuntando a la tarjeta resuelta (o default)
        alsa_dev = detect_alsa_device(output_dev)
        try:
            if effective_path.suffix.lower() == ".wav" and (effective_start == 0 and effective_dur == 0):
                aplay_cmd = ["aplay", "-q"]
                if alsa_dev:
                    aplay_cmd.extend(["-D", alsa_dev])
                aplay_cmd.append(str(effective_path))
                res_alsa = subprocess.run(aplay_cmd, check=False, timeout=run_timeout)
                return res_alsa.returncode == 0
            else:
                mpv_alsa = ["mpv", "--no-video", "--really-quiet", "--ao=alsa", "--volume={0}".format(volume)] + mpv_trim_args
                if alsa_dev:
                    mpv_alsa.append("--audio-device=alsa/{0}".format(alsa_dev))
                mpv_alsa.append(str(audio_path))
                res_alsa = subprocess.run(mpv_alsa, check=False, timeout=run_timeout)
                return res_alsa.returncode == 0
        except Exception as exc:
            logger.error("Fallback ALSA falló: %s", exc)
            return False
    finally:
        if trimmed_path is not None:
            shutil.rmtree(str(trimmed_path.parent), ignore_errors=True)


def append_execution_log(label: str, tone_name: str, source: str, status: str) -> None:
    """Registra el resultado real del toque automático en schedule.json."""
    lock_path = CONFIG_PATH.parent / ".schedule.lock"
    now_local = datetime.datetime.now()
    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "id": "log-" + uuid.uuid4().hex[:8],
        "timestamp": now_utc,
        "timeDisplay": now_local.strftime("%H:%M:%S"),
        "label": label,
        "toneName": tone_name,
        "source": source,
        "status": status,
    }
    lock_fh = None
    try:
        lock_fh = open(str(lock_path), "w", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        logs = data.get("logs", [])
        if not isinstance(logs, list):
            logs = []
        data["logs"] = [entry] + logs[:119]
        tmp_path = CONFIG_PATH.parent / ".schedule.json.tmp"
        tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp_path), str(CONFIG_PATH))
    except Exception as exc:
        logger.warning("No se pudo guardar el registro en schedule.json: %s", exc)
    finally:
        if lock_fh is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except Exception:
                pass


def is_holiday(today: datetime.date, holidays: List[Dict[str, Any]]) -> Optional[str]:
    today_iso = today.isoformat()
    for h in holidays:
        start = str(h.get("startDate", ""))
        end = str(h.get("endDate", start))
        if start <= today_iso <= end:
            return str(h.get("name", "Festivo"))
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Ejecutor puntual de audio CampanaOS")
    parser.add_argument("--schedule-id", help="ID del toque en schedule.json")
    parser.add_argument("--tone-id", help="Reproduce inmediatamente un tono concreto por ID")
    parser.add_argument("--test-audio", action="store_true", help="Reproduce el primer tono configurado")
    parser.add_argument("--start-sec", type=float, default=0.0, help="Segundo inicial de reproducción")
    parser.add_argument("--duration-sec", type=float, default=0.0, help="Duración máxima en segundos")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    hardware = config.get("hardware", {})
    tones_list = config.get("tones", [{"id": "classic-bell", "fileName": "classic-bell.wav"}])
    tones_map = {t["id"]: t for t in tones_list}

    if args.test_audio:
        ok = play_audio(tones_list[0], hardware, args.start_sec, args.duration_sec)
        sys.exit(0 if ok else 1)

    if args.tone_id:
        tone = tones_map.get(args.tone_id, tones_list[0])
        ok = play_audio(tone, hardware, args.start_sec, args.duration_sec)
        sys.exit(0 if ok else 1)

    if not args.schedule_id:
        logger.error("Debe especificarse --schedule-id, --tone-id o --test-audio.")
        sys.exit(1)

    active_profile_id = config.get("activeProfileId")
    profiles = {p["id"]: p for p in config.get("profiles", [])}
    active_profile = profiles.get(active_profile_id, {})

    schedules = {s["id"]: s for s in config.get("schedules", [])}
    item = schedules.get(args.schedule_id)
    if not item or not item.get("enabled", True):
        logger.info("Toque %s deshabilitado o inexistente.", args.schedule_id)
        return

    if item.get("profileId") != active_profile_id:
        logger.info("Toque %s pertenece a otro perfil; omitido.", args.schedule_id)
        return

    tone = tones_map.get(item.get("toneId"), tones_list[0])
    tone_name = str(tone.get("name", "Timbre estándar"))
    label = str(item.get("label", "Toque escolar"))

    if active_profile.get("isSilent", False):
        logger.info("Perfil en Modo Silencio; toque %s omitido.", args.schedule_id)
        append_execution_log(label, tone_name, "automatico", "silenciado")
        return

    holiday_name = is_holiday(datetime.date.today(), config.get("holidays", []))
    if holiday_name:
        logger.info("Día festivo (%s); toque %s omitido.", holiday_name, args.schedule_id)
        append_execution_log("{0} ({1})".format(label, holiday_name), tone_name, "automatico", "omitido-festivo")
        return

    item_start = float(item.get("startSec") or 0.0)
    item_dur = float(item.get("playDurationSec") or 0.0)
    logger.info("Ejecutando toque systemd: %s (%s)", item.get("label"), item.get("time"))
    ok = play_audio(
        tone,
        hardware,
        args.start_sec if args.start_sec > 0 else item_start,
        args.duration_sec if args.duration_sec > 0 else item_dur,
    )
    append_execution_log(label, tone_name, "automatico", "completado" if ok else "error-audio")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
