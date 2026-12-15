import json
import signal
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import device_reader
import reader_controller
import serve_reader
from read_aloud import PCM_BYTES_PER_SEC
from reader_controller import ReaderState
from saved_page import SavedPageStore

JPEG = b"\xff\xd8page"


def wait_until(condition, timeout=2):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not reached in time")
        time.sleep(0.005)


class SavedPageStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.store = SavedPageStore(self.state)

    def capture(self, data=JPEG):
        path = self.root / "capture.jpg"
        path.write_bytes(data)
        return path

    def test_page_survives_a_restart(self):
        self.assertIsNone(self.store.load())
        digest = self.store.save_image(self.capture())
        self.assertTrue(self.store.save_text(digest, ["Câu một.", "Câu hai."]))

        path, loaded_digest, sentences = SavedPageStore(self.state).load()
        self.assertEqual(path.read_bytes(), JPEG)
        self.assertEqual(loaded_digest, digest)
        self.assertEqual(sentences, ["Câu một.", "Câu hai."])
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(len(list(self.state.iterdir())), 2)  # no temporary files

    def test_late_text_of_an_older_page_is_rejected(self):
        old = self.store.save_image(self.capture())
        self.store.save_image(self.capture(b"\xff\xd8new"))
        self.assertFalse(self.store.save_text(old, ["Trang cũ."]))
        self.assertIsNone(self.store.load()[2])

    def test_bad_text_falls_back_to_the_image(self):
        digest = self.store.save_image(self.capture())
        for text in ("{broken", "[]", json.dumps(
                {"image_sha256": "other", "sentences": ["x"]}), json.dumps(
                {"image_sha256": digest, "sentences": [1]})):
            self.store.text_path.write_text(text, encoding="utf-8")
            self.assertIsNone(self.store.load()[2], text)

    def test_invalid_image_is_not_loaded(self):
        self.store.save_image(self.capture())
        self.store.image_path.write_bytes(b"not a jpeg")
        self.assertIsNone(self.store.load())

    def test_failed_write_keeps_the_previous_page(self):
        self.store.save_image(self.capture())
        with patch("saved_page.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.save_image(self.capture(b"\xff\xd8new"))
        self.assertEqual(self.store.load()[0].read_bytes(), JPEG)
        self.assertEqual(len(list(self.state.iterdir())), 1)


class PlaybackClockTests(unittest.TestCase):
    def test_buffered_audio_is_not_counted_as_heard(self):
        now = [100.0]
        clock = device_reader.PlaybackClock(now=lambda: now[0])
        clock.wrote(2 * PCM_BYTES_PER_SEC)
        self.assertEqual(clock.played_seconds(), 0)
        now[0] = 101.2
        self.assertAlmostEqual(clock.played_seconds(), 1.0)
        now[0] = 110  # the pipe ran dry for eight seconds
        self.assertAlmostEqual(clock.played_seconds(), 2.0)
        clock.wrote(PCM_BYTES_PER_SEC)
        now[0] = 110.7
        self.assertAlmostEqual(clock.played_seconds(), 2.5)


class FakeButton:
    def __init__(self, pin, **kwargs):
        pass

    def close(self):
        pass


class FakePlayer:
    """Accepts audio at once, then stays busy until finished or killed."""

    def __init__(self):
        self.audio = []
        self.done = threading.Event()
        self.stdin = SimpleNamespace(
            write=self.write, flush=lambda: None, close=lambda: None
        )

    def write(self, chunk):
        if self.done.is_set():
            raise BrokenPipeError
        self.audio.append(chunk)

    def poll(self):
        return 0 if self.done.is_set() else None

    def wait(self, timeout=None):
        self.done.wait(5)

    def kill(self):
        self.done.set()


class SilentNotices:
    def safe_event_pcm(self, model, voice, event):
        return b""


class DeviceFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.now = [1000.0]
        self.players = []
        self.captures = 0

        def new_player(*args, **kwargs):
            self.players.append(FakePlayer())
            return self.players[-1]

        def capture(template, output):
            self.captures += 1
            output.write_bytes(JPEG + str(self.captures).encode())
            return output

        def tts(client, model, voice, text):
            # One second of audio per sentence, tagged so tests can identify it.
            yield text.encode().ljust(PCM_BYTES_PER_SEC, b"\0")

        clock = device_reader.PlaybackClock
        self.ocr = self.start_patch(
            "reader_controller.stream_ocr",
            side_effect=lambda *args: iter(["Câu một. ", "Câu hai."]),
        )
        self.summarize = self.start_patch(
            "reader_controller.summarize_text", return_value="Tóm tắt"
        )
        self.popen = self.start_patch(
            "device_reader.subprocess.Popen", side_effect=new_player
        )
        self.capture = self.start_patch(
            "device_reader.capture_image", side_effect=capture
        )
        self.start_patch("reader_controller.stream_tts", side_effect=tts)
        self.start_patch(
            "device_reader.PlaybackClock", side_effect=lambda: clock(lambda: self.now[0])
        )
        self.reader = self.boot()

    def start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def boot(self):
        args = device_reader.build_parser().parse_args([
            "--capture-command", "camera {output}",
            "--record-command", "record {output}", "--state-dir", str(self.state),
        ])
        reader = device_reader.DeviceReader(args, MagicMock(), FakeButton)
        reader.controller.notice_cache = SilentNotices()
        reader.notices = []
        reader.speak_notice = reader.notices.append
        reader.recorder = MagicMock()
        self.addCleanup(self.shut_down, reader)
        return reader

    @staticmethod
    def shut_down(reader):
        reader.stop_player()
        reader.controller.close()
        # Let a finished OCR worker save its text before directories disappear.
        for thread in threading.enumerate():
            if "_ocr_worker" in thread.name:
                thread.join(2)
        reader.workdir.cleanup()

    def press(self, number, reader=None):
        (reader or self.reader).dispatch_event(("button", number))

    def next_event(self):
        self.reader.dispatch_event(self.reader.events.get(timeout=2))

    def sentences_sent(self, player=None):
        player = player or self.players[-1]
        return [chunk.rstrip(b"\0").decode() for chunk in player.audio]

    def wait_sent(self, count):
        wait_until(lambda: len(self.players[-1].audio) == count)

    def finish_audio(self):
        self.players[-1].done.set()
        wait_until(lambda: self.reader.player is None)

    def read_page(self):
        self.press(1)
        self.wait_sent(2)
        wait_until(lambda: self.reader.controller.state == ReaderState.FINISHED)

    def test_full_button_flow(self):
        self.read_page()
        self.now[0] += 1.5  # halfway through the second sentence

        self.press(2)
        self.assertEqual(self.reader.controller.state, ReaderState.PAUSED)
        self.assertEqual(self.reader.notices[-1], "read_paused")
        self.summarize.assert_not_called()

        self.press(2)
        self.next_event()
        self.assertEqual(self.summarize.call_args.args[2], "Câu một.")
        self.wait_sent(1)
        self.assertEqual(self.sentences_sent(), ["Tóm tắt"])

        self.press(2)  # stops the summary instead of making another one
        self.assertEqual(self.summarize.call_count, 1)
        self.assertEqual(self.reader.controller.state, ReaderState.PAUSED)

        self.press(1)
        self.wait_sent(1)
        self.assertEqual(self.sentences_sent(), ["Câu hai."])
        self.assertEqual(self.captures, 1)
        self.finish_audio()
        self.assertEqual(self.reader.controller.state, ReaderState.FINISHED)

        self.press(1)
        self.assertEqual(self.captures, 2)

    def test_button1_while_reading_captures_a_new_page(self):
        self.read_page()
        self.press(1)
        self.assertEqual(self.captures, 2)
        images = list(Path(self.reader.workdir.name).glob("capture-*.jpg"))
        self.assertEqual(len(images), 1)

    def test_button3_after_boot_reads_saved_text_then_asks_questions(self):
        self.read_page()
        wait_until(lambda: self.reader.saved_page.text_path.exists())
        self.shut_down(self.reader)
        self.ocr.reset_mock()

        self.reader = self.boot()
        self.press(3)
        self.wait_sent(2)
        self.assertEqual(self.sentences_sent(), ["Câu một.", "Câu hai."])
        self.assertEqual(self.reader.notices, ["restore_start"])
        self.assertEqual(self.captures, 1)
        self.ocr.assert_not_called()

        self.press(3)
        self.assertEqual(self.reader.controller.state, ReaderState.RECORDING)
        self.reader.recorder.start.assert_called_once()

    def test_button3_after_boot_repeats_ocr_when_only_the_image_was_saved(self):
        self.read_page()
        wait_until(lambda: self.reader.saved_page.text_path.exists())
        self.reader.saved_page.text_path.unlink()
        self.shut_down(self.reader)
        self.ocr.reset_mock()

        self.reader = self.boot()
        self.press(3)
        self.wait_sent(2)
        self.ocr.assert_called_once()
        wait_until(lambda: self.reader.saved_page.text_path.exists())

    def test_buttons_2_and_3_without_any_page_ask_for_a_photo(self):
        for number in (2, 3):
            with self.assertRaises(reader_controller.ReaderError) as caught:
                self.press(number)
            self.assertEqual(
                self.reader.notice_for_exception(caught.exception), "no_image"
            )
        self.assertEqual(self.reader.notices, [])

    def test_button3_recovers_the_saved_page_after_a_failed_capture(self):
        self.read_page()
        self.capture.side_effect = reader_controller.ReaderError("Capture failed")
        with self.assertRaises(reader_controller.ReaderError):
            self.press(1)
        self.press(3)
        self.wait_sent(2)
        self.assertEqual(self.reader.notices[-1], "restore_start")

    def test_button3_retries_when_the_restored_page_failed_to_load(self):
        self.reader.saved_page.save_image(Path("sample_input.jpg"))
        self.ocr.side_effect = RuntimeError("offline")
        self.press(3)
        self.finish_audio()
        self.next_event()
        self.assertEqual(self.reader.notices[-1], "playback_error")
        self.ocr.side_effect = lambda *args: iter(["Câu một."])
        self.press(3)
        self.wait_sent(1)
        self.assertEqual(self.sentences_sent(), ["Câu một."])

    def test_save_failure_does_not_stop_reading(self):
        with patch.object(
                self.reader.saved_page, "save_image", side_effect=OSError("disk full")):
            self.read_page()
        self.assertEqual(self.sentences_sent(), ["Câu một.", "Câu hai."])

    def test_cancelled_result_does_not_stop_the_resumed_page(self):
        self.read_page()
        self.press(2)
        stale = self.reader.controller.button2()
        self.press(1)
        reading = self.reader.player
        self.reader.dispatch_event(("result", "summary", stale, None))
        self.assertIs(self.reader.player, reading)
        self.assertIsNone(reading.poll())

    def test_recorder_failures_return_to_the_paused_page(self):
        self.read_page()
        self.reader.recorder.start.side_effect = reader_controller.ReaderError("Record")
        with self.assertRaises(reader_controller.ReaderError):
            self.press(3)
        self.assertEqual(self.reader.controller.state, ReaderState.PAUSED)

        self.reader.recorder.start.side_effect = None
        self.press(3)
        self.assertEqual(self.reader.controller.state, ReaderState.RECORDING)
        self.reader.recorder.stop.side_effect = reader_controller.ReaderError("Record")
        with self.assertRaises(reader_controller.ReaderError):
            self.press(3)
        self.assertEqual(self.reader.controller.state, ReaderState.PAUSED)

    def test_question_recording_is_deleted_after_use(self):
        recording = Path(self.reader.workdir.name) / "question-1.wav"
        recording.write_bytes(b"RIFF")
        with self.assertRaises(reader_controller.ReaderError):
            self.reader.finish_question(recording)
        self.assertFalse(recording.exists())

    def test_player_that_cannot_start_is_reported(self):
        self.popen.side_effect = FileNotFoundError("no player")
        self.press(1)
        self.assertEqual(self.reader.controller.state, ReaderState.PAUSED)
        self.next_event()
        self.assertEqual(self.reader.notices[-1], "playback_error")

    def test_sentences_before_an_ocr_error_can_still_be_read(self):
        def partial_ocr(*args):
            yield "Câu một. "
            yield "Câu hai. "
            raise RuntimeError("connection lost")

        self.ocr.side_effect = partial_ocr
        self.press(1)
        self.wait_sent(2)
        self.assertEqual(self.sentences_sent(), ["Câu một.", "Câu hai."])
        self.finish_audio()
        self.next_event()
        self.assertEqual(self.reader.controller.state, ReaderState.ERROR)
        self.assertFalse(self.reader.saved_page.text_path.exists())

    def test_sigterm_uses_the_keyboard_interrupt_cleanup(self):
        with self.assertRaises(KeyboardInterrupt):
            device_reader.request_shutdown(signal.SIGTERM, None)
        self.reader.events = MagicMock()
        self.reader.events.get.side_effect = KeyboardInterrupt
        self.reader.run()
        self.assertFalse(Path(self.reader.workdir.name).exists())


class WebPauseTests(unittest.TestCase):
    def post_button2(self, params):
        handler = object.__new__(serve_reader.ReaderHandler)
        session = SimpleNamespace(controller=MagicMock(), tasks={})
        session.controller.status.return_value = {"state": "paused"}
        handler.get_session = lambda sid: session
        handler.send_json = MagicMock()
        handler.button2("session01", b"", params)
        return session.controller, handler.send_json.call_args.args[1]

    def test_pause_commits_progress_without_a_summary(self):
        controller, data = self.post_button2({
            "action": ["pause"], "generation": ["4"], "played_seconds": ["1.5"],
        })
        controller.sync_web_playback.assert_called_once_with(4, 1.5)
        controller.pause.assert_called_once_with()
        controller.button2.assert_not_called()
        self.assertNotIn("audio_url", data)

    def test_unknown_action_is_rejected(self):
        with self.assertRaises(reader_controller.ReaderError):
            self.post_button2({"action": ["other"]})

    def test_page_sends_each_playback_position_once(self):
        handler = serve_reader.PAGE.split("getElementById('b2').onclick", 1)[1]
        handler = handler.split("function discardRecording", 1)[0]
        self.assertLess(handler.index("playbackQuery()"),
                        handler.index("activeGeneration = null"))
        self.assertLess(handler.index("action=pause"),
                        handler.index("playNotice('summary_start')"))


if __name__ == "__main__":
    unittest.main()
