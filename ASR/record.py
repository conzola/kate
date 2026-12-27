import collections
import contextlib
import io
import math
import queue
import threading
import time
import wave

import numpy as np
import sounddevice as sd

SAMPLE_RATE = 16000  # 16 kHz mono is what most ASR models expect
CHUNK = 0.05         # seconds of audio handled per block
NOISE_FLOOR_SECONDS = 0.5   # ambient calibration time before listening
SILENCE_LIMIT = 0.8  # trailing pause that ends the utterance; long enough for natural pauses while speaking
START_TIMEOUT = 10.0 # give up if nobody talks within this window
MAX_DURATION = 15    # hard cap on a single recording (seconds)
PREROLL = 0.3        # audio kept before speech onset so words aren't clipped
ABSOLUTE_FLOOR = 0.005  # rms under this is always treated as silence
NOISE_MULTIPLIER = 3.0  # speech threshold = ambient noise rms * this

_threshold = None  # cached after the first calibration so we never calibrate twice
speech_end_time = None  # monotonic time when the last recording detected the talker stopped


def _rms(chunk: np.ndarray) -> float:
    """Loudness of a block of audio - the basis of the speech/silence decision."""
    return float(np.sqrt(np.mean(np.square(chunk, dtype=np.float64))))


def _emit_level(callback, chunk) -> None:
    """Pass a 0..1 input loudness to an optional visualizer callback."""
    if callback is None:
        return
    try:
        callback(min(1.0, _rms(chunk) / 32768.0 * 6.0))
    except Exception:
        pass


def calibrate(sample_rate: int = SAMPLE_RATE, force: bool = False) -> float:
    """Measure the room's ambient noise and set the speech threshold safely above it.

    The result is cached so the measurement is only paid once; pass force=True
    to recalibrate after a silent turn, in case the first measurement was
    polluted by background noise.
    """
    global _threshold
    if _threshold is not None and not force:
        return _threshold

    print("Calibrating ambient noise, please stay quiet...")
    with sd.InputStream(samplerate=sample_rate, channels=1, dtype="int16") as stream:
        noise = stream.read(int(NOISE_FLOOR_SECONDS * sample_rate))[0]
    noise_rms = _rms(noise)
    _threshold = max(ABSOLUTE_FLOOR, noise_rms * NOISE_MULTIPLIER)
    print(f"Ambient rms {noise_rms:.5f} -> speech threshold {_threshold:.5f}")
    return _threshold


def _pcm_to_mono_int16(prefix) -> np.ndarray:
    """Normalize a prefix passed by the barge-in detector to a 1-D int16 array."""
    if prefix is None:
        return np.zeros(0, dtype=np.int16)
    if isinstance(prefix, (bytes, bytearray, memoryview)):
        raw = bytes(prefix)
        raw = raw[: len(raw) // 2 * 2]
        return np.frombuffer(raw, dtype="<i2").astype(np.int16, copy=False)
    return np.asarray(prefix, dtype=np.int16).reshape(-1)


def record_wav(duration: float = MAX_DURATION, sample_rate: int = SAMPLE_RATE, prefix=b"",
               on_level=None, on_done=None) -> bytes:
    """Record until the user stops talking and return a complete .wav file as bytes (nothing is written to disk).

    `prefix` is optional already-recorded 16-bit mono PCM (raw bytes or a numpy
    array) captured while the user was interrupting Kate. It is prepended to
    the new recording so the first words of a barge-in are not lost while the
    microphone stream is being reopened.

    `on_level` (optional) receives a 0..1 loudness value for every recorded
    block; `on_done` is called once recording has finished (before the caller
    starts transcribing).
    """
    global speech_end_time
    threshold = calibrate(sample_rate)
    block_size = int(CHUNK * sample_rate)
    pre_speech = collections.deque(maxlen=max(1, int(PREROLL / CHUNK)))
    silence_blocks = max(1, round(SILENCE_LIMIT / CHUNK))

    chunks = queue.Queue()

    def callback(indata, frame_count, time_info, status):
        if status:
            print(f"Audio stream status: {status}")
        chunks.put(indata.copy())

    blocks = []
    started_at = None
    stopped_at = None
    trailing_silence = 0
    listen_start = time.monotonic()
    prefix_audio = _pcm_to_mono_int16(prefix)
    if prefix_audio.size:
        prefix_blocks = [
            prefix_audio[start:start + block_size].reshape(-1, 1)
            for start in range(0, prefix_audio.size, block_size)
            if prefix_audio[start:start + block_size].size
        ]
        blocks.extend(prefix_blocks)
        started_at = time.monotonic() - prefix_audio.size / float(sample_rate)
        for part in reversed(prefix_blocks):
            if part.shape[0] == block_size and _rms(part) < threshold:
                trailing_silence += 1
                if trailing_silence >= silence_blocks:
                    stopped_at = time.monotonic()
                    break
            else:
                break

    prefix_finished = bool(prefix_audio.size and trailing_silence >= silence_blocks)
    if not prefix_finished:
        print("Listening (speak now, stop when you're done)...")
    stream = contextlib.nullcontext() if prefix_finished else sd.InputStream(
        samplerate=sample_rate, channels=1, dtype="int16", blocksize=block_size, callback=callback
    )
    with stream:
        while not prefix_finished:
            try:
                chunk = chunks.get(timeout=CHUNK * 2)
            except queue.Empty:
                if started_at is None:
                    if time.monotonic() - listen_start > START_TIMEOUT:
                        print("No speech detected.")
                        break
                    continue  # still waiting for the first sound
                break  # input stream stalled

            _emit_level(on_level, chunk)
            if started_at is None:
                pre_speech.append(chunk)
                if _rms(chunk) >= threshold:
                    started_at = time.monotonic()
                    blocks.extend(pre_speech)
                    trailing_silence = 0
                    print("Speech detected, listening until you stop...")
                elif time.monotonic() - listen_start > START_TIMEOUT:
                    print("No speech detected.")
                    break
            else:
                blocks.append(chunk)
                if _rms(chunk) < threshold:
                    trailing_silence += 1
                    if trailing_silence >= silence_blocks:
                        stopped_at = time.monotonic()
                        print("Silence detected, finishing recording.")
                        break
                else:
                    trailing_silence = 0

            if started_at is not None and time.monotonic() - started_at >= duration:
                print("Maximum duration reached.")
                break

    speech_end_time = stopped_at if stopped_at is not None else time.monotonic()
    if on_done is not None:
        try:
            on_done()
        except Exception:
            pass

    print("Recording complete.")
    audio = np.concatenate(blocks) if blocks else np.zeros((0, 1), dtype=np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # int16 = 2 bytes
        wf.setframerate(sample_rate)
        wf.writeframes(audio.tobytes())

    return buf.getvalue()


def get_speech_end_time():
    """Monotonic timestamp of when the user was last registered as having stopped talking."""
    return speech_end_time


class InterruptDetector:
    """Watches the mic while Kate talks and fires when the user starts talking.

    Used as a context manager: it opens an input stream on __enter__ and closes
    it on __exit__, so it can never be left running. `event` is a threading.Event
    that gets set once continuous speech is detected - pass it to the playback
    loop to cut Kate's answer short.

    The detector is offline until Kate actually starts playing audio, and the
    output stream is fed back through `note_playback` as an echo reference. The
    first ignore_seconds of real playback are deaf and measure how loud Kate's
    own voice is at the microphone; after that, that expected echo is subtracted
    from the mic level. In a quiet room the mic only hears Kate, so the leftover
    signal stays at zero and she cannot interrupt herself. Real speech on top of
    the echo still raises the leftover signal above the ambient threshold for
    min_seconds.
    """

    def __init__(
        self,
        min_seconds: float = 0.35,
        gain: float = 2.0,
        ignore_seconds: float = 0.5,
        echo_safety: float = 1.15,
        playback_hangover: float = 0.2,
    ):
        self.event = threading.Event()
        self.min_seconds = min_seconds
        self.ignore_seconds = ignore_seconds
        self.echo_safety = echo_safety
        self.playback_hangover = playback_hangover
        self._threshold = max(ABSOLUTE_FLOOR, calibrate() * gain)
        self._min_blocks = max(1, math.ceil(min_seconds / CHUNK))
        self._stream = None
        self._loud_blocks = 0
        self._opened_at = None
        self.tripped_at = None

        self._ref_lock = threading.Lock()
        self._ref_blocks = collections.deque()  # (audible_time, rms)
        self._first_playback_at = None
        self._ignore_until = None
        self._playback_until = None
        self._calib_ratios = []
        self._leak = None

        self._input_latency = 0.05
        self._acoustic_delay = 0.03
        self._ref_before = 0.15   # look this far back for the matching reference
        self._ref_after = 0.04    # ...and a little ahead, to absorb timing jitter
        self._ref_floor = max(1.0, self._threshold * 0.1)

        # Keep the speech that triggered the interruption, plus a short lead-in,
        # so the host can hand it straight to ASR instead of losing the words
        # while the wake-word/recording stream is reopened.
        self._capture_lock = threading.Lock()
        self._recent_blocks = collections.deque(maxlen=max(1, self._min_blocks + 3))
        self._captured = bytearray()
        self._capturing = False

    @property
    def interrupted(self) -> bool:
        return self.event.is_set()

    @property
    def captured_audio(self) -> bytes:
        """Raw 16 kHz 16-bit mono PCM captured around the interruption."""
        with self._capture_lock:
            return bytes(self._captured)

    def _remember_input(self, indata) -> None:
        raw = np.asarray(indata, dtype="<i2").tobytes()
        with self._capture_lock:
            if self._capturing:
                if len(self._captured) < SAMPLE_RATE * 2 * MAX_DURATION:
                    self._captured.extend(raw)
            else:
                self._recent_blocks.append(raw)

    def _begin_capture(self) -> None:
        with self._capture_lock:
            if self._capturing:
                return
            self._capturing = True
            self._captured.extend(b"".join(self._recent_blocks))
            self._recent_blocks.clear()

    def note_playback(self, audio, sample_rate: int, output_latency: float = 0.0) -> None:
        """Feed one block of Kate's outgoing PCM to the detector as echo reference.

        `audio` is the same int16 PCM written to the speaker. The block is
        timestamped for when it should become audible (write time + device
        output latency), so the mic callback can line it up with what it hears.
        """
        if audio is None or sample_rate <= 0 or len(audio) == 0:
            return
        level = _rms(audio)
        written_at = time.monotonic()
        audible_at = written_at + max(0.0, float(output_latency))
        duration = len(audio) / float(sample_rate)
        with self._ref_lock:
            if self._first_playback_at is None:
                self._first_playback_at = audible_at
                self._ignore_until = audible_at + self.ignore_seconds
            if level >= self._ref_floor:
                end = audible_at + duration
                if self._playback_until is None or end > self._playback_until:
                    self._playback_until = end
            self._ref_blocks.append((audible_at, level))
            cutoff = written_at - 2.0
            while self._ref_blocks and self._ref_blocks[0][0] < cutoff:
                self._ref_blocks.popleft()

    def _ref_level(self, blocks, target_time: float) -> float:
        """Loudest playback reference around the sound that reached the mic now."""
        lo = target_time - self._ref_before
        hi = target_time + self._ref_after
        best = 0.0
        for t, level in blocks:
            if lo <= t <= hi and level > best:
                best = level
        return best

    def _process_block(self, indata, now: float = None) -> None:
        """Classify one microphone block; kept separate from the callback for tests."""
        self._remember_input(indata)
        if self.event.is_set():
            return
        if now is None:
            now = time.monotonic()
        with self._ref_lock:
            first_playback = self._first_playback_at
            ignore_until = self._ignore_until
            playback_until = self._playback_until
            blocks = tuple(self._ref_blocks)
        if first_playback is None:
            return  # Kate has not started speaking yet; nothing to interrupt

        # This block was picked up in the room slightly before the callback ran.
        mic_time = now - self._input_latency - CHUNK / 2.0
        if mic_time < first_playback:
            return
        if mic_time > (playback_until or 0.0) + self.playback_hangover:
            self._loud_blocks = 0  # silence between replies / sentences is not barge-in
            return

        mic_level = _rms(indata)
        ref_level = self._ref_level(blocks, mic_time - self._acoustic_delay)

        if ignore_until is not None and mic_time < ignore_until:
            # Deaf start of playback: learn Kate's echo level at the mic.
            if ref_level > self._ref_floor:
                self._calib_ratios.append(mic_level / ref_level)
            return

        if ref_level > self._ref_floor:
            if self._leak is None:
                if self._calib_ratios:
                    self._leak = float(np.percentile(self._calib_ratios, 90))
                else:
                    # No usable samples from the deaf window; learn from this
                    # block and start watching on the next one.
                    self._leak = mic_level / ref_level
                    return
            echo_level = self._leak * ref_level * self.echo_safety
        else:
            echo_level = 0.0

        # Remove the expected self-echo in power terms; only residual user speech
        # left over has to beat the ambient threshold.
        excess_power = mic_level * mic_level - echo_level * echo_level
        speech_level = math.sqrt(excess_power) if excess_power > 0 else 0.0
        if speech_level >= self._threshold:
            self._loud_blocks += 1
            if self._loud_blocks >= self._min_blocks:
                self.tripped_at = now
                self._begin_capture()
                self.event.set()
        else:
            self._loud_blocks = 0

    def __enter__(self):
        self._opened_at = time.monotonic()

        def callback(indata, frames, time_info, status):
            if status:
                print(f"Audio stream status: {status}")
            self._process_block(indata)

        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16",
            blocksize=int(CHUNK * SAMPLE_RATE), callback=callback,
        )
        latency = getattr(self._stream, "latency", None)
        if isinstance(latency, (tuple, list)):
            latency = latency[0] if latency else None
        try:
            if latency is not None and float(latency) >= 0:
                self._input_latency = float(latency)
        except (TypeError, ValueError):
            pass
        self._stream.start()
        return self

    def __exit__(self, *exc):
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        return False


if __name__ == "__main__":
    wav_bytes = record_wav()
    print(f"Recorded {len(wav_bytes)} bytes of WAV data")
