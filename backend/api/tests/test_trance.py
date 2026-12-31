import io
import zipfile
from contextlib import contextmanager
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from api.clients import ServiceError
from api.models import AudioJob, TranceTrack
from api.serializers import TranceTrackSerializer

SONG = {"version": 1, "channels": {"kick": {}}, "sections": [{"id": 1, "name": "Intro", "bars": 8, "cells": {}}]}


class TranceTrackTests(TestCase):
    url = "/api/trance-tracks/"

    def post(self, **body):
        return self.client.post(self.url, body, content_type="application/json")

    def test_save_open_update_delete(self):
        created = self.post(name="Goa 1", song=SONG)
        self.assertEqual(created.status_code, 201)
        one = f"{self.url}{created.json()['id']}/"
        self.assertEqual(self.client.get(one).json()["song"], SONG)

        changed = {**SONG, "bpm": 144}
        resp = self.client.put(one, {"name": "Goa 2", "song": changed}, content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        track = TranceTrack.objects.get()
        self.assertEqual((track.name, track.song["bpm"]), ("Goa 2", 144))

        self.assertEqual(self.client.delete(one).status_code, 204)
        self.assertFalse(TranceTrack.objects.exists())

    def test_list_is_newest_first_and_without_songs(self):
        first = self.post(name="a", song=SONG).json()["id"]
        self.post(name="b", song=SONG)
        self.client.put(f"{self.url}{first}/", {"name": "a", "song": SONG}, content_type="application/json")
        items = self.client.get(self.url).json()
        self.assertEqual([i["name"] for i in items], ["a", "b"])
        self.assertNotIn("song", items[0])

    def test_refuses_what_is_not_a_song(self):
        for song in ([], "x", {}, {"channels": [], "sections": []}, {"channels": {}, "sections": {}}):
            self.assertEqual(self.post(name="x", song=song).status_code, 400, song)
        self.assertEqual(self.post(name="x", song={**SONG, "junk": "x" * TranceTrackSerializer.MAX_SONG_BYTES}).status_code, 400)
        self.assertEqual(self.post(name="", song=SONG).status_code, 400)

    def test_vocals_fit_in(self):
        recordings = {f"take{i}": "A" * 1_200_000 for i in range(12)}  # six of 10 s, and all of them with an AI voice
        self.assertEqual(self.post(name="x", song={**SONG, "audio": recordings}).status_code, 201)


class TranceVoiceTests(TestCase):
    def convert(self, voice):
        return self.client.post("/api/trance-voice/", {"source": SimpleUploadedFile("vocal.wav", b"RIFF"), "voice": voice})

    def test_returns_the_converted_voice_and_stores_nothing(self):
        sent = {}

        @contextmanager
        def service(source, voice):
            sent.update(source=source.read(), name=voice.name, voice=voice.read())
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("converted.flac", b"new voice")
            yield {"model": "test"}, zipfile.ZipFile(buffer)

        with mock.patch("api.views.clients.convert_voice", service):
            for voice in ("kerstin", "thorsten"):
                resp = self.convert(voice)
                self.assertEqual((resp.status_code, resp["Content-Type"], resp.content), (200, "audio/flac", b"new voice"))
                self.assertEqual((sent["source"], sent["name"], sent["voice"][:4]), (b"RIFF", f"{voice}.flac", b"fLaC"))
        self.assertFalse(AudioJob.objects.exists())

    def test_unknown_voice_and_missing_service(self):
        for voice in ("", "../kerstin", "woman"):
            self.assertEqual(self.convert(voice).status_code, 400)
        with mock.patch("api.views.clients.convert_voice", side_effect=ServiceError("voice", 503, "not running")):
            resp = self.convert("kerstin")
        self.assertEqual((resp.status_code, resp.json()["detail"]), (503, "voice: not running"))
