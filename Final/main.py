import os
import queue
import sys
import threading
import time
import warnings
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))
sys.path.append(str(ROOT / "Hey_Kate"))
warnings.filterwarnings("ignore")  # keep third-party model-loading warnings out of the console


def _status(message: str) -> None:
    print(f"[Kate] {message}", flush=True)


_status("Starting up...")
_status("Loading speech recognition (the first run may download model weights)...")
from ASR.main import asr, warmup as warmup_asr  # noqa: E402
from ASR.record import InterruptDetector, calibrate, get_speech_end_time  # noqa: E402
_status("Loading the voice...")
from TTS.main import (audio_from_futures, cancel_futures, clean_text,  # noqa: E402
                      stream_generate_audio, submit_text, warmup)
_status("Loading the assistant and wake word...")
from LLM.automatization import scheduler_loop  # noqa: E402
from LLM.main import (TurnCancelled, ask, llm_error_reply,  # noqa: E402
                      reset_memory, split_continue)
from Hey_Kate.listen_kate import CHUNK_BYTES, SAMPLE_RATE, feed, load_model  # noqa: E402

MODEL_CONFIG = ROOT / "Hey_Kate" / "hey_kate.json"
OUTPUT_WAV = "output_custom_voice.wav"
LOG_FILE = ROOT / "conversation_log.txt"

BARGE_IN = True              # let the user cut Kate off by simply talking over her
INTERRUPT_GAIN = 2.0         # mic level must beat ambient noise by this much to count
INTERRUPT_MIN_SECONDS = 0.35 # continuous speech needed to stop playback
INTERRUPT_IGNORE = 0.5       # deaf window when playback starts, so Kate cannot trigger herself
INTERRUPT_ECHO_MARGIN = 1.15 # safety margin on Kate's expected self-echo at the mic
SOUND_CUES = os.getenv("KATE_SOUND_CUES", "1").strip().lower() not in {"0", "false", "no", "off"}
_SPEAK_LOCK = threading.Lock()  # the automation scheduler speaks too: never two voices at once
_OUTPUT_STREAM = None  # keep PortAudio open so each reply avoids device startup latency
_WAKE_MODEL = None
_WAKE_FEATURES = None
_WAKE_CONFIG = None

RESET_PHRASES = ("forget everything", "forget our conversation",
                 "clear your memory", "reset your memory")
STOP_PHRASES = {"stop", "stop talking", "be quiet", "shut up", "hush", "never mind", "that is enough"}
REPEAT_PHRASES = ("repeat that", "say that again", "say it again",
                  "come again", "what did you say", "pardon")
EXIT_PHRASES = {"goodbye", "bye", "goodbye kate", "bye kate",
                "good night", "good night kate", "shut down", "quit"}


def _normalize(text: str) -> str:
    """Lowercase an utterance and strip the punctuation ASR may add."""
    return text.strip().strip(".!?\"' ,;:").lower()


def log_line(who: str, text: str) -> None:
    """Append one line to the conversation log, so a chat can be reviewed later."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {who}: {text}\n")
    except OSError as exc:
        print(f"Could not write {LOG_FILE}: {exc}")


def _greeting() -> str:
    hour = time.localtime().tm_hour
    part = "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
    return f"{part}. Kate is ready."


def _reset_wake_state(obj) -> bool:
    reset = getattr(obj, "reset", None)
    if callable(reset):
        try:
            reset()
            return True
        except Exception:
            return False
    return True


def wait_for_wake_word(model_config=MODEL_CONFIG):
    global _WAKE_MODEL, _WAKE_FEATURES, _WAKE_CONFIG
    config = str(model_config)
    if _WAKE_MODEL is None or _WAKE_CONFIG != config:
        _WAKE_MODEL, _WAKE_FEATURES = load_model(model_config)
        _WAKE_CONFIG = config
    elif not (_reset_wake_state(_WAKE_MODEL) and _reset_wake_state(_WAKE_FEATURES)):
        _WAKE_MODEL, _WAKE_FEATURES = load_model(model_config)
    mww, features = _WAKE_MODEL, _WAKE_FEATURES
    audio_q: "queue.Queue[bytes]" = queue.Queue()
    buf = b""

    def callback(indata, frames, time_info, status):
        if status:
            print(status, file=sys.stderr)
        audio_q.put(bytes(indata))

    print("Listening for 'Hey Kate'... (Ctrl+C to quit)", flush=True)
    with sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                           blocksize=1280, callback=callback):
        while True:
            buf += audio_q.get()
            while len(buf) >= CHUNK_BYTES:
                chunk, buf = buf[:CHUNK_BYTES], buf[CHUNK_BYTES:]
                fired, certainty = feed(mww, features, chunk)
                if fired:
                    pct = f"{certainty:.1f}%" if certainty is not None else "?"
                    print(f">>> Hey Kate detected (certainty {pct})", flush=True)
                    return


def _audio_level(frame: np.ndarray) -> float:
    """RMS loudness of an int16 audio frame mapped to 0..1 for the screen glow."""
    return min(1.0, float(np.sqrt(np.mean(np.square(frame, dtype=np.float64)))) / 32768.0 * 4.0)


def _play_audio(chunk_iter, output_wav=OUTPUT_WAV, interrupt=None, save=True, audio_sink=None,
                detector=None):
    """Play (audio, sample_rate) chunks and optionally save them; return first-audio timestamp."""
    chunks = []
    sr = None
    output_latency = 0.0
    t_first_audio = None
    stop = interrupt.is_set if interrupt is not None else None
    try:
        for chunk, chunk_sr in chunk_iter:
            if stop is not None and stop():
                break
            if sr is None:
                sr = chunk_sr
                _ensure_output_stream(sr)
                output_latency = _output_latency()
            if t_first_audio is None:
                t_first_audio = time.monotonic()
            pcm = np.clip(np.asarray(chunk, dtype=np.float32), -1.0, 1.0)
            pcm16 = (pcm * 32767.0).astype("int16")
            frame_samples = max(1, int(sr * 0.02))
            for start in range(0, len(pcm16), frame_samples):
                if stop is not None and stop():
                    break
                frame = pcm16[start:start + frame_samples]
                _OUTPUT_STREAM.write(frame.tobytes())
                if detector is not None:
                    detector.note_playback(frame, sr, output_latency)
            chunks.append(pcm)
            if audio_sink is not None:
                audio_sink.append(pcm)
    finally:
        if stop is not None and stop():
            _flush_output_stream()
        if save and chunks and sr is not None:
            sf.write(output_wav, np.concatenate(chunks), sr)
    return t_first_audio


def speak_streaming(input_text, output_wav=OUTPUT_WAV, interrupt=None, save=True, audio_sink=None):
    """Play TTS audio as it is generated, chunk by chunk, and save the full wav.

    `interrupt` is an optional threading.Event; playback stops as soon as it is
    set (the user started talking over Kate). Returns the monotonic timestamp of
    the first chunk written to the output stream, or None if there was nothing
    to say.
    """
    stop = interrupt.is_set if interrupt is not None else None
    with _SPEAK_LOCK:
        return _play_audio(
            stream_generate_audio(input_text, stop=stop),
            output_wav=output_wav, interrupt=interrupt, save=save, audio_sink=audio_sink,
        )


def _ensure_output_stream(sample_rate: int):
    """Open the speaker once and reuse it for every reply."""
    global _OUTPUT_STREAM
    if _OUTPUT_STREAM is None:
        _OUTPUT_STREAM = sd.RawOutputStream(
            samplerate=sample_rate, channels=1, dtype="int16", blocksize=0
        )
        _OUTPUT_STREAM.start()


def _output_latency() -> float:
    """Seconds between handing a frame to PortAudio and hearing it (for echo alignment)."""
    latency = getattr(_OUTPUT_STREAM, "latency", 0.0)
    if isinstance(latency, (tuple, list)):
        latency = latency[-1] if latency else 0.0
    try:
        return max(0.0, float(latency))
    except (TypeError, ValueError):
        return 0.0


def _close_output_stream():
    global _OUTPUT_STREAM
    if _OUTPUT_STREAM is not None:
        _OUTPUT_STREAM.stop()
        _OUTPUT_STREAM.close()
        _OUTPUT_STREAM = None


def _flush_output_stream():
    """Drop audio already queued on the speaker when the user interrupts Kate."""
    global _OUTPUT_STREAM
    if _OUTPUT_STREAM is None:
        return
    try:
        _OUTPUT_STREAM.abort()
    except Exception:
        pass
    try:
        _OUTPUT_STREAM.start()
    except Exception:
        try:
            _OUTPUT_STREAM.close()
        except Exception:
            pass
        _OUTPUT_STREAM = None


def _earcon(kind: str = "wake") -> None:
    """A short, soft tone so the user knows Kate heard the wake word."""
    if not SOUND_CUES:
        return
    sr = 24000
    notes = ((660.0, 0.055), (990.0, 0.085)) if kind == "wake" else ((392.0, 0.08), (294.0, 0.11))
    pieces = []
    for frequency, seconds in notes:
        n = max(1, int(sr * seconds))
        t = np.arange(n, dtype=np.float32) / sr
        attack = np.minimum(1.0, t / 0.006)
        release = np.minimum(1.0, (seconds - t) / 0.015)
        envelope = attack * release * np.exp(-t * 7.0)
        tone = np.sin(2.0 * np.pi * frequency * t) * envelope * 0.11
        pieces.append(tone.astype(np.float32))
        pieces.append(np.zeros(int(sr * 0.012), dtype=np.float32))
    audio = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    if not audio.size:
        return
    try:
        _ensure_output_stream(sr)
        pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("int16")
        _OUTPUT_STREAM.write(pcm.tobytes())
        # Wait until the cue should have left the speaker so it is not picked
        # up as speech by the microphone stream that opens right afterwards.
        time.sleep(audio.size / float(sr) + _output_latency() + 0.03)
    except Exception as exc:
        print(f"Could not play sound cue: {exc}")


def _ask_and_speak(text: str):
    """Start speaking complete safe sentences while the LLM is still generating."""
    ready = queue.Queue()
    result = {}
    done = object()
    spoken = []
    audio = []
    submitted = []
    cancel = threading.Event()
    submit_lock = threading.Lock()
    first_audio = None

    def on_sentence(sentence: str) -> None:
        # Runs on the LLM streaming thread: queue this sentence's TTS work at
        # once, so synthesis of the next sentence overlaps the current one.
        with submit_lock:
            if cancel.is_set():
                return
            spoken.append(sentence)
            futures = submit_text(sentence)
            submitted.extend(futures)
        ready.put(futures)

    def generate():
        try:
            result["reply"] = ask(text, on_sentence=on_sentence, cancel=cancel)
        except TurnCancelled:
            result["cancelled"] = True
        except Exception as exc:
            result["error"] = exc
        finally:
            result["completed_at"] = time.monotonic()
            ready.put(done)

    worker = threading.Thread(target=generate, daemon=True)

    def cancel_turn():
        cancel.set()
        with submit_lock:
            cancel_futures(submitted)

    def play_futures(futures, interrupt=None, detector=None):
        nonlocal first_audio
        stop = interrupt.is_set if interrupt is not None else None
        first = _play_audio(
            audio_from_futures(futures, stop=stop),
            interrupt=interrupt, save=False, audio_sink=audio, detector=detector,
        )
        if first_audio is None:
            first_audio = first

    def consume(interrupt=None, detector=None):
        try:
            while True:
                if interrupt is not None and interrupt.is_set():
                    cancel_turn()
                try:
                    futures = ready.get(timeout=0.05)
                except queue.Empty:
                    continue  # poll the interrupt flag while waiting for the next sentence
                if futures is done:
                    break
                if interrupt is not None and interrupt.is_set():
                    cancel_turn()
                    continue
                play_futures(futures, interrupt, detector)
                if interrupt is not None and interrupt.is_set():
                    cancel_turn()
        except BaseException:
            cancel_turn()
            raise
        finally:
            worker.join()

    def speak_remainder(interrupt=None, detector=None):
        nonlocal first_audio
        reply, keep_going = split_continue(result["reply"])
        spoken_prefix = clean_text(" ".join(spoken))
        clean_reply = clean_text(reply)
        remainder = (
            clean_reply[len(spoken_prefix):].lstrip()
            if spoken_prefix and clean_reply.startswith(spoken_prefix)
            else reply
        )
        stop = interrupt.is_set if interrupt is not None else None
        if remainder and not (stop is not None and stop()):
            futures = submit_text(remainder)
            first = _play_audio(
                audio_from_futures(futures, stop=stop),
                interrupt=interrupt, save=False, audio_sink=audio, detector=detector,
            )
            if first_audio is None:
                first_audio = first
        return reply, keep_going

    reply = keep_going = None
    interrupted = False
    barge_audio = b""
    try:
        worker.start()  # overlap the LLM request with waiting for speech / opening barge-in listener
        with _SPEAK_LOCK:
            if BARGE_IN:
                with InterruptDetector(
                    gain=INTERRUPT_GAIN,
                    min_seconds=INTERRUPT_MIN_SECONDS,
                    ignore_seconds=INTERRUPT_IGNORE,
                    echo_safety=INTERRUPT_ECHO_MARGIN,
                ) as detector:
                    consume(detector.event, detector)
                    interrupted = detector.interrupted
                    if interrupted:
                        cancel_turn()
                    elif "error" not in result and "cancelled" not in result:
                        reply, keep_going = speak_remainder(detector.event, detector)
                        interrupted = detector.interrupted
                    if reply is None:
                        # Keep whatever was actually generated/spoken when the
                        # interruption ended the turn before the full reply.
                        reply = clean_text(result.get("reply") or " ".join(spoken))
                        if interrupted:
                            keep_going = True
                if interrupted:
                    # Read after the detector stream closes so every blocking
                    # microphone block from the interruption is included.
                    barge_audio = detector.captured_audio
            else:
                consume()
                if "error" in result:
                    raise result["error"]
                if "cancelled" in result:
                    interrupted = True
                    keep_going = True
                    reply = clean_text(" ".join(spoken))
                else:
                    reply, keep_going = speak_remainder()
    except BaseException:
        cancel_turn()
        worker.join()
        raise

    if "error" in result and not interrupted:
        raise result["error"]
    if interrupted:
        keep_going = True
    if reply is None:
        reply = clean_text(result.get("reply") or " ".join(spoken))
    if audio:
        sf.write(OUTPUT_WAV, np.concatenate(audio), 24000)
    return reply or "", keep_going, first_audio, interrupted, result["completed_at"], barge_audio


def main():
    _status("Calibrating microphone (stay quiet for a moment)...")
    calibrate()  # measure ambient noise once here; record.py reuses the cached threshold forever
    _status("Warming up speech recognition...")
    warmup_asr()  # first transcription allocates buffers; pay that cost before the first question
    _status("Warming up the voice...")
    warmup()  # first synthesis is slow (GPU kernel compilation); done here, not mid-conversation
    _ensure_output_stream(24000)
    greeting = _greeting()
    speak_streaming(greeting)
    log_line("Kate", greeting)
    last_reply = None
    keep_going = False  # every conversation still starts with the wake word
    pending_audio = b""  # speech captured while the user barged in

    stop_automations = threading.Event()

    def _run_automation(result: str, automation: dict) -> None:
        """An automation fired: say its result out loud."""
        print(f"Automation ({automation.get('name', '?')}):", result)
        log_line("Kate", result)
        speak_streaming(result)

    scheduler = threading.Thread(
        target=scheduler_loop,
        args=(stop_automations, _run_automation),
        daemon=True,
    )
    scheduler.start()  # automations the user asked for fire on their own from now on

    try:
        while True:
            prefix = pending_audio
            pending_audio = b""
            if keep_going:
                print("Interrupted - listening to you..." if prefix else
                      "Continuing the conversation, listening...", flush=True)
            else:
                try:
                    wait_for_wake_word()
                except Exception as exc:
                    print(f"Microphone error while waiting for the wake word: {exc}", flush=True)
                    time.sleep(1.0)
                    continue
                _earcon("wake")
                print("Yes? I'm listening...", flush=True)
            try:
                if prefix:
                    text = asr(prefix_pcm=prefix)
                else:
                    text = asr()
            except Exception as exc:
                print(f"ASR error: {exc}", flush=True)
                continue
            t_stop = get_speech_end_time()  # registered as stopped talking during asr()
            t_asr_done = time.monotonic()
            print("You:", text, flush=True)
            norm = _normalize(text)

            if not norm:
                print("Nothing heard. Say 'Hey Kate' when you need me.", flush=True)
                try:
                    calibrate(force=True)  # recover if the startup calibration was noisy
                except Exception:
                    pass
                continue
            if any(phrase in norm for phrase in RESET_PHRASES):
                reset_memory()
                last_reply = None
                print("Kate: Memory cleared.")
                speak_streaming("All right, I have forgotten our conversation.")
                continue
            if norm in STOP_PHRASES:
                print("Kate: (stopped)", flush=True)
                continue
            if norm in EXIT_PHRASES:
                print("Kate: Goodbye.", flush=True)
                log_line("Kate", "Goodbye.")
                speak_streaming("Goodbye.")
                break
            if any(phrase in norm for phrase in REPEAT_PHRASES):
                if last_reply:
                    print("Kate:", last_reply)
                    speak_streaming(last_reply)
                else:
                    nothing_yet = "I haven't said anything yet."
                    print(f"Kate: {nothing_yet}")
                    speak_streaming(nothing_yet)
                continue

            try:
                reply, keep_going, t_first_audio, interrupted, t_llm_done, barge_audio = _ask_and_speak(text)
            except Exception as exc:
                print(f"LLM error: {exc}", flush=True)
                spoken_error = llm_error_reply(exc)
                print("Kate:", spoken_error, flush=True)
                log_line("You", text)
                log_line("Kate", spoken_error)
                speak_streaming(spoken_error)
                continue
            if reply:
                last_reply = reply
            print("Kate:", reply, flush=True)
            log_line("You", text)
            if reply:
                log_line("Kate", reply)
            if interrupted:
                pending_audio = barge_audio
                print("Interrupted - listening again.", flush=True)
                keep_going = True
                continue

            if t_stop is None or t_first_audio is None:
                print("Latency: incomplete (no speech end or no audio output).")
            else:
                print(
                    f"Latency: ASR {t_asr_done - t_stop:.2f}s | "
                    f"LLM complete {t_llm_done - t_asr_done:.2f}s | "
                    f"first audio after ASR {t_first_audio - t_asr_done:.2f}s | "
                    f"total {t_first_audio - t_stop:.2f}s"
                )
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        stop_automations.set()
        _close_output_stream()


if __name__ == "__main__":
    main()
