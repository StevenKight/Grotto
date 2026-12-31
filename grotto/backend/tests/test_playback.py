"""
test_playback.py

Tests for the streaming slice: probing, signing, byte ranges, HLS planning,
subtitle conversion, watch progress, and the next-episode logic.

Nothing here runs ffmpeg or ffprobe. The parsing halves are pure functions
tested against canned ffprobe JSON, and the routes get their probe result from
the `fake_probe` fixture - so the suite passes on a machine with no ffmpeg
installed, which is the point of keeping the parsing separate from the
subprocess that feeds it.
"""

import asyncio
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.config import get_settings
from app.db.models import PLAY_DIRECT, PLAY_HLS, SUBTITLE_EMBEDDED, SUBTITLE_EXTERNAL
from app.routes.play import _audio_tracks
from app.routes.turns import in_turn
from app.services.availability import resolve_series
from app.services.probe import (
    ProbeResult,
    chapter_markers,
    external_subtitles,
    language_code,
    language_name,
    parse_probe,
)
from app.services.progress import next_episode, time_left_label
from app.services.sonarr import SonarrClient
from app.services.stream import (
    TONEMAP_OPENCL,
    TONEMAP_SOFTWARE,
    FileId,
    HlsService,
    MediaFile,
    SignatureError,
    StreamError,
    StreamService,
    available_qualities,
    build_playlist,
    choose_mode,
    encoder_probe,
    open_files,
    parse_range,
    resolve_media_path,
    segment_plan,
    sign_for,
    tonemap_probe,
    translate_path,
    verify,
    within_media_root,
)
from app.services.subtitles import SubtitleService, ass_to_vtt, srt_to_vtt, to_webvtt
from tests.conftest import (
    RADARR_URL,
    radarr_movie,
    sonarr_episode,
    sonarr_series,
)

# ---------------------------------------------------------------------------
# Probe parsing
# ---------------------------------------------------------------------------


def ffprobe_payload(**overrides) -> dict:
    """
    Canned ffprobe JSON, shaped exactly as ffprobe 7 returns it.

    Taken from a real 4K HEVC remux: a video stream with no language tag, an
    E-AC3 track, and text subtitles whose `title` carries the variant rather
    than the language.
    """
    payload = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "disposition": {"default": 1}},
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "eac3",
                "channels": 6,
                "tags": {"language": "eng"},
                "disposition": {"default": 1},
            },
            {
                "index": 2,
                "codec_type": "subtitle",
                "codec_name": "subrip",
                "tags": {"language": "eng", "title": "British"},
                "disposition": {},
            },
            {
                "index": 3,
                "codec_type": "subtitle",
                "codec_name": "hdmv_pgs_subtitle",
                "tags": {"language": "fre"},
                "disposition": {},
            },
        ],
        "format": {
            "format_name": "matroska,webm",
            "duration": "8700.650000",
            "size": "27162894845",
        },
        "chapters": [],
    }
    payload.update(overrides)
    return payload


class TestProbeParsing:
    def test_reads_container_codec_and_duration(self):
        result = parse_probe(ffprobe_payload())
        assert result.container == "matroska,webm"
        assert result.video_codec == "hevc"
        assert result.duration_s == pytest.approx(8700.65)
        assert result.size == 27162894845

    def test_audio_track_is_labelled_for_the_menu(self):
        result = parse_probe(ffprobe_payload())
        assert len(result.audio_tracks) == 1
        track = result.audio_tracks[0]
        assert track["index"] == 1
        assert track["language"] == "en"
        assert track["label"] == "English · 5.1"

    def test_image_subtitles_are_dropped_rather_than_offered(self):
        """
        A PGS track would need OCR to become WebVTT. Listing it and having it
        render as nothing is worse than not listing it.
        """
        result = parse_probe(ffprobe_payload())
        assert [t["codec"] for t in result.subtitle_tracks] == ["subrip"]

    def test_subtitle_label_leads_with_the_language(self):
        result = parse_probe(ffprobe_payload())
        assert result.subtitle_tracks[0]["label"] == "English · British"
        assert result.subtitle_tracks[0]["source"] == SUBTITLE_EMBEDDED

    def test_sdh_disposition_is_flagged_and_labelled(self):
        payload = ffprobe_payload()
        payload["streams"][2]["disposition"] = {"hearing_impaired": 1}
        payload["streams"][2]["tags"] = {"language": "eng"}
        result = parse_probe(payload)
        assert result.subtitle_tracks[0]["sdh"] is True
        assert result.subtitle_tracks[0]["label"] == "English (SDH)"

    def test_first_video_stream_wins_over_cover_art(self):
        """
        Matroska files often carry a thumbnail as a second video stream. The
        picture is the first one.
        """
        payload = ffprobe_payload()
        payload["streams"].append(
            {"index": 4, "codec_type": "video", "codec_name": "mjpeg"}
        )
        assert parse_probe(payload).video_codec == "hevc"

    def test_duration_falls_back_to_the_video_stream(self):
        payload = ffprobe_payload()
        del payload["format"]["duration"]
        payload["streams"][0]["duration"] = "120.5"
        assert parse_probe(payload).duration_s == pytest.approx(120.5)

    def test_untagged_language_is_an_absence_not_a_language(self):
        assert language_code("und") is None
        assert language_code(None) is None
        assert language_code("eng") == "en"

    def test_language_names_use_the_name_not_the_tag(self):
        """ffprobe writes ISO 639-2/B, which nobody expects to read."""
        assert language_name("ger") == "German"
        assert language_name("fre") == "French"
        assert language_name("eng") == "English"


class TestDirectPlayDecision:
    def test_h264_aac_in_mp4_plays_directly(self):
        result = ProbeResult(
            container="mov,mp4,m4a,3gp,3g2,mj2",
            video_codec="h264",
            audio_tracks=[{"codec": "aac"}],
        )
        assert result.can_direct_play is True
        assert result.needs_transcode is False

    def test_10_bit_h264_needs_a_real_transcode(self):
        """The codec's name is right, but most browsers can't decode it."""
        payload = ffprobe_payload()
        payload["format"]["format_name"] = "mov,mp4,m4a,3gp,3g2,mj2"
        payload["streams"][0].update(codec_name="h264", pix_fmt="yuv420p10le")
        payload["streams"][1]["codec_name"] = "aac"
        result = parse_probe(payload)
        assert result.can_direct_play is False
        assert result.needs_transcode is True

        payload["streams"][0]["pix_fmt"] = "yuv420p"
        assert parse_probe(payload).can_direct_play is True

    @pytest.mark.parametrize(
        ("width", "height", "offered"),
        [
            (640, 360, ["original"]),
            (1280, 720, ["original", "720p", "480p"]),
            (1280, 536, ["original", "720p", "480p"]),
            (1916, 796, ["original", "1080p", "720p", "480p"]),
            (1440, 1080, ["original", "1080p", "720p", "480p"]),
            (3840, 2160, ["original", "1080p", "720p", "480p"]),
            (None, None, ["original", "1080p", "720p", "480p"]),
        ],
    )
    def test_no_quality_above_the_files_own(self, width, height, offered):
        payload = ffprobe_payload()
        payload["streams"][0].update(width=width, height=height)
        probe = parse_probe(payload)
        file = MediaFile(FileId("movie", 1, 0, 0, 1), "/media/x.mp4", probe)
        assert [q["id"] for q in available_qualities(file)] == offered

    def test_hevc_needs_a_real_transcode(self):
        result = ProbeResult(
            container="matroska,webm", video_codec="hevc", audio_tracks=[{"codec": "eac3"}]
        )
        assert result.can_direct_play is False
        assert result.needs_transcode is True

    def test_h264_in_matroska_is_not_direct_play(self):
        """The container is wrong and the picture isn't."""
        result = ProbeResult(
            container="matroska,webm", video_codec="h264", audio_tracks=[{"codec": "aac"}]
        )
        assert result.can_direct_play is False
        assert result.needs_transcode is False

    def test_undecodable_audio_blocks_direct_play(self):
        result = ProbeResult(
            container="mov,mp4,m4a,3gp,3g2,mj2",
            video_codec="h264",
            audio_tracks=[{"codec": "truehd"}],
        )
        assert result.can_direct_play is False


class TestChapterMarkers:
    def chapters(self, *entries):
        return [
            {"start_time": str(start), "end_time": str(end), "tags": {"title": title}}
            for start, end, title in entries
        ]

    def test_generic_chapter_names_give_no_markers(self):
        """
        Most files are "Chapter 01" through "Chapter 12". Guessing from
        position instead would put a Skip intro button over the opening scene
        of every film on the server.
        """
        intro, credits = chapter_markers(
            self.chapters((0, 507, "Chapter 01"), (507, 1244, "Chapter 02")), 8700.0
        )
        assert intro is None
        assert credits is None

    def test_named_intro_is_found(self):
        intro, _ = chapter_markers(
            self.chapters((0, 12, "Cold open"), (12, 102, "Opening Credits")), 1400.0
        )
        assert intro == (12.0, 102.0)

    def test_implausibly_long_intro_is_rejected(self):
        """Skipping four minutes of a film by accident is worse than no button."""
        intro, _ = chapter_markers(self.chapters((0, 600, "Intro")), 5000.0)
        assert intro is None

    def test_credits_in_the_first_half_are_opening_credits(self):
        _, credits = chapter_markers(self.chapters((30, 90, "Opening credits")), 5000.0)
        assert credits is None

    def test_credits_chapter_near_the_end_is_found(self):
        _, credits = chapter_markers(
            self.chapters((0, 1300, "Episode"), (1300, 1440, "Ending")), 1440.0
        )
        assert credits == 1300.0


class TestExternalSubtitles:
    def test_bazarr_sidecar_is_found_and_labelled(self, media_root):
        media_root.write("movies/Open Season (2006)/Open.Season.mp4")
        media_root.write_text("movies/Open Season (2006)/Open.Season.en.srt", "1\n")

        tracks = external_subtitles(
            str(media_root.path / "movies/Open Season (2006)/Open.Season.mp4")
        )
        assert len(tracks) == 1
        assert tracks[0]["source"] == SUBTITLE_EXTERNAL
        assert tracks[0]["language"] == "en"
        assert tracks[0]["label"] == "English"

    def test_sdh_and_forced_markers_come_off_the_filename(self, media_root):
        media_root.write("movies/Heat/heat.mkv")
        media_root.write_text("movies/Heat/heat.en.sdh.srt", "1\n")
        media_root.write_text("movies/Heat/heat.es.forced.srt", "1\n")

        labels = {
            t["label"]
            for t in external_subtitles(str(media_root.path / "movies/Heat/heat.mkv"))
        }
        assert labels == {"English (SDH)", "Spanish (Forced)"}

    @pytest.mark.parametrize(
        ("tail", "language", "label"),
        [
            ("hi", "hi", "Hindi"),
            ("en.hi", "en", "English (SDH)"),
            ("hi.en", "en", "English (SDH)"),
            ("hi.forced", "hi", "Hindi (Forced)"),
            ("hi.sdh", "hi", "Hindi (SDH)"),
            ("hi.hi", "hi", "Hindi (SDH)"),
            ("cc", None, "Unknown (SDH)"),
        ],
    )
    def test_hi_is_hindi_only_when_no_other_language_is_named(
        self, media_root, tail, language, label
    ):
        media_root.write("movies/Heat/heat.mkv")
        media_root.write_text(f"movies/Heat/heat.{tail}.srt", "1\n")

        [track] = external_subtitles(str(media_root.path / "movies/Heat/heat.mkv"))
        assert (track["language"], track["label"]) == (language, label)

    def test_another_episodes_subtitles_are_not_picked_up(self, media_root):
        media_root.write("tv/Show/Show - 1.mkv")
        media_root.write_text("tv/Show/Show - 1.en.srt", "1\n")
        media_root.write_text("tv/Show/Show - 10.en.srt", "1\n")

        [track] = external_subtitles(str(media_root.path / "tv/Show/Show - 1.mkv"))
        assert track["path"].endswith("Show - 1.en.srt")

    @pytest.mark.parametrize("transfer", ["bt2020-10", "bt2020-12"])
    def test_wide_gamut_sdr_is_not_hdr(self, transfer):
        assert not ProbeResult(color_transfer=transfer).is_hdr

    def test_unrelated_files_in_the_folder_are_ignored(self, media_root):
        media_root.write("movies/Heat/heat.mkv")
        media_root.write_text("movies/Heat/other-movie.en.srt", "1\n")
        media_root.write_text("movies/Heat/heat-sample.nfo", "x")

        assert external_subtitles(str(media_root.path / "movies/Heat/heat.mkv")) == []


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


class TestPaths:
    def test_reported_path_is_rewritten_onto_the_media_root(self, media_root):
        """
        Sonarr says `/media/movies/x.mkv`; on this host the file is under the
        temporary root. That translation is the whole point of
        MEDIA_PATH_MAP.
        """
        assert translate_path("/media/movies/x.mkv") == str(
            media_root.path / "movies/x.mkv"
        )

    def test_unmapped_path_is_left_alone(self, media_root):
        assert translate_path("/elsewhere/x.mkv") == "/elsewhere/x.mkv"

    def test_longest_prefix_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MEDIA_ROOT", str(tmp_path))
        monkeypatch.setenv(
            "MEDIA_PATH_MAP", f"/media={tmp_path}/a;/media/anime={tmp_path}/b"
        )
        get_settings.cache_clear()
        assert translate_path("/media/anime/x.mkv") == f"{tmp_path}/b/x.mkv"
        assert translate_path("/media/tv/x.mkv") == f"{tmp_path}/a/tv/x.mkv"
        get_settings.cache_clear()

    def test_path_outside_the_media_root_is_refused(self, media_root):
        assert within_media_root("/etc/shadow") is False
        with pytest.raises(StreamError, match="outside MEDIA_ROOT"):
            resolve_media_path("/etc/shadow")

    def test_traversal_out_of_the_root_is_refused(self, media_root):
        """A `..` that climbs out is exactly what the jail is for."""
        assert within_media_root(f"{media_root.path}/../../etc/passwd") is False

    def test_symlink_pointing_out_of_the_root_is_refused(self, media_root):
        """
        A prefix check on the unresolved path would wave this through, which
        is why the comparison resolves first.
        """
        media_root.write("movies/real.mkv")
        link = media_root.path / "movies" / "escape.mkv"
        link.symlink_to("/etc/hostname")
        assert within_media_root(str(link)) is False

    def test_missing_file_is_refused_even_inside_the_root(self, media_root):
        with pytest.raises(StreamError, match="isn't readable"):
            resolve_media_path("/media/movies/not-there.mkv")


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


class TestSigning:
    def test_a_minted_signature_verifies(self):
        signature, expires_at = sign_for(7, 42, "file")
        verify(7, 42, "file", expires_at, signature)

    def test_another_users_signature_is_refused(self):
        """A signed URL is not transferable: the user is in the payload."""
        signature, expires_at = sign_for(7, 42, "file")
        with pytest.raises(SignatureError):
            verify(8, 42, "file", expires_at, signature)

    def test_a_signature_for_another_file_is_refused(self):
        signature, expires_at = sign_for(7, 42, "file")
        with pytest.raises(SignatureError):
            verify(7, 43, "file", expires_at, signature)

    def test_a_subtitle_signature_cannot_be_replayed_against_the_file(self):
        """
        The resource kind is signed too, so the cheap-to-obtain subtitle URL
        can't be turned into a URL for the media itself.
        """
        signature, expires_at = sign_for(7, 42, "subtitle")
        with pytest.raises(SignatureError):
            verify(7, 42, "file", expires_at, signature)

    def test_an_extended_expiry_is_refused(self):
        """The expiry is in the payload, so a client can't move it."""
        signature, expires_at = sign_for(7, 42, "file")
        with pytest.raises(SignatureError):
            verify(7, 42, "file", expires_at + 3600, signature)

    def test_a_lapsed_signature_is_refused(self):
        from app.services.stream import StreamGrant, sign

        past = int(time.time()) - 10
        grant = StreamGrant(user_id=7, file_id=42, resource="file", expires_at=past)
        with pytest.raises(SignatureError, match="expired"):
            verify(7, 42, "file", past, sign(grant))

    def test_an_empty_signature_is_refused(self):
        _, expires_at = sign_for(7, 42, "file")
        with pytest.raises(SignatureError):
            verify(7, 42, "file", expires_at, "")


# ---------------------------------------------------------------------------
# Byte ranges
# ---------------------------------------------------------------------------


class TestParseRange:
    def test_no_header_means_the_whole_file(self):
        assert parse_range(None, 1000) is None

    def test_open_ended_range_runs_to_the_end(self):
        """`bytes=0-` is what a browser opens a video with."""
        got = parse_range("bytes=0-", 1000)
        assert (got.start, got.end, got.length) == (0, 999, 1000)

    def test_closed_range(self):
        got = parse_range("bytes=100-199", 1000)
        assert (got.start, got.end, got.length) == (100, 199, 100)

    def test_suffix_range_is_the_last_n_bytes(self):
        got = parse_range("bytes=-500", 1000)
        assert (got.start, got.end) == (500, 999)

    def test_end_past_the_file_is_clamped(self):
        got = parse_range("bytes=900-5000", 1000)
        assert (got.start, got.end) == (900, 999)

    def test_start_past_the_file_is_unsatisfiable(self):
        with pytest.raises(ValueError):
            parse_range("bytes=2000-", 1000)

    def test_backwards_range_is_unsatisfiable(self):
        with pytest.raises(ValueError):
            parse_range("bytes=500-100", 1000)

    def test_multipart_range_falls_back_to_the_whole_file(self):
        """
        Legal HTTP that no video element has ever sent. Answering the whole
        file is a correct response rather than a shortcut.
        """
        assert parse_range("bytes=0-99,200-299", 1000) is None

    def test_a_unit_we_do_not_speak_is_ignored(self):
        assert parse_range("items=0-10", 1000) is None


# ---------------------------------------------------------------------------
# HLS planning
# ---------------------------------------------------------------------------


class TestSegmentPlan:
    def test_uniform_segments_with_a_remainder(self):
        assert segment_plan(20.0, 6) == [6.0, 6.0, 6.0, 2.0]

    def test_exact_multiple_has_no_remainder(self):
        assert segment_plan(18.0, 6) == [6.0, 6.0, 6.0]

    def test_a_sliver_is_folded_into_the_segment_before_it(self):
        """A 0.2-second segment is a file some players refuse outright."""
        assert segment_plan(18.2, 6) == pytest.approx([6.0, 6.0, 6.2])

    def test_a_file_shorter_than_one_segment_is_one_segment(self):
        assert segment_plan(4.0, 6) == [4.0]

    def test_no_duration_means_nothing_to_segment(self):
        assert segment_plan(None, 6) == []
        assert segment_plan(0, 6) == []

    def test_playlist_is_a_complete_vod_timeline(self):
        playlist = build_playlist([6.0, 6.0, 2.0], "/api/hls/1/720p/{index}.ts?sig=x")
        assert playlist.startswith("#EXTM3U")
        assert "#EXT-X-PLAYLIST-TYPE:VOD" in playlist
        # ENDLIST is what tells the player it may seek anywhere rather than
        # following this as a live stream.
        assert "#EXT-X-ENDLIST" in playlist
        assert "#EXT-X-TARGETDURATION:6" in playlist
        assert "/api/hls/1/720p/0.ts?sig=x" in playlist
        assert "/api/hls/1/720p/2.ts?sig=x" in playlist

    def test_playlist_segment_count_matches_the_plan(self):
        playlist = build_playlist(segment_plan(100.0, 6), "{index}.ts")
        assert playlist.count("#EXTINF") == len(segment_plan(100.0, 6))


class TestSegmentCommand:
    """
    The ffmpeg invocation for one segment.

    Asserting on flags rather than on output looks like testing the
    implementation, and mostly it is - but the flags interact in ways that are
    silently wrong rather than loudly broken, and one of them already shipped
    a bug this would have caught. These are the two that matter.
    """

    def command(
        self,
        index: int,
        quality: str = "original",
        codec: str = "hevc",
        transfer: str | None = None,
        tonemap: str = TONEMAP_SOFTWARE,
    ):
        row = MediaFile(
            id=FileId("movie", 1, 0, 0, 1),
            path="/media/movies/x.mkv",
            probe=ProbeResult(
                container="matroska,webm",
                video_codec=codec,
                color_transfer=transfer,
                duration_s=120.0,
            ),
        )
        service = HlsService()
        lengths = service.lengths(row)
        start = sum(lengths[:index])
        return service._command(
            row,
            Path(f"/tmp/{index}.ts"),
            quality,
            start,
            lengths[index],
            None,
            "libx264",
            tonemap,
        )

    def test_duration_is_not_measured_against_copied_timestamps(self):
        """
        `-copyts` together with `-t` is the bug: it keeps the input's own
        timestamps, so `-t 6` is read as "stop at timestamp 6" rather than
        "encode six seconds". Every segment but the first is already past
        that when decoding starts, so ffmpeg exits 0 having written nothing -
        and the player stalls on an empty segment.

        Segment 0 works either way, which is exactly why this needs a test at
        a non-zero offset.
        """
        command = self.command(5)
        assert "-copyts" not in command
        # The offset is still there: it is what puts the segment where the
        # playlist says it is.
        assert "-output_ts_offset" in command
        assert command[command.index("-output_ts_offset") + 1] == "30.000000"
        assert command[command.index("-t") + 1] == "6.000000"

    def test_a_later_segment_seeks_before_the_input(self):
        """
        `-ss` ahead of `-i` is the fast seek - ffmpeg jumps to the keyframe
        rather than decoding up to it. Behind `-i` it would decode the whole
        film to reach the last segment.
        """
        command = self.command(5)
        assert command.index("-ss") < command.index("-i")

    def test_a_browser_ready_codec_is_still_re_encoded(self):
        """
        A copy starts on the file's own keyframe, seconds before the segment
        does, and the player showed the wrong part of the film.
        """
        command = self.command(1, codec="h264")
        assert command[command.index("-c:v") + 1] == "libx264"

    @pytest.mark.parametrize(
        ("defaults", "asked", "played", "mode"),
        [
            # Firefox would play the first one if it got the file as it is.
            ((False, True), None, "0:2", PLAY_HLS),
            ((True, False), 1, "0:1", PLAY_DIRECT),
            ((True, False), 2, "0:2", PLAY_HLS),
            ((True, True), None, "0:1", PLAY_DIRECT),
            ((False, False), 1, "0:1", PLAY_DIRECT),
        ],
    )
    def test_the_default_audio_track_plays_until_another_is_chosen(
        self, defaults, asked, played, mode
    ):
        """And choosing the one already playing doesn't convert the film."""
        tracks = [
            {"index": index, "codec": "aac", "default": default}
            for index, default in enumerate(defaults, start=1)
        ]
        probe = ProbeResult(container="mp4", video_codec="h264", audio_tracks=tracks)
        file = MediaFile(FileId("movie", 1, 0, 0, 1), "/media/x.mp4", probe)
        assert choose_mode(file, "original", asked) == mode
        assert sum(track.default for track in _audio_tracks(probe)) == 1
        command = HlsService()._command(
            file, Path("/tmp/0.ts"), "original", 0, 6, asked, "libx264"
        )
        assert played in command

    def test_asking_for_a_preset_re_encodes_even_a_ready_codec(self):
        command = self.command(1, quality="720p", codec="h264")
        assert command[command.index("-c:v") + 1] == "libx264"
        assert "scale=-2:'min(720,ih)'" in command[command.index("-vf") + 1]

    def test_output_is_always_eight_bit_four_two_zero(self):
        """
        H.264 in a browser means 8-bit 4:2:0 and nothing else. Stated both in
        the filter chain and as an output format, because a hardware encoder
        picks its own format from the frames it is handed.
        """
        command = self.command(1)
        assert "format=yuv420p" in command[command.index("-vf") + 1]
        assert command[command.index("-pix_fmt") + 1] == "yuv420p"


class TestSegmentsMadeTogether:
    """Every request gets its own HlsService, so what they share is module-wide."""

    @pytest.fixture
    def ffmpeg(self, monkeypatch, tmp_path):
        """A fake that writes its output, counting how many run at once."""
        monkeypatch.setattr(get_settings(), "HLS_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(encoder_probe, "_encoder", "libx264")
        lock, seen = threading.Lock(), {"runs": 0, "now": 0, "most": 0}

        def run(command, **_):
            with lock:
                seen["runs"] += 1
                seen["now"] += 1
                seen["most"] = max(seen["most"], seen["now"])
            time.sleep(0.05)
            Path(command[-1]).write_bytes(b"segment")
            with lock:
                seen["now"] -= 1
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(subprocess, "run", run)
        return seen

    @staticmethod
    async def make(indexes):
        probe = ProbeResult(container="mp4", video_codec="h264", duration_s=600.0)
        file = MediaFile(FileId("movie", 1, 0, 0, 1), "/media/x.mp4", probe)
        await asyncio.gather(*(HlsService().segment(file, "720p", i, None) for i in indexes))

    async def test_one_segment_is_made_once(self, ffmpeg):
        await self.make([3] * 5)
        assert ffmpeg["runs"] == 1

    async def test_one_that_is_swept_as_it_is_asked_for_is_made_again(
        self, ffmpeg, monkeypatch
    ):
        await self.make([3])

        def swept(path):
            Path(path).unlink()
            raise FileNotFoundError(path)

        monkeypatch.setattr(os, "utime", swept)
        await self.make([3])
        assert ffmpeg["runs"] == 2

    async def test_only_a_few_are_made_at_once(self, ffmpeg):
        await self.make(range(24))
        assert ffmpeg["runs"] == 24
        assert 1 < ffmpeg["most"] <= 8


class TestHardwareFallback:
    """The card can stop working after the probes have said it works."""

    @pytest.fixture
    def ffmpeg(self, monkeypatch, tmp_path):
        """A fake with a lost graphics card: only all-software runs succeed."""
        monkeypatch.setattr(get_settings(), "HLS_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(encoder_probe, "_checked", True)
        monkeypatch.setattr(encoder_probe, "_encoder", "h264_nvenc")
        monkeypatch.setattr(tonemap_probe, "_mode", TONEMAP_OPENCL)
        runs = []

        def run(command, **_):
            runs.append(command)
            if "h264_nvenc" in command or "-init_hw_device" in command:
                return subprocess.CompletedProcess(command, 1, "", "no device")
            Path(command[-1]).write_bytes(b"segment")
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(subprocess, "run", run)
        return runs

    @staticmethod
    async def make(transfer=None):
        probe = ProbeResult(
            container="mp4",
            video_codec="hevc",
            color_transfer=transfer,
            duration_s=600.0,
        )
        file = MediaFile(FileId("movie", 1, 0, 0, 1), "/media/x.mp4", probe)
        return await HlsService().segment(file, "720p", 0, None)

    @pytest.mark.parametrize("transfer", [None, "smpte2084"])
    async def test_the_segment_is_made_in_software(self, ffmpeg, transfer):
        assert (await self.make(transfer)).read_bytes() == b"segment"
        assert len(ffmpeg) == 2
        assert "libx264" in ffmpeg[1]
        assert "tonemap_opencl" not in " ".join(ffmpeg[1])

    async def test_a_hang_is_retried_too(self, ffmpeg, monkeypatch):
        working = subprocess.run

        def hang(command, **kwargs):
            if "h264_nvenc" in command:
                raise subprocess.TimeoutExpired(command, 1)
            return working(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", hang)
        assert (await self.make()).read_bytes() == b"segment"

    async def test_a_software_failure_is_not_retried(self, ffmpeg, monkeypatch):
        monkeypatch.setattr(encoder_probe, "_encoder", "libx264")
        runs = []

        def fail(command, **_):
            runs.append(command)
            return subprocess.CompletedProcess(command, 1, "", "bad file")

        monkeypatch.setattr(subprocess, "run", fail)
        with pytest.raises(StreamError, match="bad file"):
            await self.make()
        assert len(runs) == 1


class TestSweep:
    def test_each_segment_goes_by_its_own_age(self, monkeypatch, tmp_path):
        """A film being watched must not keep what was watched an hour ago."""
        monkeypatch.setattr(get_settings(), "HLS_CACHE_DIR", str(tmp_path))
        hour_ago = time.time() - 3600

        def cached(name, modified):
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            os.utime(path, (modified, modified))
            return path

        watched = cached("movie-1-1/original/000000.ts", hour_ago)
        current = cached("movie-1-1/original/000009.ts", time.time())
        subtitles = cached("subtitles/movie-1-1-a.vtt", hour_ago)
        forgotten = cached("subtitles/movie-2-1-b.vtt", hour_ago - 86400)

        assert HlsService().sweep() == 2
        assert [p.exists() for p in (watched, current, subtitles, forgotten)] == [
            False, True, True, False,
        ]

    def test_nothing_cached_yet_is_fine(self, monkeypatch, tmp_path):
        monkeypatch.setattr(get_settings(), "HLS_CACHE_DIR", str(tmp_path / "none"))
        assert HlsService().sweep() == 0


class TestTurns:
    """One viewer can't fill the queue every viewer's conversions wait in."""

    class Player:
        def __init__(self, left=False):
            self.left = left

        async def is_disconnected(self):
            return self.left

    async def test_a_viewer_has_a_few_at_once_and_others_dont_wait(self):
        now = {1: 0, 2: 0}
        most = {1: 0, 2: 0}

        async def convert(user_id):
            async with in_turn(self.Player(), "convert", user_id):
                now[user_id] += 1
                most[user_id] = max(most[user_id], now[user_id])
                await asyncio.sleep(0.01)
                now[user_id] -= 1
                return time.monotonic()

        busy = [asyncio.create_task(convert(1)) for _ in range(30)]
        other = await convert(2)
        assert other < max(await asyncio.gather(*busy))
        assert most == {1: 3, 2: 1}

    async def test_nothing_is_made_for_a_player_that_left(self):
        with pytest.raises(HTTPException):
            async with in_turn(self.Player(left=True), "convert", 1):
                pytest.fail("made anyway")

    async def test_files_are_opened_a_few_at_a_time(self, monkeypatch):
        now = most = 0

        class Locator:
            async def movie_file(self, _):
                nonlocal now, most
                now += 1
                most = max(most, now)
                await asyncio.sleep(0.01)
                now -= 1
                raise StreamError("nothing here")

        service = StreamService(Locator())
        await asyncio.gather(
            *(service.play(("movie", i), None, None) for i in range(30)),
            return_exceptions=True,
        )
        assert most == 8


class TestToneMapping:
    """
    HDR has to be tone-mapped, not merely converted.

    Converting the pixel format alone leaves the PQ curve being read as
    Rec.709, which is what made a 4K HDR remux play back dull and washed out.
    """

    command = TestSegmentCommand.command

    def test_an_sdr_source_is_not_tone_mapped(self):
        """Tone mapping an SDR file would wash it out in the other direction."""
        chain = self.command(1, transfer="bt709")[
            self.command(1, transfer="bt709").index("-vf") + 1
        ]
        assert "tonemap" not in chain
        assert chain == "format=yuv420p"

    def test_pq_is_recognised_as_hdr_and_tone_mapped(self):
        command = self.command(1, transfer="smpte2084")
        chain = command[command.index("-vf") + 1]
        assert "tonemap=tonemap=hable" in chain
        # Linearise, map, then come back to Rec.709 - in that order, or the
        # hue shifts.
        assert chain.index("zscale=t=linear") < chain.index("tonemap=")
        assert chain.index("tonemap=") < chain.index("zscale=t=bt709")

    def test_hlg_is_also_hdr(self):
        command = self.command(1, transfer="arib-std-b67")
        assert "tonemap" in command[command.index("-vf") + 1]

    def test_the_gpu_path_uploads_and_downloads_the_frame(self):
        command = self.command(1, transfer="smpte2084", tonemap=TONEMAP_OPENCL)
        chain = command[command.index("-vf") + 1]
        assert "tonemap_opencl" in chain
        assert "hwupload" in chain and "hwdownload" in chain
        # The OpenCL device has to be opened before the input, or the filter
        # has nothing to run on.
        assert "-init_hw_device" in command
        assert command.index("-init_hw_device") < command.index("-i")

    def test_the_software_path_scales_before_tone_mapping(self):
        """Every pixel dropped first is a pixel the tone map need not touch."""
        command = self.command(1, quality="720p", transfer="smpte2084")
        chain = command[command.index("-vf") + 1]
        assert chain.index("scale=-2:") < chain.index("tonemap=")

    def test_the_gpu_path_scales_after_tone_mapping(self):
        """The GPU did the expensive part; scaling 8-bit after is cheaper."""
        command = self.command(
            1, quality="720p", transfer="smpte2084", tonemap=TONEMAP_OPENCL
        )
        chain = command[command.index("-vf") + 1]
        assert chain.index("tonemap_opencl") < chain.index("scale=-2:")

    def test_the_gpu_path_hands_nv12_straight_to_the_encoder(self):
        """
        The output format has to match what the chain ends on, or ffmpeg
        inserts a conversion of its own.

        This one was measured rather than reasoned about: appending
        `format=yuv420p` after the GPU tone map added a full-resolution
        software conversion of every frame and took a 4K segment from 2.6
        seconds to 6.3 - past real time, so playback couldn't keep up. nv12
        is the same 8-bit 4:2:0 data with its chroma interleaved, and it is
        NVENC's native input.
        """
        command = self.command(1, transfer="smpte2084", tonemap=TONEMAP_OPENCL)
        chain = command[command.index("-vf") + 1]
        assert chain.endswith("format=nv12")
        assert command[command.index("-pix_fmt") + 1] == "nv12"

    def test_the_software_path_ends_on_yuv420p(self):
        command = self.command(1, transfer="smpte2084")
        assert command[command.index("-vf") + 1].endswith("format=yuv420p")
        assert command[command.index("-pix_fmt") + 1] == "yuv420p"


# ---------------------------------------------------------------------------
# Subtitle conversion
# ---------------------------------------------------------------------------


class TestSubtitleConversion:
    def test_srt_becomes_vtt(self):
        srt = "1\n00:00:01,500 --> 00:00:04,000\nHello there.\n"
        vtt = srt_to_vtt(srt)
        assert vtt.startswith("WEBVTT\n")
        assert "00:00:01.500 --> 00:00:04.000" in vtt
        assert "Hello there." in vtt

    def test_commas_in_the_text_survive(self):
        """
        The timestamp comma becomes a dot; the ones in the dialogue must not.
        A blanket replace is the obvious wrong implementation.
        """
        srt = "1\n00:00:01,500 --> 00:00:04,000\nWell, hello, there.\n"
        assert "Well, hello, there." in srt_to_vtt(srt)

    def test_position_codes_come_off_but_real_braces_stay(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}Sign text {laughs}\n"
        assert "\nSign text {laughs}\n" in srt_to_vtt(srt)

    def test_a_line_of_only_codes_leaves_no_blank_line(self):
        """A blank line ends a WebVTT cue, so the text after it would be lost."""
        srt = "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}{\\i1}\nSign text\n"
        assert "00:00:02.000\nSign text\n" in srt_to_vtt(srt)

    def test_an_unclosed_code_does_not_swallow_the_next_cue(self):
        srt = (
            "1\n00:00:01,000 --> 00:00:02,000\n{\\an8 Sign\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nNext} line\n"
        )
        vtt = srt_to_vtt(srt)
        assert "{\\an8 Sign" in vtt
        assert "00:00:03.000 --> 00:00:04.000\nNext} line" in vtt

    def test_two_digit_milliseconds_are_padded(self):
        """Some tools write two digits, which a strict parser rejects."""
        assert "00:00:01.500 -->" in srt_to_vtt("1\n00:00:01,5 --> 00:00:04,00\nHi\n")

    def test_a_bom_is_stripped(self):
        """A BOM before WEBVTT makes the parser reject the whole file."""
        vtt = srt_to_vtt("﻿1\n00:00:01,000 --> 00:00:02,000\nHi\n")
        assert vtt.startswith("WEBVTT")

    def test_crlf_line_endings_are_normalised(self):
        vtt = srt_to_vtt("1\r\n00:00:01,000 --> 00:00:02,000\r\nHi\r\n")
        assert "\r" not in vtt

    def test_ass_keeps_the_words_and_drops_the_styling(self):
        ass = (
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.50,0:00:04.00,Default,,0,0,0,,{\\i1}Hello{\\i0} there\n"
        )
        vtt = ass_to_vtt(ass)
        assert "00:00:01.500 --> 00:00:04.000" in vtt
        assert "Hello there" in vtt
        assert "{" not in vtt

    def test_a_line_of_open_braces_is_read_quickly(self):
        started = time.perf_counter()
        ass_to_vtt("Dialogue: 0,0:00:01.50,0:00:04.00,Default,,0,0,0,," + "{" * 100_000)
        assert time.perf_counter() - started < 0.5

    def test_ass_line_breaks_become_real_ones(self):
        ass = (
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,First\\NSecond\n"
        )
        assert "First\nSecond" in ass_to_vtt(ass)

    def test_a_vtt_sidecar_missing_its_header_is_fixed(self):
        assert to_webvtt("00:00:01.000 --> 00:00:02.000\nHi\n", "vtt").startswith(
            "WEBVTT"
        )

    def test_a_proper_vtt_is_passed_through(self):
        source = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n"
        assert to_webvtt(source, "webvtt") == source


# ---------------------------------------------------------------------------
# Progress labels
# ---------------------------------------------------------------------------


class TestTimeLeftLabel:
    def test_minutes(self):
        assert time_left_label(position_s=600, duration_s=2040) == "24m left"

    def test_hours_and_minutes(self):
        assert time_left_label(position_s=0, duration_s=5400) == "1h 30m left"

    def test_whole_hours(self):
        assert time_left_label(position_s=0, duration_s=7200) == "2h left"

    def test_under_a_minute_still_reads_as_one(self):
        """A card saying "0m left" looks finished when it isn't."""
        assert time_left_label(position_s=1190, duration_s=1200) == "1m left"

    def test_nothing_left_has_no_label(self):
        assert time_left_label(position_s=1200, duration_s=1200) is None

    def test_unknown_duration_has_no_label(self):
        assert time_left_label(position_s=100, duration_s=None) is None


# ---------------------------------------------------------------------------
# POST /play
# ---------------------------------------------------------------------------


@pytest.fixture
async def movie_server(fake_sonarr, fake_radarr, media_root, fake_probe):
    """
    A server holding one film, with its file really on disk.

    Returns the probe helper so a test can adjust what ffprobe "found" - the
    difference between a direct play and a transcode is exactly that, and both
    paths want testing.
    """
    media_root.write("movies/The Matrix (1999)/The Matrix.mp4", size=4096)
    fake_radarr(
        library=[
            radarr_movie(
                7,
                603,
                "The Matrix",
                year=1999,
                file_path="/media/movies/The Matrix (1999)/The Matrix.mp4",
            )
        ]
    )
    fake_sonarr(library=[])
    fake_probe()
    return fake_probe


class TestPlayMovie:
    async def test_direct_play_for_a_browser_ready_file(
        self, client, user_headers, movie_server
    ):
        response = await client.post(
            "/api/play", json={"title_id": "movie-603"}, headers=user_headers
        )
        assert response.status_code == 200, response.text
        payload = response.json()

        assert payload["mode"] == PLAY_DIRECT
        assert payload["url"].startswith("/api/stream/")
        assert "sig=" in payload["url"] and "exp=" in payload["url"]
        assert payload["title"] == "The Matrix"
        assert payload["duration_s"] == pytest.approx(5175.2)
        assert payload["resume_position_s"] == 0.0

    async def test_a_film_is_never_an_episode(self, client, user_headers, movie_server):
        asked = {"title_id": "movie-603", "season": 1, "episode": 1}
        response = await client.post("/api/play", json=asked, headers=user_headers)
        payload = response.json()
        assert (payload["season"], payload["episode"]) == (None, None)

    async def test_hevc_file_gets_hls(self, client, user_headers, movie_server):
        movie_server(video_codec="hevc", container="matroska,webm")
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()

        assert payload["mode"] == PLAY_HLS
        assert "/index.m3u8" in payload["url"]

    async def test_asking_for_a_preset_always_converts(
        self, client, user_headers, movie_server
    ):
        """
        Choosing 720p is asking for a re-encode, however browser-ready the
        file is. That is what the quality menu means.
        """
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "movie-603", "quality": "720p"},
                headers=user_headers,
            )
        ).json()
        assert payload["mode"] == PLAY_HLS
        assert "/720p/index.m3u8" in payload["url"]

    async def test_quality_menu_says_what_happens_to_the_original(
        self, client, user_headers, movie_server
    ):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        original = payload["qualities"][0]
        assert original["id"] == "original"
        assert original["note"] == "Direct play"

    async def test_a_file_that_goes_through_ffmpeg_says_so(
        self, client, user_headers, movie_server
    ):
        movie_server(video_codec="h264", container="matroska,webm")
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        assert payload["qualities"][0]["note"] == "Converted"

    async def test_an_unknown_preset_falls_back_to_original(
        self, client, user_headers, movie_server
    ):
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "movie-603", "quality": "4320p"},
                headers=user_headers,
            )
        ).json()
        assert payload["quality"] == "original"

    async def test_subtitle_tracks_carry_their_own_signed_urls(
        self, client, user_headers, movie_server
    ):
        movie_server(
            subtitle_tracks=[
                {
                    "index": None,
                    "source": SUBTITLE_EXTERNAL,
                    "codec": "srt",
                    "path": "/x.srt",
                    "language": "en",
                    "title": None,
                    "forced": False,
                    "sdh": False,
                    "default": False,
                    "label": "English",
                }
            ]
        )
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()

        track = payload["subtitle_tracks"][0]
        assert track["id"] == 0
        assert track["label"] == "English"
        assert track["url"].startswith(f"/api/subtitles/{payload['file_id']}/0.vtt?")

    async def test_markers_are_passed_through(self, client, user_headers, movie_server):
        movie_server(intro_start_s=12.0, intro_end_s=102.0, credits_start_s=5000.0)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        assert payload["markers"] == {
            "intro_start_s": 12.0,
            "intro_end_s": 102.0,
            "credits_start_s": 5000.0,
        }

    async def test_a_film_radarr_has_no_file_for_is_a_conflict(
        self, client, user_headers, fake_sonarr, fake_radarr, media_root, fake_probe
    ):
        """
        409 rather than 404: the title exists and the request is well formed,
        the server just hasn't got the file. That is the difference between a
        broken link and "request this first".
        """
        fake_radarr(library=[radarr_movie(7, 603, "The Matrix", has_file=False)])
        fake_sonarr(library=[])

        response = await client.post(
            "/api/play", json={"title_id": "movie-603"}, headers=user_headers
        )
        assert response.status_code == 409

    async def test_a_file_that_has_gone_from_disk_is_a_conflict(
        self, client, user_headers, fake_sonarr, fake_radarr, media_root, fake_probe
    ):
        fake_radarr(
            library=[
                radarr_movie(
                    7, 603, "The Matrix", file_path="/media/movies/gone/missing.mp4"
                )
            ]
        )
        fake_sonarr(library=[])

        response = await client.post(
            "/api/play", json={"title_id": "movie-603"}, headers=user_headers
        )
        assert response.status_code == 409

    async def test_choosing_an_audio_track_uses_the_stream_that_can(
        self, client, user_headers, movie_server
    ):
        """This film plays directly, where the browser picks the track itself."""
        movie_server()
        response = await client.post(
            "/api/play",
            json={"title_id": "movie-603", "audio_track": 2},
            headers=user_headers,
        )
        payload = response.json()
        assert payload["mode"] == "hls"
        assert payload["url"].endswith("&audio=2")

    async def test_playback_needs_a_signed_in_user(self, client, movie_server):
        response = await client.post("/api/play", json={"title_id": "movie-603"})
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# GET /stream
# ---------------------------------------------------------------------------


class TestStreamRoute:
    async def start(self, client, user_headers):
        return (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()

    async def test_whole_file_advertises_range_support(
        self, client, user_headers, movie_server
    ):
        """
        Without Accept-Ranges a browser won't let anyone scrub: it has no
        reason to believe it can ask for the middle of the file.
        """
        payload = await self.start(client, user_headers)
        response = await client.get(payload["url"])
        assert response.status_code == 200
        assert response.headers["accept-ranges"] == "bytes"
        assert len(response.content) == 4096

    async def test_a_range_is_answered_with_206_and_those_bytes(
        self, client, user_headers, movie_server
    ):
        payload = await self.start(client, user_headers)
        response = await client.get(payload["url"], headers={"Range": "bytes=100-199"})

        assert response.status_code == 206
        assert response.headers["content-range"] == "bytes 100-199/4096"
        assert response.headers["content-length"] == "100"
        # The filler is byte i % 256, so the content is checkable exactly.
        assert response.content == bytes(i % 256 for i in range(100, 200))

    async def test_open_ended_range_runs_to_the_end(
        self, client, user_headers, movie_server
    ):
        payload = await self.start(client, user_headers)
        response = await client.get(payload["url"], headers={"Range": "bytes=4000-"})
        assert response.status_code == 206
        assert response.headers["content-range"] == "bytes 4000-4095/4096"
        assert len(response.content) == 96

    async def test_an_unsatisfiable_range_is_416(
        self, client, user_headers, movie_server
    ):
        payload = await self.start(client, user_headers)
        response = await client.get(payload["url"], headers={"Range": "bytes=99999-"})
        assert response.status_code == 416
        assert response.headers["content-range"] == "bytes */4096"

    async def test_no_signature_is_refused(self, client, user_headers, movie_server):
        payload = await self.start(client, user_headers)
        bare = payload["url"].split("?")[0]
        assert (await client.get(bare)).status_code == 422

    async def test_a_tampered_signature_is_refused(
        self, client, user_headers, movie_server
    ):
        payload = await self.start(client, user_headers)
        response = await client.get(payload["url"].replace("sig=", "sig=0"))
        assert response.status_code == 403

    async def test_another_users_id_in_the_url_is_refused(
        self, client, user_headers, movie_server
    ):
        """
        The user is in the signed payload, so swapping it invalidates the
        signature rather than granting somebody else's stream.
        """
        payload = await self.start(client, user_headers)
        import re

        response = await client.get(re.sub(r"u=\d+", "u=9999", payload["url"]))
        assert response.status_code == 403

    async def test_a_subtitle_url_cannot_stream_the_film(
        self, client, user_headers, movie_server
    ):
        movie_server(
            subtitle_tracks=[
                {
                    "index": None,
                    "source": SUBTITLE_EXTERNAL,
                    "codec": "srt",
                    "path": "/x.srt",
                    "language": "en",
                    "title": None,
                    "forced": False,
                    "sdh": False,
                    "default": False,
                    "label": "English",
                }
            ]
        )
        payload = await self.start(client, user_headers)
        subtitle_url = payload["subtitle_tracks"][0]["url"]
        query = subtitle_url.split("?")[1]

        response = await client.get(f"/api/stream/{payload['file_id']}?{query}")
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# HLS routes
# ---------------------------------------------------------------------------


class TestHlsRoutes:
    async def test_playlist_names_every_segment(
        self, client, user_headers, movie_server
    ):
        movie_server(video_codec="hevc", container="matroska,webm", duration_s=30.0)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()

        response = await client.get(payload["url"])
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
        assert response.text.count("#EXTINF") == 5
        assert "#EXT-X-ENDLIST" in response.text

    async def test_playlist_needs_a_valid_signature(
        self, client, user_headers, movie_server
    ):
        movie_server(video_codec="hevc", container="matroska,webm", duration_s=30.0)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        response = await client.get(payload["url"].replace("sig=", "sig=0"))
        assert response.status_code == 403

    async def test_a_file_with_no_duration_cannot_be_segmented(
        self, client, user_headers, movie_server
    ):
        movie_server(video_codec="hevc", container="matroska,webm", duration_s=None)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        assert (await client.get(payload["url"])).status_code == 409

    async def test_an_unknown_quality_is_a_404(
        self, client, user_headers, movie_server
    ):
        movie_server(video_codec="hevc", container="matroska,webm", duration_s=30.0)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        query = payload["url"].split("?")[1]
        response = await client.get(
            f"/api/hls/{payload['file_id']}/9000p/index.m3u8?{query}"
        )
        assert response.status_code == 404

    async def test_a_segment_past_the_end_is_a_404(
        self, client, user_headers, movie_server
    ):
        movie_server(video_codec="hevc", container="matroska,webm", duration_s=30.0)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        query = payload["url"].split("?")[1]
        response = await client.get(
            f"/api/hls/{payload['file_id']}/original/99.ts?{query}"
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Subtitle route
# ---------------------------------------------------------------------------


class TestSubtitleRoute:
    @pytest.fixture
    def with_sidecar(self, movie_server, media_root):
        """A film whose Bazarr sidecar is really on disk."""
        path = media_root.write_text(
            "movies/The Matrix (1999)/The Matrix.en.srt",
            "1\n00:00:01,500 --> 00:00:04,000\nWake up, Neo.\n",
        )
        movie_server(
            subtitle_tracks=[
                {
                    "index": None,
                    "source": SUBTITLE_EXTERNAL,
                    "codec": "srt",
                    "path": path,
                    "language": "en",
                    "title": None,
                    "forced": False,
                    "sdh": False,
                    "default": False,
                    "label": "English",
                }
            ]
        )
        return path

    async def test_a_sidecar_srt_is_served_as_webvtt(
        self, client, user_headers, with_sidecar
    ):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()

        response = await client.get(payload["subtitle_tracks"][0]["url"])
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/vtt")
        assert response.text.startswith("WEBVTT")
        assert "00:00:01.500 --> 00:00:04.000" in response.text
        assert "Wake up, Neo." in response.text

        # Bazarr replaces a bad sidecar with a better one of the same name.
        Path(with_sidecar).write_text(
            "1\n00:00:02,500 --> 00:00:04,000\nFollow the white rabbit.\n"
        )
        os.utime(with_sidecar, (1, 1))
        response = await client.get(payload["subtitle_tracks"][0]["url"])
        assert "Follow the white rabbit." in response.text

    async def test_a_track_that_does_not_exist_is_a_404(
        self, client, user_headers, with_sidecar
    ):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        query = payload["subtitle_tracks"][0]["url"].split("?")[1]
        response = await client.get(
            f"/api/subtitles/{payload['file_id']}/7.vtt?{query}"
        )
        assert response.status_code == 404

    async def test_subtitles_need_a_valid_signature(
        self, client, user_headers, with_sidecar
    ):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        url = payload["subtitle_tracks"][0]["url"]
        assert (await client.get(url.replace("sig=", "sig=0"))).status_code == 403

    async def test_slow_extractions_do_not_hold_up_video(
        self, client, user_headers, movie_server, monkeypatch, tmp_path
    ):
        movie_server(
            video_codec="hevc",
            container="matroska,webm",
            duration_s=30.0,
            subtitle_tracks=[
                {"index": 2, "source": SUBTITLE_EMBEDDED, "codec": "subrip", "label": "English"}
            ],
        )
        held, release = [], asyncio.Event()

        async def slow(self, file, track_index):
            held.append(track_index)
            await release.wait()
            return "WEBVTT\n"

        segment = tmp_path / "0.ts"
        segment.write_bytes(b"segment")

        async def made(self, *args):
            return segment

        monkeypatch.setattr(SubtitleService, "webvtt", slow)
        monkeypatch.setattr(HlsService, "segment", made)
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        url = payload["subtitle_tracks"][0]["url"]
        query = payload["url"].split("?")[1]

        picks = [asyncio.create_task(client.get(url)) for _ in range(3)]
        try:
            async with asyncio.timeout(5):
                while len(held) < 3:
                    await asyncio.sleep(0.01)
                response = await client.get(
                    f"/api/hls/{payload['file_id']}/original/0.ts?{query}"
                )
            assert response.status_code == 200
        finally:
            release.set()
            await asyncio.gather(*picks)

    async def test_extraction_does_not_wait_for_video(self, monkeypatch, tmp_path):
        monkeypatch.setattr(get_settings(), "HLS_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr("app.services.stream.converting", asyncio.Semaphore(0))
        monkeypatch.setattr(
            "app.services.subtitles.converting", asyncio.Semaphore(0), raising=False
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda command, **_: subprocess.CompletedProcess(command, 0, "WEBVTT\n", ""),
        )
        probe = ProbeResult(subtitle_tracks=[{"index": 2, "source": SUBTITLE_EMBEDDED}])
        file = MediaFile(FileId("movie", 1, 0, 0, 1), "/media/x.mkv", probe)
        async with asyncio.timeout(5):
            assert (await SubtitleService().webvtt(file, 0)).startswith("WEBVTT")


# ---------------------------------------------------------------------------
# Watch progress
# ---------------------------------------------------------------------------


class TestProgressRoute:
    async def file_id(self, client, user_headers):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        return payload["file_id"]

    async def test_progress_is_saved_and_reported_as_a_percentage(
        self, client, user_headers, movie_server
    ):
        file_id = await self.file_id(client, user_headers)
        response = await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 1000, "duration_s": 2000},
            headers=user_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["saved"] is True
        assert body["percent"] == 50
        assert body["completed"] is False

    async def test_too_early_to_remember_is_a_successful_no_op(
        self, client, user_headers, movie_server
    ):
        """
        Opening something and closing it is not watching it. Nothing is
        stored, and that is a success rather than an error.
        """
        file_id = await self.file_id(client, user_headers)
        response = await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 2, "duration_s": 2000},
            headers=user_headers,
        )
        assert response.status_code == 200
        assert response.json()["saved"] is False

    async def test_something_the_server_has_not_got_is_not_found(
        self, client, user_headers, movie_server
    ):
        response = await client.put(
            "/api/me/progress",
            json={"file_id": "movie-999-1", "position_s": 1000, "duration_s": 2000},
            headers=user_headers,
        )
        assert response.status_code == 404

    async def test_past_ninety_percent_counts_as_watched(
        self, client, user_headers, movie_server
    ):
        file_id = await self.file_id(client, user_headers)
        body = (
            await client.put(
                "/api/me/progress",
                json={"file_id": file_id, "position_s": 1900, "duration_s": 2000},
                headers=user_headers,
            )
        ).json()
        assert body["completed"] is True

    async def test_completed_is_sticky(self, client, user_headers, movie_server):
        """
        Reopening a film you finished and quitting after a minute should not
        put it back in Continue watching.
        """
        file_id = await self.file_id(client, user_headers)
        await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 1900, "duration_s": 2000},
            headers=user_headers,
        )
        body = (
            await client.put(
                "/api/me/progress",
                json={"file_id": file_id, "position_s": 60, "duration_s": 2000},
                headers=user_headers,
            )
        ).json()
        assert body["completed"] is True
        assert body["position_s"] == 60

    async def test_watching_it_again_starts_tracking_again(
        self, client, user_headers, movie_server
    ):
        """
        "Watch again" has to record progress.

        `completed` used to be permanently sticky, so a film you finished kept
        its mark forever: pressing Watch again played it while recording
        nothing, and it could never come back to Continue watching however
        much of it you watched.
        """
        file_id = await self.file_id(client, user_headers)
        await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 1950, "duration_s": 2000},
            headers=user_headers,
        )

        # Watching it again, properly - well past the glance threshold.
        body = (
            await client.put(
                "/api/me/progress",
                json={"file_id": file_id, "position_s": 600, "duration_s": 2000},
                headers=user_headers,
            )
        ).json()
        assert body["completed"] is False

        home = (await client.get("/api/home", headers=user_headers)).json()
        row = next(r for r in home["rows"] if r["id"] == "continue")
        assert [i["title"] for i in row["items"]] == ["The Matrix"]

    async def test_a_glance_at_something_finished_does_not_revive_it(
        self, client, user_headers, movie_server
    ):
        """
        The other half of the rule. Reopening a film you finished to show
        somebody a scene, then closing it, should leave it finished.
        """
        file_id = await self.file_id(client, user_headers)
        await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 1950, "duration_s": 2000},
            headers=user_headers,
        )
        body = (
            await client.put(
                "/api/me/progress",
                json={"file_id": file_id, "position_s": 30, "duration_s": 2000},
                headers=user_headers,
            )
        ).json()
        assert body["completed"] is True

        home = (await client.get("/api/home", headers=user_headers)).json()
        assert next(r for r in home["rows"] if r["id"] == "continue")["items"] == []

    async def test_a_finished_film_resumes_from_the_start(
        self, client, user_headers, movie_server
    ):
        """
        Pressing Play on something you watched means watching it again, not
        seeing the last ninety seconds of it.
        """
        file_id = await self.file_id(client, user_headers)
        await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 1900, "duration_s": 2000},
            headers=user_headers,
        )
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        assert payload["resume_position_s"] == 0.0

    async def test_an_unfinished_film_resumes_where_it_stopped(
        self, client, user_headers, movie_server
    ):
        file_id = await self.file_id(client, user_headers)
        await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 812, "duration_s": 5175},
            headers=user_headers,
        )
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        assert payload["resume_position_s"] == pytest.approx(812)

    async def test_start_over_forgets_the_position(
        self, client, user_headers, movie_server
    ):
        file_id = await self.file_id(client, user_headers)
        await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": 812, "duration_s": 5175},
            headers=user_headers,
        )
        assert (
            await client.delete(f"/api/me/progress/{file_id}", headers=user_headers)
        ).status_code == 204

        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        assert payload["resume_position_s"] == 0.0

    async def test_progress_against_a_malformed_file_id_is_refused(
        self, client, user_headers, movie_server
    ):
        response = await client.put(
            "/api/me/progress",
            json={"file_id": "movie-603", "position_s": 100},
            headers=user_headers,
        )
        assert response.status_code == 422

    async def test_a_negative_position_is_rejected(
        self, client, user_headers, movie_server
    ):
        file_id = await self.file_id(client, user_headers)
        response = await client.put(
            "/api/me/progress",
            json={"file_id": file_id, "position_s": -5},
            headers=user_headers,
        )
        assert response.status_code == 422

    async def test_progress_needs_a_signed_in_user(self, client, movie_server):
        response = await client.put(
            "/api/me/progress", json={"file_id": "movie-603-70", "position_s": 100}
        )
        assert response.status_code == 401


class TestProgressIsolation:
    async def test_one_viewers_progress_is_not_anothers(
        self, client, user_headers, make_user, auth_headers, movie_server
    ):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 812, "duration_s": 5175},
            headers=user_headers,
        )

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")
        theirs = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=other
            )
        ).json()
        assert theirs["resume_position_s"] == 0.0


# ---------------------------------------------------------------------------
# Continue watching
# ---------------------------------------------------------------------------


class TestContinueWatching:
    async def test_a_partly_watched_film_appears_with_its_progress(
        self, client, user_headers, movie_server
    ):
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 1000, "duration_s": 2000},
            headers=user_headers,
        )

        home = (await client.get("/api/home", headers=user_headers)).json()
        row = next(r for r in home["rows"] if r["id"] == "continue")
        assert row["still"] is True
        assert [i["title"] for i in row["items"]] == ["The Matrix"]
        assert row["items"][0]["progress"]["percent"] == 50
        assert row["items"][0]["progress"]["time_left_label"] == "17m left"

    async def test_a_finished_film_leaves_the_row(
        self, client, user_headers, movie_server
    ):
        """There is nothing to continue."""
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 1950, "duration_s": 2000},
            headers=user_headers,
        )

        home = (await client.get("/api/home", headers=user_headers)).json()
        row = next(r for r in home["rows"] if r["id"] == "continue")
        assert row["items"] == []

    async def test_progress_rides_along_on_every_card_of_that_title(
        self, client, user_headers, movie_server
    ):
        """
        `progress` is per-user card state like `in_my_list`, so the same title
        in a different row carries it too - which is what draws the bar on a
        poster card.
        """
        payload = (
            await client.post(
                "/api/play", json={"title_id": "movie-603"}, headers=user_headers
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 1000, "duration_s": 2000},
            headers=user_headers,
        )

        home = (await client.get("/api/home", headers=user_headers)).json()
        new_row = next(r for r in home["rows"] if r["id"] == "new")
        matrix = next(i for i in new_row["items"] if i["title"] == "The Matrix")
        assert matrix["progress"]["percent"] == 50

    async def test_nothing_watched_means_an_empty_row(
        self, client, user_headers, movie_server
    ):
        home = (await client.get("/api/home", headers=user_headers)).json()
        row = next(r for r in home["rows"] if r["id"] == "continue")
        assert row["items"] == []


# ---------------------------------------------------------------------------
# Series: episodes and the next-episode card
# ---------------------------------------------------------------------------


@pytest.fixture
async def show_server(fake_sonarr, fake_radarr, media_root, fake_probe):
    """
    A server holding the first two episodes of a show, both on disk.

    Episode 3 is deliberately missing: that is what the blocked next-episode
    card exists for.
    """
    for number in (1, 2):
        media_root.write(f"tvshows/Show/Season 1/S01E{number:02d}.mkv", size=2048)

    fake_sonarr(
        library=[sonarr_series(12, 81189, "Breaking Bad", have=2, total=3)],
        episodes=[
            sonarr_episode(
                1, file_path="/media/tvshows/Show/Season 1/S01E01.mkv"
            ),
            sonarr_episode(
                2, file_path="/media/tvshows/Show/Season 1/S01E02.mkv"
            ),
            sonarr_episode(3, has_file=False),
        ],
    )
    fake_radarr(library=[])
    fake_probe(duration_s=2820.0)
    return fake_probe


class TestPlayEpisode:
    async def test_an_episode_plays_and_names_itself(
        self, client, user_headers, show_server
    ):
        response = await client.post(
            "/api/play",
            json={"title_id": "tv-81189", "season": 1, "episode": 1},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["season"] == 1
        assert payload["episode"] == 1
        assert payload["duration_s"] == pytest.approx(2820.0)

    async def test_a_series_without_an_episode_plays_where_the_viewer_is(
        self, client, user_headers, show_server
    ):
        async def play():
            response = await client.post(
                "/api/play", json={"title_id": "tv-81189"}, headers=user_headers
            )
            assert response.status_code == 200, response.text
            return response.json()

        async def watch_to(position):
            body = {"file_id": payload["file_id"], "position_s": position, "duration_s": 2820}
            await client.put("/api/me/progress", json=body, headers=user_headers)

        payload = await play()
        assert payload["episode"] == 1
        await watch_to(1410)
        assert (await play())["episode"] == 1
        await watch_to(2700)
        payload = await play()
        assert payload["episode"] == 2
        # Episode 3 isn't here, so the last one watched plays again.
        await watch_to(2700)
        assert (await play())["episode"] == 2

    async def test_a_series_starts_at_the_first_episode_on_the_server(
        self, client, user_headers, fake_sonarr, fake_radarr, media_root, fake_probe
    ):
        """Neither a special nor an episode that isn't here."""
        media_root.write("tvshows/Show/S03E02.mkv", size=2048)
        here = "/media/tvshows/Show/S03E02.mkv"
        fake_sonarr(
            library=[sonarr_series(12, 81189, "Show", have=2, total=4)],
            episodes=[
                sonarr_episode(1, season=0, file_path=here),
                sonarr_episode(1, season=1, has_file=False),
                sonarr_episode(2, season=3, file_path=here),
            ],
        )
        fake_radarr(library=[])
        fake_probe()
        payload = (
            await client.post(
                "/api/play", json={"title_id": "tv-81189"}, headers=user_headers
            )
        ).json()
        assert (payload["season"], payload["episode"]) == (3, 2)

    async def test_a_series_plays_while_another_episode_downloads(
        self, client, user_headers, fake_sonarr, fake_radarr, media_root, fake_probe
    ):
        media_root.write("tvshows/Show/S01E02.mkv", size=2048)
        fake_sonarr(
            library=[sonarr_series(12, 81189, "Show", have=1, total=2)],
            episodes=[
                sonarr_episode(1, has_file=False),
                sonarr_episode(2, file_path="/media/tvshows/Show/S01E02.mkv"),
            ],
            queue=[
                {
                    "seriesId": 12,
                    "episodeId": 1001,
                    "status": "downloading",
                    "size": 100,
                    "sizeleft": 40,
                }
            ],
        )
        fake_radarr(library=[])
        fake_probe()
        response = await client.post(
            "/api/play", json={"title_id": "tv-81189"}, headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["episode"] == 2

    async def test_an_episode_sonarr_has_no_file_for_is_a_conflict(
        self, client, user_headers, show_server
    ):
        response = await client.post(
            "/api/play",
            json={"title_id": "tv-81189", "season": 1, "episode": 3},
            headers=user_headers,
        )
        assert response.status_code == 409

    async def test_the_next_episode_is_offered_when_it_is_on_disk(
        self, client, user_headers, show_server
    ):
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "tv-81189", "season": 1, "episode": 1},
                headers=user_headers,
            )
        ).json()

        upcoming = payload["next_episode"]
        assert upcoming["season"] == 1
        assert upcoming["number"] == 2
        assert upcoming["playable"] is True

    async def test_a_missing_next_episode_is_still_reported_but_not_playable(
        self, client, user_headers, show_server
    ):
        """
        The end card has something to say either way: a countdown when it is
        ready, the reason when it isn't. Silence is not useful.
        """
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "tv-81189", "season": 1, "episode": 2},
                headers=user_headers,
            )
        ).json()

        upcoming = payload["next_episode"]
        assert upcoming["number"] == 3
        assert upcoming["playable"] is False
        assert upcoming["status"] == "missing"

    async def test_episode_rows_carry_this_viewers_watch_state(
        self, client, user_headers, show_server
    ):
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "tv-81189", "season": 1, "episode": 1},
                headers=user_headers,
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 1410, "duration_s": 2820},
            headers=user_headers,
        )

        season = (
            await client.get(
                "/api/titles/tv-81189/seasons/1", headers=user_headers
            )
        ).json()
        first = next(e for e in season["episodes"] if e["number"] == 1)
        second = next(e for e in season["episodes"] if e["number"] == 2)

        assert first["watch_percent"] == 50
        assert first["watched"] is False
        assert first["time_left_label"] == "24m left"
        assert second["watch_percent"] is None


class TestNextEpisodeOrdering:
    EPISODES = resolve_series(
        SonarrClient._to_series_result(sonarr_series(12, 81189, "Breaking Bad"), None),
        [
            sonarr_episode(1, season=0),
            sonarr_episode(1),
            sonarr_episode(2),
            sonarr_episode(1, season=2),
        ],
    ).episodes

    @pytest.mark.parametrize(
        "season,number,expected",
        [
            (1, 1, (1, 2)),
            # The last of a season leads into the first of the next.
            (1, 2, (2, 1)),
            (2, 1, None),
            # Never a special, though season 0 sorts first.
            (0, 1, (1, 1)),
        ],
    )
    def test_what_comes_next(self, season, number, expected):
        upcoming = next_episode(self.EPISODES, season, number)
        assert (upcoming and (upcoming.season, upcoming.number)) == expected


class TestContinueWatchingForSeries:
    async def test_a_finished_episode_advances_the_show_to_the_next_one(
        self, client, user_headers, show_server
    ):
        """
        The whole point of the row for a series: having finished S1E1, the
        card is about S1E2 and shows "Up next" rather than a progress bar.
        """
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "tv-81189", "season": 1, "episode": 1},
                headers=user_headers,
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 2700, "duration_s": 2820},
            headers=user_headers,
        )

        home = (await client.get("/api/home", headers=user_headers)).json()
        row = next(r for r in home["rows"] if r["id"] == "continue")
        assert len(row["items"]) == 1

        progress = row["items"][0]["progress"]
        assert progress["up_next"] is True
        assert progress["episode_label"] == "S1 · E2"
        assert progress["percent"] == 0
        assert progress["time_left_label"] is None

    async def test_a_part_watched_episode_shows_its_own_progress(
        self, client, user_headers, show_server
    ):
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "tv-81189", "season": 1, "episode": 1},
                headers=user_headers,
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 1410, "duration_s": 2820},
            headers=user_headers,
        )

        home = (await client.get("/api/home", headers=user_headers)).json()
        row = next(r for r in home["rows"] if r["id"] == "continue")
        progress = row["items"][0]["progress"]
        assert progress["up_next"] is False
        assert progress["episode_label"] == "S1 · E1"
        assert progress["percent"] == 50

    async def test_the_category_page_narrows_to_its_own_kind(
        self, client, user_headers, show_server
    ):
        payload = (
            await client.post(
                "/api/play",
                json={"title_id": "tv-81189", "season": 1, "episode": 1},
                headers=user_headers,
            )
        ).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": payload["file_id"], "position_s": 1410, "duration_s": 2820},
            headers=user_headers,
        )

        shows = (
            await client.get("/api/browse/show/featured", headers=user_headers)
        ).json()
        assert len(
            next(r for r in shows["rows"] if r["id"] == "show-continue")["items"]
        ) == 1

        movies = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        assert (
            next(r for r in movies["rows"] if r["id"] == "movie-continue")["items"] == []
        )


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------


class TestPreferences:
    async def test_a_new_account_has_no_preferences(self, client, user_headers):
        body = (await client.get("/api/me/preferences", headers=user_headers)).json()
        assert body == {
            "audio_lang": None,
            "subtitle_lang": None,
            "subtitle_size": None,
            "subtitle_bg": None,
            "autoplay_next": None,
        }

    async def test_preferences_round_trip(self, client, user_headers):
        await client.put(
            "/api/me/preferences",
            json={"subtitle_size": "L", "subtitle_bg": True},
            headers=user_headers,
        )
        body = (await client.get("/api/me/preferences", headers=user_headers)).json()
        assert body["subtitle_size"] == "L"
        assert body["subtitle_bg"] is True

    async def test_a_partial_update_leaves_the_rest_alone(self, client, user_headers):
        """
        The player saves the caption size the moment it changes. That write
        must not clear the audio language chosen an hour ago.
        """
        await client.put(
            "/api/me/preferences",
            json={"audio_lang": "ja", "subtitle_lang": "en"},
            headers=user_headers,
        )
        await client.put(
            "/api/me/preferences", json={"subtitle_size": "S"}, headers=user_headers
        )

        body = (await client.get("/api/me/preferences", headers=user_headers)).json()
        assert body["audio_lang"] == "ja"
        assert body["subtitle_lang"] == "en"
        assert body["subtitle_size"] == "S"

    async def test_an_explicit_null_clears_one_field(self, client, user_headers):
        """
        "Off" and "didn't mention it" are different, which is why the update
        reads which fields were actually sent.
        """
        await client.put(
            "/api/me/preferences", json={"audio_lang": "ja"}, headers=user_headers
        )
        await client.put(
            "/api/me/preferences", json={"audio_lang": None}, headers=user_headers
        )
        body = (await client.get("/api/me/preferences", headers=user_headers)).json()
        assert body["audio_lang"] is None

    @pytest.mark.parametrize(
        "audio,subtitles,playing,shown",
        [
            (None, None, [1], [0]),
            ("ja", "en", [2], [2]),
            ("ja", None, [2], [0]),
            # Nothing in that language, so the file's own defaults.
            ("fr", "fr", [1], [0]),
        ],
    )
    async def test_a_play_opens_in_the_preferred_languages(
        self, client, user_headers, show_server, audio, subtitles, playing, shown
    ):
        show_server(
            audio_tracks=[
                {"index": 1, "codec": "aac", "language": "en", "default": True},
                {"index": 2, "codec": "aac", "language": "ja"},
            ],
            subtitle_tracks=[
                {"language": "es", "default": True},
                {"language": "en", "forced": True},
                {"language": "en"},
            ],
        )
        await client.put(
            "/api/me/preferences",
            json={"audio_lang": audio, "subtitle_lang": subtitles},
            headers=user_headers,
        )
        payload = (
            await client.post(
                "/api/play", json={"title_id": "tv-81189"}, headers=user_headers
            )
        ).json()
        assert [t["index"] for t in payload["audio_tracks"] if t["default"]] == playing
        assert [t["id"] for t in payload["subtitle_tracks"] if t["default"]] == shown
        assert ("&audio=2" in payload["url"]) == (audio == "ja")

    async def test_preferences_are_per_user(
        self, client, user_headers, make_user, auth_headers
    ):
        await client.put(
            "/api/me/preferences", json={"subtitle_size": "L"}, headers=user_headers
        )
        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        body = (await client.get("/api/me/preferences", headers=other)).json()
        assert body["subtitle_size"] is None

    async def test_preferences_need_a_signed_in_user(self, client):
        assert (await client.get("/api/me/preferences")).status_code == 401


# ---------------------------------------------------------------------------
# Finding a file again by its id
# ---------------------------------------------------------------------------


class TestFileId:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("movie-603-70", FileId("movie", 603, 0, 0, 70)),
            ("tv-81189-1-2-55", FileId("tv", 81189, 1, 2, 55)),
        ],
    )
    def test_round_trip(self, text, expected):
        assert FileId.parse(text) == expected
        assert str(expected) == text

    @pytest.mark.parametrize(
        "text",
        ["", "1", "movie-603", "movie-603-1-2-70", "tv-81189-70", "movie-603-../x", "movie-603-70\n"],
    )
    def test_anything_else_is_refused(self, text):
        with pytest.raises(StreamError):
            FileId.parse(text)

    async def play(self, client, user_headers) -> dict:
        response = await client.post(
            "/api/play", json={"title_id": "movie-603"}, headers=user_headers
        )
        return response.json()

    async def test_a_stream_url_survives_a_restart(
        self, client, user_headers, movie_server
    ):
        """Nothing about an open file is stored, so it has to be found again."""
        payload = await self.play(client, user_headers)
        open_files.clear()
        response = await client.get(payload["url"], headers={"Range": "bytes=0-9"})
        assert response.status_code == 206

    async def test_a_slow_file_holds_up_only_itself(self, monkeypatch):
        opened, release = [], asyncio.Event()

        async def slow_first(self, namespace, external_id, season, episode):
            opened.append(external_id)
            if external_id == 1:
                await release.wait()
            file = MediaFile(
                FileId(namespace, external_id, season, episode, 7), __file__, ProbeResult()
            )
            open_files[str(file.id)] = file
            return file

        monkeypatch.setattr(StreamService, "_open", slow_first)
        slow = [asyncio.create_task(StreamService().file("movie-1-7")) for _ in range(3)]
        await asyncio.sleep(0)
        async with asyncio.timeout(5):
            await StreamService().file("movie-2-7")
            release.set()
            await asyncio.gather(*slow)
        assert opened == [1, 2]

    async def test_an_old_url_never_serves_the_replacement(
        self, client, user_headers, movie_server, mock_requests
    ):
        payload = await self.play(client, user_headers)
        open_files.clear()
        mock_requests.replace(
            "GET",
            f"{RADARR_URL}/movie",
            json=[
                radarr_movie(
                    7, 603, "The Matrix", file_id=71,
                    file_path="/media/movies/The Matrix (1999)/The Matrix.mp4",
                )
            ],
        )
        response = await client.get(payload["url"])
        assert response.status_code == 404
        assert "replaced" in response.json()["detail"]

    async def test_progress_survives_the_file_being_replaced(
        self, client, user_headers, movie_server, media_root, mock_requests
    ):
        """An upgrade is a new file and the same film."""
        play = {"json": {"title_id": "movie-603"}, "headers": user_headers}
        first = (await client.post("/api/play", **play)).json()
        await client.put(
            "/api/me/progress",
            json={"file_id": first["file_id"], "position_s": 900, "duration_s": 5175},
            headers=user_headers,
        )

        media_root.write("movies/The Matrix (1999)/better.mp4", size=4096)
        mock_requests.replace(
            "GET",
            f"{RADARR_URL}/movie",
            json=[
                radarr_movie(
                    7, 603, "The Matrix", file_id=71,
                    file_path="/media/movies/The Matrix (1999)/better.mp4",
                )
            ],
        )
        second = (await client.post("/api/play", **play)).json()
        assert second["file_id"] != first["file_id"]
        assert second["resume_position_s"] == 900
