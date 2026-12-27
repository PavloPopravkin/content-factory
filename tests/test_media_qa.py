"""Media QA (PLAN F3 T3.7, 7.3, inventory MED-5).

Done criterion: a reel with an unapproved claim in a frame or in speech is rejected. Most tests run on fakes for
ffprobe/ffmpeg, the OCR engine and the transcriber; the Groq adapter runs against a faked HTTP transport; a few
smoke tests run the real ffmpeg, ffprobe and tesseract when they are installed.
"""
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from content_factory import shabbat
from content_factory.config import ShabbatLocation
from content_factory.facts import load_facts_policy
from content_factory.media import qa
from content_factory.media.qa import (
    Completed, DeadlineExceeded, GroqWhisper, Lease, MediaQa, OcrWord, ProviderError, QaConfig, QaLedger, QaStatus,
    Transcript, WindowClosed, frame_times, groq_from_env, parse_probe, parse_tesseract_tsv, qa_blockers, run_subprocess)
from content_factory.models import Asset

ROOT = Path(__file__).parents[1]
CLAIMS = ROOT / "tenants/wwg/claims.yaml"
SAMPLE = ROOT / "tests/fixtures/wwg_facts_sample.json"

LOCS = [ShabbatLocation(name="chicago", lat=41.8781, lon=-87.6298, tz="America/Chicago")]
NOW = datetime(2026, 11, 4, 18, 0, tzinfo=timezone.utc)  # a Wednesday, two days before the window
# The next window that `check` sees: Chicago plus the Kyiv baseline of conftest.py, whose file does not exist yet here.
_, WINDOW = shabbat.union_windows(NOW, [shabbat.CHICAGO, shabbat.KYIV])


# --- fakes ---------------------------------------------------------------------------------------------------


def video_probe(*, audio: bool = True, **video):
    stream = {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1080, "height": 1920,
              "sample_aspect_ratio": "1:1", "duration": "4.000000", **video}
    streams = [stream] + ([{"codec_type": "audio", "codec_name": "aac"}] if audio else [])
    return {"streams": streams, "format": {"duration": "4.000000"}}


def photo_probe(**over):
    stream = {"codec_type": "video", "codec_name": "mjpeg", "pix_fmt": "yuvj420p", "width": 1080, "height": 1350, **over}
    return {"streams": [stream], "format": {"duration": "0.040000"}}


class FakeTools:
    """Stands in for ffprobe and ffmpeg. A frame file holds its own timestamp, so the fake OCR can tell frames apart."""

    def __init__(self, probe, *, probe_rc=0, same_frames=False, on_audio=None):
        self.probe, self.probe_rc, self.same_frames, self.on_audio = probe, probe_rc, same_frames, on_audio
        self.calls = []

    def __call__(self, argv, *, timeout):
        self.calls.append(list(argv))
        if argv[0] == "ffprobe":
            return Completed(self.probe_rc, json.dumps(self.probe).encode(), b"boom" if self.probe_rc else b"")
        assert argv[0] == "ffmpeg", argv
        target = Path(argv[-1])
        if "-frames:v" in argv:
            target.write_bytes(b"frame" if self.same_frames else f"frame@{argv[argv.index('-ss') + 1]}".encode())
        else:
            target.write_bytes(b"audio")
            if self.on_audio:
                self.on_audio()
        return Completed(0)


def spoken(text):
    return [OcrWord(w, 95.0) for w in text.split()]


class FakeOcr:
    name = "fake-ocr"

    def __init__(self, script=None):
        self.script, self.reads = script or {}, 0

    def read(self, image, lease):
        self.reads += 1
        return self.script.get(image.read_bytes().decode(), [])


class FakeVoice:
    def __init__(self, text=None, *, name="fake-voice", error=None):
        self.text, self.name, self.error, self.calls = text, name, error, 0

    def transcribe(self, audio, lease):
        self.calls += 1
        if self.error:
            raise self.error
        return Transcript(self.text, self.name)


class Killed(BaseException):
    """What kill -9 looks like from inside: nothing after this line runs, no handler of Exception sees it."""


class KilledOcr(FakeOcr):
    def read(self, image, lease):
        raise Killed()


@pytest.fixture
def make_policy(tmp_path):
    made = itertools.count()

    def make(visual_rules=None, *, edit=None):
        data = json.loads(SAMPLE.read_text())
        data.pop("visualRules", None)
        if visual_rules:
            data["visualRules"] = visual_rules
        if edit:
            edit(data)
        path = tmp_path / f"facts-{next(made)}" / "facts.json"
        path.parent.mkdir()
        path.write_text(json.dumps(data, indent=2))
        return load_facts_policy(CLAIMS, path, tenant_slug="wwg")
    return make


class Rig:
    def __init__(self, tmp_path, policy, *, ocr=None, voices=(), probe=None, kind="video", approved_files=None,
                 config=QaConfig(), content=b"clip-bytes", **tools):
        self.ledger = QaLedger(":memory:")  # a file ledger is covered by test_the_ledger_survives_a_reopen
        self.ocr, self.voices, self.config, self.approved_files = ocr, voices, config, approved_files
        self.qa = self.build(policy)
        self.tools = FakeTools(probe or (video_probe() if kind == "video" else photo_probe()), **tools)
        self.path = tmp_path / ("clip.mp4" if kind == "video" else "pic.jpg")
        self.path.write_bytes(content)
        self.asset = Asset(tenant_slug="wwg", source=str(self.path), kind=kind, sha256=qa._sha256(self.path))

    def build(self, policy):
        return MediaQa(policy, self.ledger, ocr=self.ocr, transcribers=self.voices, config=self.config,
                       approved_files=self.approved_files)

    def run(self, **kw):
        kw.setdefault("clock", lambda: NOW)
        kw.setdefault("runner", self.tools)
        kw.setdefault("locations", LOCS)
        return self.qa.run(self.asset, self.path, **kw)

    def blockers(self):
        return qa_blockers(self.ledger, self.qa.facts, "wwg", [self.asset])


@pytest.fixture
def rig(tmp_path, make_policy):
    made = itertools.count()

    def make(**kw):
        home = tmp_path / f"rig-{next(made)}"  # own ledger and own file: two rigs of one test never share state
        home.mkdir()
        return Rig(home, kw.pop("policy", None) or make_policy(), **kw)
    return make


def states(report):
    return {s.name: s.state for s in report.stages}


def codes(report):
    return {(f.stage, f.severity, f.code) for f in report.findings}


# --- done criterion: an unapproved claim in the frame or in the speech rejects the reel -------------------------


def test_clean_reel_with_approved_claims_passes(rig):
    r = rig(ocr=FakeOcr({"frame@1.500": spoken("Fully insured")}), voices=[FakeVoice("You pay after the clean.")])
    report = r.run()
    assert report.status == QaStatus.PASSED
    assert states(report) == {"probe": "ok", "ocr": "ok", "speech": "ok", "visual": "not_applicable"}
    assert report.claims_used == ["fully_insured", "pay_after_clean"]
    assert not report.findings and r.blockers() == []
    assert r.ledger.events("wwg", report.run_id) == ["speech:fake-voice:request", "speech:fake-voice:done"]
    assert r.ledger.latest("wwg", r.asset.sha256).status == QaStatus.PASSED


@pytest.mark.parametrize("on_screen", ["200+ reviews", "Bonded and insured", "Free quote today", "deep cleaning from $175"])
def test_unapproved_claim_in_a_frame_rejects_the_reel(rig, on_screen):
    r = rig(ocr=FakeOcr({"frame@2.500": spoken(on_screen)}), voices=[FakeVoice("")])
    report = r.run()
    assert report.status == QaStatus.REJECTED
    hits = [f for f in report.findings if f.severity == "reject"]
    assert hits and all(f.stage == "ocr" and f.at_s == 2.5 for f in hits)
    assert any("rejected by QA" in b for b in r.blockers())


@pytest.mark.parametrize("said", ["We guarantee total satisfaction.", "Over 200 happy customers and we are bonded.",
                                  "That is only 99 dollars."])
def test_unapproved_claim_in_speech_rejects_the_reel(rig, said):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice(said)])
    report = r.run()
    assert report.status == QaStatus.REJECTED
    assert {f.stage for f in report.findings if f.severity == "reject"} == {"speech"}
    assert any(t.source == "speech" and t.text == said for t in report.texts)
    assert r.blockers()


def test_claims_in_frame_and_speech_are_both_reported(rig):
    r = rig(ocr=FakeOcr({"frame@0.500": spoken("200+ reviews")}), voices=[FakeVoice("fully guaranteed")])
    report = r.run()
    assert report.status == QaStatus.REJECTED
    assert {f.stage for f in report.findings} == {"ocr", "speech"}


def test_photo_text_is_checked_too(rig):
    r = rig(kind="photo", ocr=FakeOcr({"JPEGDATA": spoken("Best cleaners in Chicago")}), content=b"JPEGDATA")
    report = r.run()
    assert report.status == QaStatus.REJECTED
    assert states(report)["speech"] == "not_applicable"
    assert [f.at_s for f in report.findings] == [None]
    assert not any(c[0] == "ffmpeg" for c in r.tools.calls)  # a photo is its own key frame


# --- doubt goes to quarantine, noise is ignored -----------------------------------------------------------------


def test_a_doubtful_word_that_would_change_the_verdict_goes_to_quarantine(rig):
    words = spoken("Fully insured") + [OcrWord("guaranteed", 45.0)]
    r = rig(ocr=FakeOcr({"frame@1.500": words}), voices=[FakeVoice("")])
    report = r.run()
    assert report.status == QaStatus.QUARANTINED
    assert {c[1] for c in codes(report)} == {"quarantine"}
    assert any(t.doubtful_text.endswith("guaranteed") for t in report.texts)
    assert "quarantined" in r.blockers()[0]


def test_texture_noise_and_harmless_doubt_do_not_stop_a_reel(rig):
    # Stray digits and fragments from a textured floor are not claims; a doubtful word that changes nothing passes.
    words = spoken("Fully insured") + [OcrWord("7", 4.0), OcrWord("ee", 9.0), OcrWord("|", 12.0), OcrWord("tile", 45.0)]
    r = rig(ocr=FakeOcr({"frame@1.500": words}), voices=[FakeVoice("")])
    assert r.run().status == QaStatus.PASSED


def test_a_claim_read_below_the_noise_floor_goes_to_a_person_not_to_a_pass(rig):
    # Review T3.7 P1: low confidence is no proof that nothing is written there.
    for words in ([OcrWord("guaranteed", 12.0)], [OcrWord("200+", 29.0), OcrWord("reviews", 29.0)],
                  spoken("Fully insured") + [OcrWord("bonded", 3.0)]):
        r = rig(ocr=FakeOcr({"frame@1.500": words}), voices=[FakeVoice("")])
        report = r.run()
        assert report.status == QaStatus.QUARANTINED, words
        assert all(f.severity == "quarantine" and f.code.startswith("doubtful_") and f.at_s == 1.5 for f in report.findings)
        assert "quarantined" in r.blockers()[0]


def test_a_definite_violation_beats_doubt(rig):
    r = rig(ocr=FakeOcr({"frame@1.500": spoken("200+ reviews") + [OcrWord("guaranteed", 45.0)]}), voices=[FakeVoice("")])
    assert r.run().status == QaStatus.REJECTED


def test_a_held_title_card_is_read_once(rig):
    ocr = FakeOcr({"frame": spoken("Fully insured")})
    r = rig(ocr=ocr, voices=[FakeVoice("")], same_frames=True)
    report = r.run()
    assert report.status == QaStatus.PASSED and ocr.reads == 1
    assert "6 frames, 1 distinct" in next(s.detail for s in report.stages if s.name == "ocr")


def test_speech_without_a_provider_is_skipped_out_loud_and_quarantined(rig):
    r = rig(ocr=FakeOcr(), voices=())
    report = r.run()
    assert states(report)["speech"] == "skipped" and "GROQ_KEY_1" in report.stages[2].detail
    assert report.status == QaStatus.QUARANTINED
    assert "quarantined" in r.blockers()[0]


def test_a_video_without_audio_has_nothing_to_transcribe(rig):
    r = rig(ocr=FakeOcr(), voices=(), probe=video_probe(audio=False))
    report = r.run()
    assert states(report)["speech"] == "not_applicable" and report.status == QaStatus.PASSED


def test_no_ocr_engine_is_skipped_out_loud_and_quarantined(rig):
    r = rig(ocr=None, voices=[FakeVoice("")])
    report = r.run()
    assert states(report)["ocr"] == "skipped" and "tesseract" in report.stages[1].detail
    assert report.status == QaStatus.QUARANTINED


def test_every_provider_failing_leaves_the_run_unfinished_not_passed(rig):
    first, second = FakeVoice(error=ProviderError("groq answered 500"), name="a"), FakeVoice(error=RuntimeError("down"), name="b")
    r = rig(ocr=FakeOcr(), voices=[first, second])
    report = r.run()
    assert report.status == QaStatus.INCOMPLETE and states(report)["speech"] == "incomplete"
    assert "a: ProviderError" in report.stages[2].detail and "b: RuntimeError" in report.stages[2].detail
    assert r.ledger.events("wwg", report.run_id) == ["speech:a:request", "speech:a:failed", "speech:b:request", "speech:b:failed"]


def test_a_failing_provider_hands_over_to_the_next(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice(error=ProviderError("429"), name="a"), FakeVoice("pay after the clean", name="b")])
    report = r.run()
    assert report.status == QaStatus.PASSED and "provider b" in report.stages[2].detail


def test_audio_over_the_limit_is_left_to_a_person(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")], config=QaConfig(max_audio_bytes=2))
    report = r.run()
    assert states(report)["speech"] == "skipped" and report.status == QaStatus.QUARANTINED


# --- visualRules ---------------------------------------------------------------------------------------------

RULES = {"caps": "Avoid until a cap is approved", "faces": "Only the exact catalog files",
         "proofPhotos": "Real before/after photos stay unretouched and paired"}


def test_visual_rules_nobody_reviewed_quarantine_the_file(rig, make_policy):
    r = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")])
    report = r.run()
    assert report.status == QaStatus.QUARANTINED
    assert {f.match for f in report.findings} == set(RULES) and {f.code for f in report.findings} == {"visual_rule_unreviewed"}
    assert "unreviewed: caps, faces, proofPhotos" in report.stages[3].detail


def test_reviewed_visual_rules_pass_and_a_violation_rejects(rig, make_policy):
    r = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")])
    assert r.run(visual_review={k: "ok" for k in RULES}).status == QaStatus.PASSED
    report = r.run(visual_review={"caps": "ok", "faces": "ok", "proofPhotos": "violated"})
    assert report.status == QaStatus.REJECTED
    assert [(f.code, f.match, f.detail) for f in report.findings] == [
        ("visual_rule_violated", "proofPhotos", "Real before/after photos stay unretouched and paired")]


def test_only_the_exact_approved_file_skips_a_rule(rig, make_policy):
    catalog = {"faces": [hashlib.sha256(b"catalog-face").hexdigest()]}
    ok = {"caps": "ok", "proofPhotos": "ok"}
    approved = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")], content=b"catalog-face",
                   approved_files=catalog)
    assert approved.run(visual_review=ok).status == QaStatus.PASSED  # a catalog file needs no verdict for faces
    # The same picture re-saved is another file: the approval does not follow it ("never infer approval of a changed file").
    resaved = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")], content=b"catalog-face, re-saved",
                  approved_files=catalog)
    report = resaved.run(visual_review=ok)
    assert report.status == QaStatus.QUARANTINED and [f.match for f in report.findings] == ["faces"]


def test_a_violated_verdict_outranks_a_file_approval(rig, make_policy):
    catalog = {"faces": [hashlib.sha256(b"catalog-face").hexdigest()]}
    r = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")], content=b"catalog-face", approved_files=catalog)
    report = r.run(visual_review={"caps": "ok", "faces": "violated", "proofPhotos": "ok"})
    assert report.status == QaStatus.REJECTED and [f.match for f in report.findings] == ["faces"]


def test_a_bad_visual_verdict_is_a_caller_bug(rig, make_policy):
    r = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")])
    with pytest.raises(ValueError, match="verdict"):
        r.run(visual_review={"caps": "fine"})


def test_a_malformed_visual_rules_block_stops_the_run(rig, make_policy):
    r = rig(policy=make_policy(["caps"]), ocr=FakeOcr(), voices=[FakeVoice("")])
    report = r.run()
    assert report.status == QaStatus.INCOMPLETE and "not an object" in report.stages[3].detail


# --- ffprobe QA ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("probe,code", [
    (video_probe(codec_name="hevc"), "probe_codec"),
    (video_probe(pix_fmt="yuv444p"), "probe_pix_fmt"),
    (video_probe(sample_aspect_ratio="16:9"), "probe_sar"),
    (video_probe(width=0), "probe_dimensions"),
    ({"streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 10, "height": 10,
                   "sample_aspect_ratio": "1:1"}], "format": {"duration": "N/A"}}, "probe_duration"),
    ({"streams": [{"codec_type": "audio"}]}, "probe_no_video_stream"),
])
def test_an_unpublishable_video_is_rejected(rig, probe, code):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")], probe=probe)
    report = r.run()
    assert report.status == QaStatus.REJECTED and code in {f.code for f in report.findings}


def test_a_video_codec_in_a_photo_slot_is_rejected(rig):
    r = rig(kind="photo", ocr=FakeOcr(), probe=photo_probe(codec_name="h264"))
    assert {f.code for f in r.run().findings} == {"probe_image_format"}


def test_unset_sample_aspect_ratio_is_square(rig):
    for sar in ("0:1", "N/A", None):
        probe = video_probe(sample_aspect_ratio=sar)
        assert rig(ocr=FakeOcr(), voices=[FakeVoice("")], probe=probe).run().status == QaStatus.PASSED


def test_an_unreadable_file_is_rejected_and_no_more_work_is_done(rig):
    ocr = FakeOcr()
    r = rig(ocr=ocr, voices=[FakeVoice("")], probe_rc=1)
    report = r.run()
    assert report.status == QaStatus.REJECTED and [f.code for f in report.findings] == ["probe_unreadable"]
    assert states(report)["ocr"] == states(report)["speech"] == "not_run" and ocr.reads == 0


def test_parse_probe_garbage_is_unreadable_not_a_crash():
    info, findings = parse_probe(b"not json", "video")
    assert info is None and findings[0].code == "probe_unreadable"


def test_frame_times_cover_the_whole_video():
    assert frame_times(2.0, interval=0.5, max_frames=60) == [0.0, 0.25, 0.75, 1.25, 1.75]
    assert frame_times(0.3, interval=1.0, max_frames=60) == [0.0, 0.05, 0.15]
    spread = frame_times(120.0, interval=1.0, max_frames=10)
    assert len(spread) == 12 and spread[1] == 6.0 and spread[-2] == 114.0  # the late caption is not cut off by the cap
    assert spread[0] == 0.0 and spread[-1] == 119.75  # the first and the last frame are always read


def test_a_card_that_sits_before_the_first_midpoint_or_after_the_last_is_still_read(rig):
    # Review T3.7 P1: with midpoints only, a 0.4 s title in a 4 s clip fell between the frames and the reel passed.
    for at, frame in ((0.0, "frame@0.000"), (3.75, "frame@3.750")):
        r = rig(ocr=FakeOcr({frame: spoken("200+ reviews")}), voices=[FakeVoice("")])
        report = r.run()
        assert report.status == QaStatus.REJECTED and {f.at_s for f in report.findings} == {at}


def test_text_that_stays_on_screen_for_one_sampling_interval_is_always_read():
    # The guarantee of the sampling: a caption visible for `interval` seconds is in some frame, wherever it starts.
    for duration in (4.0, 9.0, 59.5, 120.0):
        times = frame_times(duration, interval=1.0, max_frames=120)
        starts = [i * 0.05 for i in range(int((duration - 1.0) / 0.05) + 1)]
        missed = [a for a in starts if not any(a <= t <= a + 1.0 for t in times)]
        assert not missed, (duration, missed[:3])


def test_a_video_the_cap_can_only_sample_goes_to_a_person(rig):
    # Review T3.7 P1: past the cap the sampling cannot guarantee a caption is seen, so it is no automatic pass.
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")], config=QaConfig(max_frames=3))  # 4 s at one frame per second
    report = r.run()
    assert report.status == QaStatus.QUARANTINED
    assert [(f.stage, f.code) for f in report.findings] == [("ocr", "ocr_sparse_sampling")]
    full = rig(ocr=FakeOcr(), voices=[FakeVoice("")], config=QaConfig(max_frames=4))
    assert full.run().status == QaStatus.PASSED


def test_tesseract_tsv_is_parsed_to_words_with_confidence():
    tsv = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
           "1\t1\t0\t0\t0\t0\t0\t0\t640\t360\t-1\t\n"
           "4\t1\t1\t1\t1\t0\t148\t152\t344\t56\t-1\t\n"
           "5\t1\t1\t1\t1\t1\t148\t152\t121\t56\t96.516632\tFully\n"
           "5\t1\t1\t1\t1\t2\t294\t152\t198\t45\t96.607384\tinsured\n"
           "5\t1\t1\t1\t1\t3\t300\t152\t10\t45\t-1\t\"\n")
    assert parse_tesseract_tsv(tsv) == [OcrWord("Fully", 96.516632), OcrWord("insured", 96.607384)]
    with pytest.raises(qa.ToolFailed):
        parse_tesseract_tsv("")


# --- MED-5: an unfinished check never lets the slot through ---------------------------------------------------


def test_unfinished_qa_blocks_admission(rig):
    # never checked
    r = rig(ocr=KilledOcr(), voices=[FakeVoice("")])
    assert "has no QA result" in r.blockers()[0]
    # killed half way: the row the run began with stays `incomplete` and blocks
    with pytest.raises(Killed):
        r.run()
    record = r.ledger.latest("wwg", r.asset.sha256)
    assert record.status == QaStatus.INCOMPLETE
    assert "QA is unfinished" in r.blockers()[0]
    # a run that stops at its deadline is unfinished too, whatever it saw before
    slow = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    clock = {"now": NOW}

    def advancing(argv, *, timeout):
        done = slow.tools(argv, timeout=timeout)
        if argv[0] == "ffprobe":
            clock["now"] += timedelta(minutes=40)  # the probe "took" longer than the run is allowed to
        return done

    report = slow.run(clock=lambda: clock["now"], runner=advancing)
    assert report.status == QaStatus.INCOMPLETE and states(report)["probe"] == "incomplete" and "deadline" in report.stages[0].detail
    assert states(report)["ocr"] == states(report)["speech"] == states(report)["visual"] == "not_run"
    assert "QA is unfinished" in slow.blockers()[0]
    # finished: the gate opens
    done = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    assert done.run().status == QaStatus.PASSED and done.blockers() == []


def test_a_rerun_after_a_crash_replaces_the_unfinished_row(rig):
    r = rig(ocr=KilledOcr(), voices=[FakeVoice("")])
    with pytest.raises(Killed):
        r.run()
    r.ocr = FakeOcr()
    r.qa = r.build(r.qa.facts)
    assert r.blockers() and r.run().status == QaStatus.PASSED and r.blockers() == []


def test_a_rejected_run_names_its_codes_in_the_blocker(rig):
    rejected = rig(ocr=FakeOcr({"frame@0.500": spoken("bonded")}), voices=[FakeVoice("")])
    rejected.run()
    assert "rejected by QA" in rejected.blockers()[0] and "prohibited_phrase" in rejected.blockers()[0]


def test_the_gate_binds_bytes_and_tenant(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    r.run()
    other_tenant = r.asset.model_copy(update={"tenant_slug": "yourhelp"})
    unpinned = r.asset.model_copy(update={"sha256": None})
    changed = r.asset.model_copy(update={"sha256": "0" * 64})
    assert qa_blockers(r.ledger, r.qa.facts, "wwg", [r.asset]) == []
    out = qa_blockers(r.ledger, r.qa.facts, "wwg", [other_tenant, unpinned, changed])
    assert ["another tenant" in out[0], "no sha256" in out[1], "no QA result" in out[2]] == [True] * 3
    assert r.ledger.latest("yourhelp", r.asset.sha256) is None  # a tenant never reads another tenant's results


def test_every_media_of_a_slot_needs_a_pass(rig, tmp_path):
    good = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    good.run()
    second = Asset(tenant_slug="wwg", source="x", kind="photo", sha256="1" * 64)
    out = qa_blockers(good.ledger, good.qa.facts, "wwg", [good.asset, second])
    assert len(out) == 1 and second.id in out[0]


def test_a_file_that_is_not_the_assets_bytes_is_a_caller_bug(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    r.path.write_bytes(b"swapped")
    with pytest.raises(ValueError, match="sha256 differs"):
        r.run()
    assert r.ledger.latest("wwg", r.asset.sha256) is None


def test_an_asset_of_another_tenant_is_refused(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    with pytest.raises(ValueError, match="tenant"):
        r.qa.run(r.asset.model_copy(update={"tenant_slug": "yourhelp"}), r.path, locations=LOCS, runner=r.tools)


# --- facts change: the result goes stale, a stale policy does no work ---------------------------------------------


def test_a_facts_edit_makes_the_stored_result_stale(rig, make_policy):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    assert r.run().status == QaStatus.PASSED and r.blockers() == []
    facts_file = r.qa.facts.facts.path
    data = json.loads(facts_file.read_text())
    data["approvedClaims"]["fullyInsured"] = False  # a fact is withdrawn
    facts_file.write_text(json.dumps(data))
    reloaded = r.qa.facts.reload()
    assert any("stale" in b for b in qa_blockers(r.ledger, reloaded, "wwg", [r.asset]))
    r.qa = r.build(reloaded)
    assert r.run().status == QaStatus.PASSED and r.blockers() == []  # re-checked against the new facts


def test_a_policy_older_than_its_facts_file_does_no_work(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    facts_file = r.qa.facts.facts.path
    data = json.loads(facts_file.read_text())
    data["approvedClaims"]["rating"] = "4.9"
    facts_file.write_text(json.dumps(data))
    report = r.run()
    assert report.status == QaStatus.INCOMPLETE and "facts_unavailable" in report.stages[0].detail
    assert r.tools.calls == [] and r.ledger.latest("wwg", r.asset.sha256) is None


def test_a_claim_withdrawn_from_the_facts_is_rejected_on_screen(rig, make_policy):
    policy = make_policy(edit=lambda d: d["approvedClaims"].update(fullyInsured=False))
    r = rig(policy=policy, ocr=FakeOcr({"frame@1.500": spoken("Fully insured")}), voices=[FakeVoice("")])
    report = r.run()
    assert report.status == QaStatus.REJECTED and {f.code for f in report.findings} == {"claim_unsupported"}


# --- quarantine: a person releases or refuses ------------------------------------------------------------------


def quarantined(rig):
    r = rig(ocr=FakeOcr({"frame@1.500": spoken("Fully insured") + [OcrWord("guaranteed", 45.0)]}), voices=[FakeVoice("")])
    report = r.run()
    assert report.status == QaStatus.QUARANTINED
    return r, report


def test_an_approver_releases_a_quarantine_and_the_gate_opens(rig):
    r, report = quarantined(rig)
    assert r.blockers()
    record = r.ledger.review("wwg", report.run_id, actor="yevhen", decision="release", note="it is the tile pattern")
    assert record.status == QaStatus.RELEASED and record.reviewer == "yevhen" and record.report.status == QaStatus.QUARANTINED
    assert r.blockers() == []


def test_a_release_does_not_survive_a_facts_change(rig):
    r, report = quarantined(rig)
    r.ledger.review("wwg", report.run_id, actor="yevhen", decision="release")
    facts_file = r.qa.facts.facts.path
    data = json.loads(facts_file.read_text())
    data["approvedClaims"]["rating"] = "4.9"
    facts_file.write_text(json.dumps(data))
    assert any("stale" in b for b in qa_blockers(r.ledger, r.qa.facts.reload(), "wwg", [r.asset]))


def test_a_person_can_refuse_a_quarantine(rig):
    r, report = quarantined(rig)
    record = r.ledger.review("wwg", report.run_id, actor="yevhen", decision="reject", note="reads as a promise")
    assert record.status == QaStatus.REJECTED and "rejected by QA" in r.blockers()[0]


def test_only_a_quarantine_waits_for_a_person(rig):
    rejected = rig(ocr=FakeOcr({"frame@0.500": spoken("200+ reviews")}), voices=[FakeVoice("")])
    report = rejected.run()
    with pytest.raises(ValueError, match="only a quarantined run"):
        rejected.ledger.review("wwg", report.run_id, actor="yevhen", decision="release")  # replace the material instead
    r, q = quarantined(rig)
    r.ledger.review("wwg", q.run_id, actor="yevhen", decision="release")
    with pytest.raises(ValueError, match="only a quarantined run"):
        r.ledger.review("wwg", q.run_id, actor="yevhen", decision="reject")  # decided once
    with pytest.raises(ValueError, match="no QA run"):
        r.ledger.review("yourhelp", q.run_id, actor="yevhen", decision="release")  # another tenant's run id


def test_a_release_applies_to_the_run_the_person_saw(rig):
    r, old = quarantined(rig)
    new = r.run()
    assert new.run_id != old.run_id
    with pytest.raises(ValueError, match="not the latest run"):
        r.ledger.review("wwg", old.run_id, actor="yevhen", decision="release")


def test_the_ledger_keeps_every_row_inside_its_tenant(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    report = r.run()
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        r.ledger.event("yourhelp", report.run_id, "x", NOW)  # a journal row cannot hang on another tenant's run


def test_the_ledger_survives_a_reopen(rig, tmp_path):
    r = rig(ocr=FakeOcr({"frame@1.500": spoken("Fully insured") + [OcrWord("guaranteed", 45.0)]}), voices=[FakeVoice("")])
    r.ledger = QaLedger(tmp_path / "durable.sqlite")
    report = r.build(r.qa.facts).run(r.asset, r.path, locations=LOCS, clock=clock_at(NOW), runner=r.tools)
    r.ledger.review("wwg", report.run_id, actor="yevhen", decision="release", note="tile")
    r.ledger.db.close()
    with QaLedger(tmp_path / "durable.sqlite") as reopened:
        record = reopened.latest("wwg", r.asset.sha256)
        assert record.status == QaStatus.RELEASED and record.reviewer == "yevhen" and record.note == "tile"
        assert record.report.findings == report.findings and record.report.started_at == report.started_at


def test_a_decision_needs_a_named_person(rig):
    r, report = quarantined(rig)
    with pytest.raises(ValueError, match="person"):
        r.ledger.review("wwg", report.run_id, actor=" ", decision="release")


# --- window and deadline (inventory class LEASE, manual check M6 d) ---------------------------------------------------


def clock_at(moment):
    return lambda: moment


def untouched(r, report):
    assert report.status == QaStatus.INCOMPLETE
    assert all(s.state == "not_run" for s in report.stages)
    assert r.tools.calls == [] and r.ocr.reads == 0 and r.voices[0].calls == 0
    assert r.ledger.latest("wwg", r.asset.sha256) is None and r.blockers()  # nothing written, still not admitted


@pytest.mark.parametrize("label,at", [
    ("W.start - 1 min", WINDOW.start - timedelta(minutes=1)),
    ("W.start + 1 min", WINDOW.start + timedelta(minutes=1)),
    ("W.end - 1 min", WINDOW.end - timedelta(minutes=1)),
])
def test_the_run_does_not_start_near_or_inside_the_window(rig, label, at):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    report = r.run(clock=clock_at(at))
    untouched(r, report)
    assert report.stages[0].detail.split(":")[0] in {"lease_too_long", "in_window"}, label


def test_a_run_that_would_cross_into_the_window_does_not_start(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")], config=QaConfig(max_runtime=timedelta(hours=2)))
    report = r.run(clock=clock_at(WINDOW.start - timedelta(hours=1)))
    untouched(r, report)
    assert report.stages[0].detail.startswith("lease_too_long")


def test_after_the_window_the_same_run_goes_through(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    assert r.run(clock=clock_at(WINDOW.end + timedelta(minutes=1))).status == QaStatus.PASSED


def test_a_window_that_cannot_be_computed_denies(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    report = r.run(locations=[{"name": "nowhere", "lat": 40.0, "lon": 10.0, "tz": "Mars/Olympus"}])
    untouched(r, report)
    assert report.stages[0].detail.startswith("error_")


def test_a_hung_tool_is_killed_at_the_deadline_and_the_run_stays_unfinished(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")], config=QaConfig(max_runtime=timedelta(milliseconds=400)))
    started = time.monotonic()
    report = r.run(runner=lambda argv, timeout: run_subprocess(["sleep", "30"], timeout=timeout))
    assert time.monotonic() - started < 5
    assert report.status == QaStatus.INCOMPLETE and states(report)["probe"] == "incomplete"
    assert "deadline" in report.stages[0].detail and states(report)["ocr"] == "not_run"
    assert r.ledger.latest("wwg", r.asset.sha256).status == QaStatus.INCOMPLETE and r.blockers()


def test_the_deadline_kills_the_children_of_a_tool_too(tmp_path):
    pidfile = tmp_path / "child.pid"
    with pytest.raises(DeadlineExceeded):
        run_subprocess(["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"], timeout=0.4)
    pid = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the child of the killed tool is still running")


def test_a_missing_binary_is_skipped_not_passed(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])

    def runner(argv, *, timeout):
        if argv[0] == "ffmpeg":
            raise qa.ToolMissing("ffmpeg")
        return r.tools(argv, timeout=timeout)

    report = r.run(runner=runner)
    assert states(report)["ocr"] == "skipped" and "ffmpeg is not installed" in report.stages[1].detail
    assert report.status == QaStatus.QUARANTINED


# --- Groq adapter (HTTP faked) -----------------------------------------------------------------------------------

GROQ = qa.GROQ_URL


@pytest.fixture
def lease():
    return Lease(clock=clock_at(NOW), locations=tuple(LOCS), deadline=NOW + timedelta(minutes=10))


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "speech.flac"
    path.write_bytes(b"fLaC-bytes")
    return path


def test_groq_sends_the_audio_and_returns_the_transcript(respx_mock, lease, audio):
    route = respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json={"text": "pay after the clean"}))
    assert GroqWhisper(["k1"]).transcribe(audio, lease) == Transcript("pay after the clean", "groq")
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer k1" and request.headers["user-agent"]
    assert b"whisper-large-v3" in request.content and b"fLaC-bytes" in request.content


def test_groq_hands_a_refused_key_over_to_the_next(respx_mock, lease, audio):
    route = respx_mock.post(GROQ).mock(side_effect=[httpx.Response(429), httpx.Response(200, json={"text": "hi"})])
    assert GroqWhisper(["k1", "k2"]).transcribe(audio, lease).text == "hi"
    assert [c.request.headers["authorization"] for c in route.calls] == ["Bearer k1", "Bearer k2"]


def test_groq_fails_when_every_key_is_refused_and_never_prints_a_key(respx_mock, lease, audio):
    respx_mock.post(GROQ).mock(return_value=httpx.Response(403))
    voice = GroqWhisper(["secret-one", "secret-two"])
    with pytest.raises(ProviderError, match="refused all 2 keys") as caught:
        voice.transcribe(audio, lease)
    assert "secret" not in str(caught.value) and "secret" not in repr(voice)


@pytest.mark.parametrize("response", [httpx.Response(500), httpx.Response(400), httpx.Response(200, json={"no": "text"}),
                                      httpx.Response(200, content=b"<html>")])
def test_groq_errors_do_not_rotate_keys_and_are_provider_errors(respx_mock, lease, audio, response):
    route = respx_mock.post(GROQ).mock(return_value=response)
    with pytest.raises(ProviderError):
        GroqWhisper(["k1", "k2"]).transcribe(audio, lease)
    assert route.call_count == 1


def test_groq_network_error_is_a_provider_error(respx_mock, lease, audio):
    respx_mock.post(GROQ).mock(side_effect=httpx.ConnectTimeout("slow"))
    with pytest.raises(ProviderError, match="ConnectTimeout"):
        GroqWhisper(["k1"]).transcribe(audio, lease)


def test_groq_makes_no_request_once_the_window_has_opened(respx_mock, audio):
    route = respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json={"text": "x"}))
    inside = Lease(clock=clock_at(WINDOW.start + timedelta(minutes=1)), locations=tuple(LOCS),
                   deadline=WINDOW.start + timedelta(hours=1))
    with pytest.raises(WindowClosed):
        GroqWhisper(["k1"]).transcribe(audio, inside)
    assert route.call_count == 0


def test_groq_keys_come_from_numbered_env_vars_in_numeric_order():
    env = {"GROQ_KEY_10": "c", "GROQ_KEY_2": "b", "GROQ_KEY_1": "a", "GROQ_KEY_3": "  ", "GROQ_KEYX": "no", "OTHER": "x"}
    assert groq_from_env(env)._keys == ("a", "b", "c")
    assert groq_from_env({"HOME": "/x"}) is None
    with pytest.raises(ValueError):
        GroqWhisper([])


def test_reel_with_a_claim_in_speech_is_rejected_through_the_groq_adapter(rig, respx_mock):
    respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json={"text": "We are bonded and we guarantee it."}))
    r = rig(ocr=FakeOcr(), voices=[GroqWhisper(["k1"])])
    report = r.run()
    assert report.status == QaStatus.REJECTED and {f.stage for f in report.findings} == {"speech"}
    assert r.ledger.events("wwg", report.run_id) == ["speech:groq:request", "speech:groq:done"]


def test_the_window_opening_between_audio_extraction_and_the_provider_call_sends_nothing(rig, respx_mock):
    route = respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json={"text": "x"}))
    moment = {"now": NOW}
    r = rig(ocr=FakeOcr(), voices=[GroqWhisper(["k1"])],
            on_audio=lambda: moment.update(now=WINDOW.start + timedelta(minutes=1)))
    report = r.run(clock=lambda: moment["now"])
    assert route.call_count == 0
    assert report.status == QaStatus.INCOMPLETE and report.stages[2].detail.startswith("in_window")
    assert r.ledger.events("wwg", report.run_id) == ["speech:groq:request", "speech:groq:stopped"]


# --- review T3.7: a deadline the network cannot outlive, standing rejections, a gate that re-reads the facts ------------


class Dripping(httpx.SyncByteStream):
    """An answer that arrives in tiny pieces, each one well inside any HTTP timeout, while the clock runs on."""

    def __init__(self, moment, step=timedelta(seconds=30), pieces=40):
        self.moment, self.step, self.pieces = moment, step, pieces
        self.sent = 0

    def __iter__(self):
        body = b'{"text": "' + b"x" * self.pieces + b'"}'
        for i in range(len(body)):
            self.moment["now"] += self.step
            self.sent += 1
            yield body[i:i + 1]


def test_a_dripping_answer_is_cut_at_the_deadline_not_waited_for(respx_mock, audio):
    moment = {"now": NOW}
    lease = Lease(clock=lambda: moment["now"], locations=tuple(LOCS), deadline=NOW + timedelta(minutes=2))
    stream = Dripping(moment)
    respx_mock.post(GROQ).mock(return_value=httpx.Response(200, stream=stream))
    with pytest.raises(DeadlineExceeded):
        GroqWhisper(["k1"]).transcribe(audio, lease)
    assert stream.sent <= 5  # four pieces of 30 s fit the two minutes; the fifth is the last one read


def test_an_upload_stops_reading_the_file_when_the_lease_ends(audio):
    moment = {"now": NOW}
    lease = Lease(clock=lambda: moment["now"], locations=tuple(LOCS), deadline=NOW + timedelta(minutes=2))
    with audio.open("rb") as handle:
        wrapped = qa._DeadlineFile(handle, lease)
        assert wrapped.read(4) == b"fLaC" and wrapped.tell() == 4
        moment["now"] = lease.deadline  # the lease ends in the middle of the upload
        with pytest.raises(DeadlineExceeded):
            wrapped.read(4)


def test_a_stage_that_ends_after_the_deadline_leaves_the_run_unfinished(rig):
    # Review T3.7 P1: an answer that arrives after W.start - margin must not be recorded as a pass.
    clock = {"now": NOW}

    class LateOcr(FakeOcr):
        def read(self, image, lease):
            clock["now"] += timedelta(minutes=40)  # the one and only frame is read after the lease has ended
            return []

    r = rig(kind="photo", ocr=LateOcr())
    report = r.run(clock=lambda: clock["now"])
    assert report.status == QaStatus.INCOMPLETE and states(report)["ocr"] == "incomplete"
    assert states(report)["speech"] == states(report)["visual"] == "not_run" and "deadline" in report.stages[1].detail
    assert "QA is unfinished" in r.blockers()[0]


@pytest.mark.parametrize("answer", [{"text": None}, {"text": []}, {"text": {}}, {"text": 7}, {"text": True}])
def test_a_transcript_that_is_not_text_is_a_broken_answer_not_silence(respx_mock, lease, audio, answer):
    # Review T3.7 P2: str(None) was "None" and the speech stage passed with nothing checked.
    respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json=answer))
    with pytest.raises(ProviderError, match="not text"):
        GroqWhisper(["k1"]).transcribe(audio, lease)


def test_an_empty_transcript_is_silence(respx_mock, lease, audio):
    respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json={"text": ""}))
    assert GroqWhisper(["k1"]).transcribe(audio, lease).text == ""


def test_a_broken_answer_hands_over_to_the_next_provider_or_leaves_the_run_unfinished(rig, respx_mock):
    respx_mock.post(GROQ).mock(return_value=httpx.Response(200, json={"text": None}))
    r = rig(ocr=FakeOcr(), voices=[GroqWhisper(["k1"])])
    report = r.run()
    assert report.status == QaStatus.INCOMPLETE and states(report)["speech"] == "incomplete"
    assert r.ledger.events("wwg", report.run_id) == ["speech:groq:request", "speech:groq:failed"]


def test_a_gate_with_an_old_facts_object_still_sees_a_withdrawn_fact(rig):
    # Review T3.7 P1: qa_blockers compared the report with the version the object loaded long ago.
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    assert r.run().status == QaStatus.PASSED and r.blockers() == []
    facts_file = r.qa.facts.facts.path
    original = facts_file.read_text()
    data = json.loads(original)
    data["approvedClaims"]["fullyInsured"] = False
    facts_file.write_text(json.dumps(data))
    assert any("stale" in b for b in r.blockers())  # no reload() in between
    facts_file.write_text(original)
    assert r.blockers() == []  # the file is what the run saw again
    facts_file.unlink()
    assert "cannot be read" in r.blockers()[0]  # a vanished file (a closed vault) vouches for nothing


def test_a_release_does_not_outlive_the_facts_file_it_was_given_against(rig):
    r, report = quarantined(rig)
    r.ledger.review("wwg", report.run_id, actor="yevhen", decision="release")
    assert r.blockers() == []
    facts_file = r.qa.facts.facts.path
    data = json.loads(facts_file.read_text())
    data["approvedClaims"]["rating"] = "4.9"
    facts_file.write_text(json.dumps(data))
    assert any("stale" in b for b in r.blockers())


def test_a_gate_without_media_asks_nothing_of_the_facts(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    r.qa.facts.facts.path.unlink()
    assert qa_blockers(r.ledger, r.qa.facts, "wwg", []) == []


def test_the_facts_of_another_tenant_open_nothing(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")])
    r.run()
    assert "tenant" in qa_blockers(r.ledger, r.qa.facts, "yourhelp", [r.asset])[0]


def test_an_exact_rejection_stands_when_the_same_bytes_are_run_with_a_weaker_check(rig):
    # Review T3.7 P2: rejected, rerun without an OCR engine, quarantined, released: the violation was washed out.
    r = rig(ocr=FakeOcr({"frame@0.500": spoken("bonded")}), voices=[FakeVoice("")])
    first = r.run()
    assert first.status == QaStatus.REJECTED
    r.ocr = None
    r.qa = r.build(r.qa.facts)
    second = r.run()
    assert second.status == QaStatus.QUARANTINED
    with pytest.raises(ValueError, match="already rejected these bytes"):
        r.ledger.review("wwg", second.run_id, actor="yevhen", decision="release")
    assert r.blockers() and r.ledger.latest("wwg", r.asset.sha256).status == QaStatus.QUARANTINED
    # A person can still refuse it, and a quarantine that nobody released stays closed.
    assert r.ledger.review("wwg", second.run_id, actor="yevhen", decision="reject").status == QaStatus.REJECTED


def test_a_later_clean_looking_run_does_not_lift_an_exact_rejection(rig):
    r = rig(ocr=FakeOcr({"frame@0.500": spoken("bonded")}), voices=[FakeVoice("")])
    assert r.run().status == QaStatus.REJECTED
    r.ocr = FakeOcr()  # the engine read nothing this time
    r.qa = r.build(r.qa.facts)
    assert r.run().status == QaStatus.PASSED
    assert "rejected by QA" in r.blockers()[0] and "replace the material" in r.blockers()[0]


def test_a_rejection_ends_with_new_facts(rig):
    r = rig(ocr=FakeOcr({"frame@0.500": spoken("bonded")}), voices=[FakeVoice("")])
    r.run()
    old = r.qa.facts
    r.ocr = FakeOcr()
    r.qa = r.build(old)
    r.run()
    assert r.blockers()
    data = json.loads(old.facts.path.read_text())
    data["approvedClaims"]["rating"] = "4.9"  # the facts were revised: every stored result, rejections included, is old
    old.facts.path.write_text(json.dumps(data))
    r.qa = r.build(old.reload())
    assert r.run().status == QaStatus.PASSED and r.blockers() == []
    assert r.ledger.rejection("wwg", r.asset.sha256, facts_version=old.version, claims_digest=old.claims_digest,
                              qa_version=qa.QA_VERSION) is not None  # the old rejection is still on record


def test_a_probe_killed_by_a_signal_is_a_tool_failure_not_a_verdict_on_the_file(rig):
    r = rig(ocr=FakeOcr(), voices=[FakeVoice("")], probe_rc=-9)
    report = r.run()
    assert report.status == QaStatus.INCOMPLETE and states(report)["probe"] == "incomplete"
    assert "signal 9" in report.stages[0].detail and not report.findings
    r.tools.probe_rc = 0  # the next run may succeed: nothing was held against the file
    assert r.run().status == QaStatus.PASSED


def test_the_report_says_what_each_visual_rule_passed_on(rig, make_policy):
    catalog = {"faces": [hashlib.sha256(b"catalog-face").hexdigest()]}
    r = rig(policy=make_policy(RULES), ocr=FakeOcr(), voices=[FakeVoice("")], content=b"catalog-face", approved_files=catalog)
    report = r.run(visual_review={"caps": "ok", "proofPhotos": "ok"})
    assert report.status == QaStatus.PASSED
    assert "cleared by caps: verdict ok; faces: approved file; proofPhotos: verdict ok" in report.stages[3].detail


# --- the real tools, when they are installed ------------------------------------------------------------------------

REAL = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "tesseract"))


def make_clip(path, text, *, audio=True):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=640x360:d=3:r=10"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-shortest", "-c:a", "aac"]
    cmd += ["-vf", f"drawtext=text='{text}':fontcolor=black:fontsize=56:x=(w-text_w)/2:y=(h-text_h)/2",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", str(path)]
    subprocess.run(cmd, check=True, timeout=60)


def real_rig(tmp_path, make_policy, text, voices=()):
    clip = tmp_path / "real.mp4"
    make_clip(clip, text)
    ledger = QaLedger(tmp_path / "real-qa.sqlite")
    asset = Asset(tenant_slug="wwg", source=str(clip), kind="video", sha256=qa._sha256(clip))
    engine = MediaQa(make_policy(), ledger, ocr=qa.default_ocr(), transcribers=voices)
    return engine, asset, clip, ledger


@pytest.mark.skipif(not REAL, reason="needs ffmpeg, ffprobe and tesseract")
def test_real_tools_reject_an_unapproved_claim_burned_into_a_reel(tmp_path, make_policy):
    engine, asset, clip, ledger = real_rig(tmp_path, make_policy, "200+ reviews", voices=[FakeVoice("")])
    report = engine.run(asset, clip, locations=LOCS, clock=clock_at(NOW))
    assert states(report)["probe"] == "ok" and states(report)["ocr"] == "ok" and states(report)["speech"] == "ok"
    assert report.status == QaStatus.REJECTED
    assert {f.stage for f in report.findings if f.severity == "reject"} == {"ocr"}
    assert qa_blockers(ledger, engine.facts, "wwg", [asset])


@pytest.mark.skipif(not REAL, reason="needs ffmpeg, ffprobe and tesseract")
def test_real_tools_pass_an_approved_claim_and_catch_a_claim_in_the_audio_path(tmp_path, make_policy):
    engine, asset, clip, ledger = real_rig(tmp_path, make_policy, "Fully insured", voices=[FakeVoice("")])
    report = engine.run(asset, clip, locations=LOCS, clock=clock_at(NOW))
    assert report.status == QaStatus.PASSED, report.findings
    assert report.claims_used == ["fully_insured"]
    loud = MediaQa(engine.facts, ledger, ocr=qa.default_ocr(), transcribers=[FakeVoice("we guarantee it")])
    again = loud.run(asset, clip, locations=LOCS, clock=clock_at(NOW))
    assert again.status == QaStatus.REJECTED and {f.stage for f in again.findings} == {"speech"}


@pytest.mark.skipif(not REAL, reason="needs ffmpeg, ffprobe and tesseract")
def test_real_tools_reject_a_claim_that_flashes_only_at_the_start_of_the_reel(tmp_path, make_policy):
    # Review T3.7 P1, reproduced with the real tools: "200+ reviews" in the first 0.4 s of a clip passed the midpoints.
    clip = tmp_path / "flash.mp4"
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=640x360:d=4:r=10",
           "-vf", "drawtext=text='200+ reviews':fontcolor=black:fontsize=56:x=(w-text_w)/2:y=(h-text_h)/2:enable='lt(t,0.4)'",
           "-pix_fmt", "yuv420p", "-c:v", "libx264", str(clip)]
    subprocess.run(cmd, check=True, timeout=60)
    ledger = QaLedger(tmp_path / "flash-qa.sqlite")
    asset = Asset(tenant_slug="wwg", source=str(clip), kind="video", sha256=qa._sha256(clip))
    engine = MediaQa(make_policy(), ledger, ocr=qa.default_ocr())
    report = engine.run(asset, clip, locations=LOCS, clock=clock_at(NOW))
    assert report.status == QaStatus.REJECTED and {f.at_s for f in report.findings if f.severity == "reject"} == {0.0}
    assert qa_blockers(ledger, engine.facts, "wwg", [asset])


@pytest.mark.skipif(not shutil.which("ffprobe") or not shutil.which("ffmpeg"), reason="needs ffprobe")
def test_real_ffprobe_flags_an_hevc_clip_and_accepts_the_h264_one(tmp_path, make_policy):
    good, bad = tmp_path / "good.mp4", tmp_path / "bad.mp4"
    make_clip(good, "x", audio=False)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(good), "-c:v", "mpeg4", str(bad)], check=True, timeout=60)
    for path, expected in ((good, set()), (bad, {"probe_codec"})):
        done = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                              capture_output=True, check=True, timeout=30)
        info, findings = parse_probe(done.stdout, "video")
        assert info is not None and {f.code for f in findings} == expected
