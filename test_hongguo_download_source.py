import json
import io
import subprocess
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import hongguo_download_source as source


SID = "7704985117638265918"
IDS = ["7704985125125098520", "7704985124688907288"]


def page(**changes):
    detail = dict(series_id=SID, series_name="大道为巅，万鬼听令！", episode_cnt=2,
                  accessible_episode_cnt=1, vid_list=IDS)
    detail.update(changes)
    data = {"loaderData": {"player_(series_id)/page": {"isSuccess": True, "seriesDetail": detail}}}
    return "<script>window._ROUTER_DATA = " + json.dumps(data) + ";</script>"


class SourceTests(TestCase):
    def test_source_description_cover_tags_and_known_credits_are_preserved(self):
        series = source.parse_series_page(page(
            series_cover="https://p3-novel.byteimg.com/novel-pic/cover~tplv-shrink:640:0.image",
            series_intro="身负血咒的少年宁远。\n伙伴云舒随行。",
            tags=["玄幻", "异界", "玄幻"], first_visible_time="1794240241",
            record_number="（番茄）微短剧备字（2026）第299743号", episode_right_text="全2集",
            series_episode_info={"episode_total_cnt": 2, "series_status": 1},
            celebrities=[{"nickname": "李柯以", "sub_title": "饰 容遇", "celebrity_id": "7429227723668591897", "is_label": False}]), SID)
        self.assertTrue(series.cover_url.startswith("https://p3-novel.byteimg.com/"))
        self.assertEqual(series.description, "身负血咒的少年宁远。\n伙伴云舒随行。")
        self.assertEqual(series.tags, ["玄幻", "异界"])
        self.assertEqual(series.metadata["first_visible_time"], 1794240241)
        self.assertEqual(series.metadata["record_number"], "（番茄）微短剧备字（2026）第299743号")
        self.assertEqual(series.metadata["celebrities"], [{"name": "李柯以", "credit": "饰 容遇", "role": "容遇", "id": "7429227723668591897"}])
        self.assertEqual(series.metadata["episode_total_count"], 2)

    def test_optional_invalid_metadata_never_becomes_fabricated_credit(self):
        series = source.parse_series_page(page(series_cover="https://127.0.0.1/cover.jpg",
            series_intro={"text": "Not the known shape"}, tags=[None, 42], first_visible_time=True,
            record_number={}, celebrities=[{"name": "Not a nickname"}, {"nickname": "主演", "is_label": True}]), SID)
        self.assertEqual((series.cover_url, series.description, series.tags, series.metadata), ("", "", [], {}))
        first = source.Series(SID, "电影", 2, [], "https://hongguoduanju.com/")
        second = source.Series(SID, "电影", 2, [], "https://hongguoduanju.com/")
        first.tags.append("玄幻")
        first.metadata["record_number"] = "record"
        self.assertEqual(second.tags, [])
        self.assertEqual(second.metadata, {})

    def test_catalogue_is_complete_and_independent_of_public_preview_count(self):
        series = source.parse_series_page(page(), SID)
        self.assertEqual([item.video_id for item in series.episodes], IDS)
        self.assertEqual(series.episode_count, 2)
        self.assertTrue(all(item.available for item in series.episodes))
        self.assertEqual(series.quality, "prefer1080")

    def test_reject_wrong_film_missing_and_duplicate_chapters(self):
        for fields in [dict(series_id="99999999999999"), dict(episode_cnt=3),
                       dict(vid_list=[IDS[0], IDS[0]]), dict(vid_list=[IDS[0], "invalid"]),
                       dict(episode_cnt=True), dict(series_name="")]:
            with self.subTest(fields=fields), self.assertRaises(source.SourceError):
                source.parse_series_page(page(**fields), SID)

    def test_share_text_resolves_redirected_series_then_catalogue(self):
        final = f"https://novelquickapp.com/hongguo/ug/pages/video-animation-share?video_id={SID}&vid={IDS[0]}"
        with patch.object(source, "_fetch_page", side_effect=[(final, "share"), (source.BASE, page())]) as fetch:
            series = source.resolve_series("漫剧《示例》点击链接打开👉https://novelquickapp.com/s/K5Jan910vmw/\n复制本条消息")
            self.assertEqual(series.series_id, SID)
            self.assertEqual(fetch.call_args.args[0], f"{source.BASE}/player/{SID}")

    def test_untrusted_url_never_requested(self):
        for url in ["http://127.0.0.1/player/12345678", "https://novelquickapp.com.evil.test/s/abc/",
                    "https://user:password@novelquickapp.com/s/abc/", "https://novelquickapp.com:8888/s/a",
                    "https://novelquickapp.com:not-a-port/s/a"]:
            with self.subTest(url=url), patch.object(source, "_fetch_page") as fetch:
                with self.assertRaises(source.SourceError):
                    source.resolve_series(url)
                fetch.assert_not_called()

    def test_resolve_uses_app_provider_for_later_episode(self):
        series = source.parse_series_page(page(), SID)
        with patch.object(source._client, "resolve", return_value={"source": "app"}) as resolve:
            self.assertEqual(source.resolve_episode(series, series.episodes[1]), {"source": "app"})
            resolve.assert_called_once_with(IDS[1], quality="prefer1080")

    def test_stale_chapter_never_downloads(self):
        series = source.parse_series_page(page(), SID)
        with patch.object(source._client, "resolve") as resolve:
            with self.assertRaises(source.SourceError):
                source.resolve_episode(series, source.Episode(1, IDS[1], "Tập 1"))
            resolve.assert_not_called()


class PlaybackClientTests(TestCase):
    def test_sdk_probe_provider_is_explicit_in_worker_request(self):
        client, process = self.client({"id": 1, "ok": True, "media": self.batch_media(IDS[0])})
        client._provider = "sdk"
        client.resolve(IDS[0])
        self.assertEqual(json.loads(process.stdin.getvalue())["provider"], "sdk")
        with self.assertRaises(ValueError):
            source.PlaybackClient(provider="unknown")

    @staticmethod
    def batch_media(video, **changes):
        return {"source": "app", "vid": video, "url": "https://fixture.fqnovelvod.com/a.mp4",
                "contentKey": None, "quality": "1080p", "width": 1920, "height": 1080, **changes}

    def test_batch_ten_uses_one_worker_request_and_validates_each_episode(self):
        videos = [str(7710253370904169500 + index) for index in range(10)]
        client, process = self.client({"id": 1, "ok": True, "results": {
            video: {"ok": True, "media": self.batch_media(video)} for video in videos}})
        result = client.resolve_many(videos)
        self.assertEqual(list(result), videos)
        self.assertTrue(all(media["required_quality"] == "1080p" for media in result.values()))
        requests = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["video_ids"], videos)
        self.assertNotIn("video_id", requests[0])
        self.assertTrue(client._worker_proven)

    def test_partial_batch_errors_do_not_hide_valid_media_or_accept_wrong_video(self):
        videos = IDS + ["7710253370904169534"]
        client, _ = self.client({"id": 1, "ok": True, "results": {
            IDS[0]: {"ok": True, "media": self.batch_media(IDS[0])},
            IDS[1]: {"ok": True, "media": self.batch_media(IDS[0])},
            videos[2]: {"ok": False, "error": {"code": "MISSING_MODEL"}},
        }})
        result = client.resolve_many(videos)
        self.assertIsInstance(result[IDS[0]], dict)
        self.assertIsInstance(result[IDS[1]], source.SourceError)
        self.assertEqual(result[videos[2]].code, "MISSING_MODEL")
        self.assertIsNot(result[IDS[1]], result[videos[2]])
        self.assertTrue(client._proven_recovery_blocked)

    def test_batch_cooldown_preserves_partial_success_and_is_global_when_all_fail(self):
        failure = {"ok": False, "error": {"code": "RUNTIME_ERROR", "status": 429, "retry_after": 120, "retry_after_present": True}}
        client, process = self.client({"id": 1, "ok": True, "results": {
            IDS[0]: {"ok": True, "media": self.batch_media(IDS[0])}, IDS[1]: failure}})
        result = client.resolve_many(IDS)
        self.assertIsInstance(result[IDS[0]], dict)
        self.assertTrue(result[IDS[1]].source_wide)
        self.assertEqual(result[IDS[1]].retry_after, 120)
        self.assertIs(client._process, process)
        client._responses.put(json.dumps({"id": 2, "ok": True, "results": dict.fromkeys(IDS, failure)}))
        with self.assertRaises(source.SourceError) as caught:
            client.resolve_many(IDS)
        self.assertEqual(caught.exception.status, 429)
        process.terminate.assert_not_called()

    def test_batch_fatal_pipe_failure_releases_worker_but_denial_does_not(self):
        for payload, dead in [({"code": "ETIMEDOUT", "worker_fatal": True}, True),
                              ({"code": "RUNTIME_ERROR", "worker_fatal": True, "status": 403}, False)]:
            client, process = self.client({"id": 1, "ok": True, "results": {
                video: {"ok": False, "error": payload} for video in IDS}})
            with self.assertRaises(source.SourceError):
                client.resolve_many(IDS)
            self.assertEqual(client._process is None, dead)
            if not dead:
                process.terminate.assert_not_called()

    def test_batch_input_and_foreign_results_are_rejected(self):
        client, process = self.client({"id": 1, "ok": True, "results": {"999999999": {"ok": True}}})
        for videos in [[], [IDS[0], IDS[0]], [str(7710253370904169500 + i) for i in range(11)], IDS[0]]:
            with self.assertRaises(source.SourceError):
                client.resolve_many(videos)
        self.assertEqual(process.stdin.getvalue(), "")
        with self.assertRaises(source.SourceError) as caught:
            client.resolve_many(IDS)
        self.assertEqual(caught.exception.code, "INVALID_RESPONSE")

    def test_episode_batch_membership_checked_before_worker(self):
        series = source.parse_series_page(page(), SID)
        with patch.object(source._client, "resolve_many", return_value={}) as resolve:
            source.resolve_episodes(series, series.episodes)
            resolve.assert_called_once_with(IDS, quality="prefer1080")
            resolve.reset_mock()
            with self.assertRaises(source.SourceError):
                source.resolve_episodes(series, [source.Episode(1, IDS[1], "wrong")])
            resolve.assert_not_called()

    def test_runtime_override_is_explicit_and_activation_applies_next_request(self):
        override = Path("build/candidate-source").resolve()
        self.assertEqual(source.PlaybackClient(runtime_override=override)._selected_runtime(), override)
        client, processes, replies = self.bootstrap_client()
        old = Path("old-runtime").resolve()
        new = Path("new-runtime").resolve()
        with patch.object(client, "_selected_runtime", return_value=old) as selected:
            replies.append("success")
            client.resolve(IDS[0])
            self.assertEqual(client._worker_runtime, old)
            selected.return_value = new
            replies.append("success")
            client.resolve(IDS[0])
            self.assertEqual(client._worker_runtime, new)
            self.assertEqual(len(processes), 2)
            processes[0].terminate.assert_called_once()

    def test_dead_sdk_helper_restarts_only_on_next_normal_request(self):
        client, processes, replies = self.bootstrap_client()
        replies.append({"code": "ETIMEDOUT", "worker_fatal": True})
        with self.assertRaises(source.SourceError) as caught:
            client.resolve(IDS[0])
        self.assertTrue(caught.exception.retryable and caught.exception.source_wide)
        self.assertIsNone(client._process)
        self.assertEqual(len(processes), 1)
        replies.append("success")
        client.resolve(IDS[0])
        self.assertEqual(len(processes), 2)
        self.assertEqual(client._counter, 2)

    def test_helper_refusal_and_cooldown_never_restart_worker(self):
        cases = ({"status": 403}, {"status": 429}, {"status": 503}, {"status": "403"},
                 {"retry_after": 60}, {"retry_after": 0}, {"retry_after_present": True},
                 {"retry_after_present": False}, {"retry_after_seconds": "invalid"},
                 {"registration_failure": "BUSINESS_REJECTED"}, {"network_failure": "TLS"},
                 {"code": "UNKNOWN_CODE"}, {"worker_fatal": "true"},
                 {"worker_fatal": 1}, {"worker_fatal": False})
        for fields in cases:
            with self.subTest(fields=fields):
                payload = {"code": "RUNTIME_ERROR", "worker_fatal": True, **fields}
                client, process = self.client({"id": 1, "ok": False, "error": payload})
                with self.assertRaises(source.SourceError):
                    client.resolve(IDS[0])
                self.assertIs(client._process, process)
                process.terminate.assert_not_called()

    def test_sdk_bootstrap_budget_matches_parent_wait_then_returns_to_warm_budget(self):
        media = {"source": "app", "vid": IDS[0],
                 "url": "https://fixture.fqnovelvod.com/a.mp4", "contentKey": None,
                 "quality": "1080p", "width": 1920, "height": 1080}
        client, process = self.client({"id": 1, "ok": True, "media": media})
        with patch.object(client._responses, "get", wraps=client._responses.get) as receive:
            client.resolve(IDS[0])
            receive.assert_called_once_with(timeout=130)
            client._responses.put(json.dumps({"id": 2, "ok": True, "media": media}))
            client.resolve(IDS[0])
            self.assertEqual(receive.call_args.kwargs["timeout"], 55)
        requests = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
        self.assertEqual([item["timeout_ms"] for item in requests], [120000, 45000])

    def test_actual_worker_retry_after_json_blocks_bootstrap_and_keeps_safe_delay(self):
        runtime = source.PlaybackClient.runtime_dir()
        script = """
        (async()=>{
          const outputs=[];
          for(const header of ['120','invalid']){
            delete require.cache[require.resolve('./worker.cjs')];
            const worker=require('./worker.cjs');
            global.fetch=async()=>new Response('',{status:200,headers:{'retry-after':header}});
            await worker.transport({url:'https://fixture.fqnovel.com/offline'});
            outputs.push(worker.safeError({code:'EMPTY_RESPONSE',status:200,retryAfterPresent:true,
              rawHeader:header,secret:'private'}));
          }
          console.log(JSON.stringify(outputs));
        })().catch(()=>process.exit(1));
        """
        result = subprocess.run([str(runtime / "node.exe"), "-e", script], cwd=runtime,
                                capture_output=True, text=True, check=True, timeout=10,
                                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        payloads=json.loads(result.stdout)
        self.assertNotIn("private",result.stdout)
        for payload, expected_delay in zip(payloads, (120,0)):
            with self.subTest(expected_delay=expected_delay):
                error=source._playback_error(payload)
                self.assertTrue(error.retry_after_present)
                self.assertEqual(error.retry_after,expected_delay)
                if expected_delay:
                    self.assertTrue(error.source_wide)
                client,processes,replies=self.bootstrap_client()
                with patch.object(source.time,"monotonic",return_value=0) as clock:
                    replies.append(payload)
                    with self.assertRaises(source.SourceError): client.resolve(IDS[0])
                    clock.return_value=90
                    self.empty_reply(client,replies,IDS[1])
                    self.empty_reply(client,replies,IDS[0])
                self.assertEqual(len(processes),1)
                self.assertFalse(client._bootstrap_recovery_used)

    def test_retry_after_presence_accepts_only_json_boolean_true(self):
        for value in (True,False,1,"true",{},None):
            self.assertEqual(source._playback_error({"code":"EMPTY_RESPONSE",
                "retry_after_present":value}).retry_after_present, value is True)

    def bootstrap_client(self):
        client = source.PlaybackClient()
        processes, replies = [], []
        def spawn(*args, **kwargs):
            process = Mock()
            process.poll.return_value = None
            process.stdout = io.StringIO()
            class ReplyOnWrite(io.StringIO):
                def write(self, value):
                    count = super().write(value)
                    request = json.loads(value)
                    reply = replies.pop(0)
                    if reply in ("success", "invalid_success"):
                        payload = {"ok": True, "media": {"source":"app", "vid":request["video_id"],
                            "url":"https://fixture.fqnovelvod.com/a.mp4", "contentKey":None,
                            "quality":"1080p", "width":1920, "height":1080}}
                        if reply == "invalid_success":
                            payload["media"]["width"] = None
                    else:
                        payload = {"ok":False, "error":reply}
                    client._responses.put(json.dumps({"id":request["id"], **payload}))
                    return count
            process.stdin = ReplyOnWrite()
            processes.append(process)
            return process
        for patcher in (patch.object(source.subprocess, "Popen", side_effect=spawn),
                        patch.object(source.threading, "Thread"),
                        patch.object(Path, "is_file", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(client.close)
        return client, processes, replies

    def empty_reply(self, client, replies, video_id):
        replies.append({"code":"EMPTY_RESPONSE"})
        with self.assertRaises(source.SourceError) as caught:
            client.resolve(video_id)
        self.assertEqual(caught.exception.code,"EMPTY_RESPONSE")

    def recovered_proven_client(self, clock):
        client, processes, replies = self.bootstrap_client()
        replies.append("success")
        client.resolve(IDS[0])
        self.empty_reply(client,replies,IDS[0])
        clock.return_value=10
        self.empty_reply(client,replies,IDS[1])
        clock.return_value=60
        replies.append("success")
        client.resolve(IDS[0])
        self.assertEqual(len(processes),2)
        self.assertTrue(client._proven_recovery_used)
        return client, processes, replies

    def healthy_replies(self, client, replies, clock, start, count=9):
        for i in range(count):
            clock.return_value=start+i
            replies.append("success")
            client.resolve(str(7704985125125100000+i))

    def test_bootstrap_waits_60_seconds_two_distinct_ids_and_the_next_normal_request(self):
        client, processes, replies = self.bootstrap_client()
        with patch.object(source.time, "monotonic", return_value=0) as clock:
            self.empty_reply(client,replies,IDS[0])
            clock.return_value=10
            self.empty_reply(client,replies,IDS[1])
            self.assertEqual(len(processes),1)
            clock.return_value=59.999
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),1)
            clock.return_value=60
            replies.append("success")
            media=client.resolve(IDS[1])
        self.assertEqual(media["required_quality"],"1080p")
        self.assertEqual(len(processes),2)
        processes[0].terminate.assert_called_once()
        self.assertTrue(client._bootstrap_recovery_used)
        self.assertTrue(client._worker_proven)
        self.assertEqual(client._bootstrap_empty_ids,set())
        self.assertEqual(client._counter,4,"bootstrap replacement must not recursively send requests")

    def test_repeated_empty_for_one_episode_never_resets_the_worker(self):
        client, processes, replies = self.bootstrap_client()
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            self.empty_reply(client,replies,IDS[0])
            for when in (61,120,600):
                clock.return_value=when
                self.empty_reply(client,replies,IDS[0])
        self.assertEqual(len(processes),1)
        self.assertFalse(client._bootstrap_recovery_used)

    def test_proven_worker_recovers_only_after_two_empty_ids_and_60_seconds(self):
        client, processes, replies = self.bootstrap_client()
        replies.append("success")
        client.resolve(IDS[0])
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            self.empty_reply(client,replies,IDS[0])
            clock.return_value=10
            self.empty_reply(client,replies,IDS[1])
            clock.return_value=59.999
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),1)
            clock.return_value=60
            replies.append("success")
            media=client.resolve(IDS[1])
        self.assertEqual(media["required_quality"],"1080p")
        self.assertEqual(len(processes),2)
        processes[0].terminate.assert_called_once()
        self.assertTrue(client._proven_recovery_used)
        self.assertFalse(client._bootstrap_recovery_used)
        self.assertIsNone(client._proven_empty_since)
        self.assertEqual(client._proven_empty_ids,set())
        self.assertEqual(client._counter,5,"recovery must use the next normal request only")

    def test_proven_worker_success_clears_empty_streak(self):
        client, processes, replies = self.bootstrap_client()
        replies.append("success")
        client.resolve(IDS[0])
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            self.empty_reply(client,replies,IDS[0])
            clock.return_value=10
            replies.append("success")
            client.resolve(IDS[1])
            self.assertIsNone(client._proven_empty_since)
            self.assertEqual(client._proven_empty_ids,set())
            clock.return_value=60
            self.empty_reply(client,replies,IDS[1])
            clock.return_value=119.999
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),1)
            clock.return_value=120
            replies.append("success")
            client.resolve(IDS[0])
        self.assertEqual(len(processes),2)

    def test_proven_worker_repeated_empty_for_one_episode_never_recovers(self):
        client, processes, replies = self.bootstrap_client()
        replies.append("success")
        client.resolve(IDS[0])
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            for when in (0,60,120,600):
                clock.return_value=when
                self.empty_reply(client,replies,IDS[0])
        self.assertEqual(len(processes),1)
        self.assertFalse(client._proven_recovery_used)

    def test_proven_recovery_has_separate_allowance_not_replenished_by_close_or_single_success(self):
        client, processes, replies = self.bootstrap_client()
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            self.empty_reply(client,replies,IDS[0])
            self.empty_reply(client,replies,IDS[1])
            clock.return_value=60
            replies.append("success")
            client.resolve(IDS[0])
            self.assertTrue(client._bootstrap_recovery_used)
            self.assertFalse(client._proven_recovery_used)
            clock.return_value=70
            self.empty_reply(client,replies,IDS[0])
            clock.return_value=80
            self.empty_reply(client,replies,IDS[1])
            clock.return_value=130
            replies.append("success")
            client.resolve(IDS[0])
            self.assertEqual(len(processes),3)
            self.assertTrue(client._proven_recovery_used)
            for when,vid in ((140,IDS[0]),(150,IDS[1]),(240,IDS[0])):
                clock.return_value=when
                self.empty_reply(client,replies,vid)
            self.assertEqual(len(processes),3,"success cannot replenish proven recovery")
            client.close()
            replies.append("success")
            client.resolve(IDS[0])
            for when,vid in ((250,IDS[0]),(260,IDS[1]),(350,IDS[0])):
                clock.return_value=when
                self.empty_reply(client,replies,vid)
            self.assertEqual(len(processes),4,"close cannot replenish proven recovery")

    def test_repeated_outages_recover_only_after_sustained_distinct_healthy_media(self):
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            client, processes, replies = self.recovered_proven_client(clock)
            for healthy_start, rearm_at, expected_processes in ((61,120,3),(191,250,4)):
                self.healthy_replies(client,replies,clock,healthy_start)
                self.assertTrue(client._proven_recovery_used,"ten quick successes are insufficient")
                self.assertLessEqual(len(client._proven_healthy_ids),10)
                clock.return_value=rearm_at-0.001
                replies.append("success")
                client.resolve(IDS[0])
                self.assertTrue(client._proven_recovery_used)
                clock.return_value=rearm_at
                replies.append("success")
                client.resolve(IDS[0])
                self.assertFalse(client._proven_recovery_used)
                self.assertEqual(client._proven_healthy_ids,set())
                clock.return_value=rearm_at+10
                self.empty_reply(client,replies,IDS[0])
                clock.return_value=rearm_at+20
                self.empty_reply(client,replies,IDS[1])
                clock.return_value=rearm_at+70
                replies.append("success")
                client.resolve(IDS[0])
                self.assertEqual(len(processes),expected_processes)
                self.assertTrue(client._proven_recovery_used)
            self.assertFalse(client._bootstrap_recovery_used)

    def test_repeated_one_video_or_fewer_than_ten_distinct_successes_cannot_rearm(self):
        for distinct_count in (1,9):
            with self.subTest(distinct_count=distinct_count), patch.object(source.time,"monotonic",return_value=0) as clock:
                client, processes, replies = self.recovered_proven_client(clock)
                self.healthy_replies(client,replies,clock,61,count=distinct_count-1)
                for when in (90,120,180,240):
                    clock.return_value=when
                    replies.append("success")
                    client.resolve(IDS[0])
                self.assertEqual(len(client._proven_healthy_ids),distinct_count)
                self.assertTrue(client._proven_recovery_used)
                clock.return_value=250
                self.empty_reply(client,replies,IDS[0])
                clock.return_value=260
                self.empty_reply(client,replies,IDS[1])
                clock.return_value=320
                self.empty_reply(client,replies,IDS[0])
                self.assertEqual(len(processes),2)

    def test_ten_quick_successes_then_wait_and_empty_do_not_rearm(self):
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            client, processes, replies = self.recovered_proven_client(clock)
            self.healthy_replies(client,replies,clock,61)
            self.assertEqual(len(client._proven_healthy_ids),10)
            clock.return_value=120
            self.empty_reply(client,replies,IDS[0])
            self.assertTrue(client._proven_recovery_used)
            self.assertIsNone(client._proven_healthy_since)
            self.assertEqual(client._proven_healthy_ids,set())
            clock.return_value=130
            replies.append("success")
            client.resolve(IDS[1])
            self.assertTrue(client._proven_recovery_used)
            self.assertEqual(client._proven_healthy_since,130)
            self.assertEqual(client._proven_healthy_ids,{IDS[1]})
            self.assertEqual(len(processes),2)

    def test_close_discards_healthy_streak_without_rearming(self):
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            client, processes, replies = self.recovered_proven_client(clock)
            self.healthy_replies(client,replies,clock,61)
            clock.return_value=120
            client.close()
            self.assertTrue(client._proven_recovery_used)
            self.assertIsNone(client._proven_healthy_since)
            self.assertEqual(client._proven_healthy_ids,set())
            replies.append("success")
            client.resolve(IDS[0])
            clock.return_value=180
            replies.append("success")
            client.resolve(IDS[0])
            self.assertEqual(len(processes),3)
            self.assertTrue(client._proven_recovery_used)
            self.assertEqual(client._proven_healthy_ids,{IDS[0]})

    def test_forbidden_error_or_invalid_media_blocks_rearm_despite_later_healthy_media(self):
        errors=({"code":"EMPTY_RESPONSE","status":403},
                {"code":"EMPTY_RESPONSE","status":429,"retry_after":60},
                {"code":"EMPTY_RESPONSE","retry_after_present":True},
                {"code":"BUSINESS_REJECTED"}, {"code":"SOURCE_INTEGRITY"},
                {"code":"ERR_NETWORK","status":503},
                {"code":"ERR_NETWORK","retry_after_present":True},
                {"code":"ERR_NETWORK","network_failure":"TLS"}, "invalid_success")
        for error in errors:
            with self.subTest(error=error), patch.object(source.time,"monotonic",return_value=0) as clock:
                client, processes, replies = self.recovered_proven_client(clock)
                self.healthy_replies(client,replies,clock,61)
                clock.return_value=120
                replies.append(error)
                with self.assertRaises(source.SourceError): client.resolve(IDS[1])
                self.assertTrue(client._proven_recovery_blocked)
                self.assertIsNone(client._proven_healthy_since)
                self.assertEqual(client._proven_healthy_ids,set())
                self.healthy_replies(client,replies,clock,130,count=11)
                clock.return_value=200
                replies.append("success")
                client.resolve(IDS[0])
                self.assertTrue(client._proven_recovery_used)
                self.assertEqual(client._proven_healthy_ids,set())
                clock.return_value=210
                self.empty_reply(client,replies,IDS[0])
                clock.return_value=220
                self.empty_reply(client,replies,IDS[1])
                clock.return_value=280
                self.empty_reply(client,replies,IDS[0])
                self.assertEqual(len(processes),2)

    def test_forbidden_errors_and_invalid_media_block_proven_recovery_even_after_success(self):
        errors=({"code":"EMPTY_RESPONSE","status":401},
                {"code":"EMPTY_RESPONSE","status":403},
                {"code":"EMPTY_RESPONSE","status":429,"retry_after":60},
                {"code":"EMPTY_RESPONSE","retry_after":60},
                {"code":"EMPTY_RESPONSE","retry_after_present":True},
                {"code":"BUSINESS_REJECTED"}, {"code":"SECURITY_BLOCKED"},
                {"code":"DEVICE_REGISTRATION_FAILED","registration_failure":"HTTP_403"},
                {"code":"INVALID_RESPONSE"}, {"code":"QUALITY_UNAVAILABLE"}, "invalid_success")
        for error in errors:
            with self.subTest(error=error):
                client, processes, replies = self.bootstrap_client()
                replies.append("success")
                client.resolve(IDS[0])
                with patch.object(source.time,"monotonic",return_value=0) as clock:
                    self.empty_reply(client,replies,IDS[0])
                    replies.append(error)
                    with self.assertRaises(source.SourceError): client.resolve(IDS[1])
                    replies.append("success")
                    client.resolve(IDS[0])
                    self.assertTrue(client._proven_recovery_blocked)
                    for when,vid in ((90,IDS[0]),(100,IDS[1]),(180,IDS[0])):
                        clock.return_value=when
                        self.empty_reply(client,replies,vid)
                self.assertEqual(len(processes),1)
                self.assertFalse(client._proven_recovery_used)

    def test_transient_transport_discards_evidence_and_empty_alone_cannot_replace_worker(self):
        errors = [{"code":code} for code in source.TRANSIENT_TRANSPORT_CODES]
        errors.extend(({"code":"ERR_NETWORK","network_failure":"DNS"},
                       {"code":"DEVICE_REGISTRATION_FAILED","registration_failure":"TIMEOUT"},
                       {"code":"DEVICE_REGISTRATION_FAILED","registration_failure":"NETWORK_ERROR",
                        "network_failure":"CONNECTION"}))
        for proven in (False, True):
            for error in errors:
                with self.subTest(proven=proven,error=error), \
                        patch.object(source.time,"monotonic",return_value=0) as clock:
                    client, processes, replies = self.bootstrap_client()
                    if proven:
                        replies.append("success")
                        client.resolve(IDS[0])
                    self.empty_reply(client,replies,IDS[0])
                    clock.return_value=10
                    replies.append(error)
                    with self.assertRaises(source.SourceError): client.resolve(IDS[1])
                    self.assertIsNone(client._bootstrap_empty_since)
                    self.assertIsNone(client._proven_empty_since)
                    self.assertEqual(client._bootstrap_empty_ids,set())
                    self.assertEqual(client._proven_empty_ids,set())
                    self.assertTrue(client._bootstrap_recovery_blocked)
                    self.assertTrue(client._transient_recovery_blocked)
                    self.assertFalse(client._proven_recovery_blocked)
                    for when,vid in ((70,IDS[0]),(80,IDS[1]),(140,IDS[0]),(300,IDS[1])):
                        clock.return_value=when
                        self.empty_reply(client,replies,vid)
                    self.assertEqual(len(processes),1)
                    self.assertFalse(client._bootstrap_recovery_used)
                    self.assertFalse(client._proven_recovery_used)

    def test_sustained_same_worker_health_clears_transient_then_requires_fresh_empty_streak(self):
        for proven in (False, True):
            with self.subTest(proven=proven), patch.object(source.time,"monotonic",return_value=0) as clock:
                client, processes, replies = self.bootstrap_client()
                if proven:
                    replies.append("success")
                    client.resolve(IDS[0])
                self.empty_reply(client,replies,IDS[0])
                clock.return_value=10
                replies.append({"code":"ETIMEDOUT"})
                with self.assertRaises(source.SourceError): client.resolve(IDS[1])
                self.healthy_replies(client,replies,clock,30,count=10)
                self.assertTrue(client._transient_recovery_blocked,"ten quick successes are insufficient")
                clock.return_value=89.999
                replies.append("success")
                client.resolve(IDS[0])
                self.assertTrue(client._transient_recovery_blocked)
                clock.return_value=90
                replies.append("success")
                client.resolve(IDS[0])
                self.assertFalse(client._transient_recovery_blocked)
                self.assertTrue(client._bootstrap_recovery_blocked)
                self.assertFalse(client._bootstrap_recovery_used)
                self.assertEqual(len(processes),1,"healthy recovery does not replace the worker")
                for when,vid in ((100,IDS[0]),(110,IDS[1]),(159.999,IDS[0])):
                    clock.return_value=when
                    self.empty_reply(client,replies,vid)
                self.assertEqual(len(processes),1)
                counter=client._counter
                clock.return_value=160
                replies.append("success")
                client.resolve(IDS[1])
                self.assertEqual(len(processes),2)
                self.assertEqual(client._counter,counter+1,"recovery uses only the normal request")
                self.assertTrue(client._proven_recovery_used)
                self.assertFalse(client._bootstrap_recovery_used)
                for when,vid in ((170,IDS[0]),(180,IDS[1]),(240,IDS[0])):
                    clock.return_value=when
                    self.empty_reply(client,replies,vid)
                self.assertEqual(len(processes),2,"a single recovery success cannot replenish the budget")

    def test_transient_recovery_requires_distinct_uninterrupted_health_not_waiting(self):
        for count in (1,9,10):
            with self.subTest(count=count), patch.object(source.time,"monotonic",return_value=0) as clock:
                client, processes, replies = self.bootstrap_client()
                replies.append({"code":"ERR_NETWORK"})
                with self.assertRaises(source.SourceError): client.resolve(IDS[0])
                self.healthy_replies(client,replies,clock,10,count=count)
                clock.return_value=70
                if count < 10:
                    replies.append("success")
                    client.resolve(str(7704985125125100000))
                else:
                    self.empty_reply(client,replies,IDS[0])
                    self.assertIsNone(client._proven_healthy_since)
                    self.assertEqual(client._proven_healthy_ids,set())
                self.assertTrue(client._transient_recovery_blocked)
                clock.return_value=80
                self.empty_reply(client,replies,IDS[1])
                clock.return_value=140
                self.empty_reply(client,replies,IDS[0])
                self.assertEqual(len(processes),1)

    def test_transient_health_rearms_only_existing_proven_budget_after_full_threshold(self):
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            client, processes, replies = self.recovered_proven_client(clock)
            clock.return_value=70
            replies.append({"code":"ECONNRESET","network_failure":"CONNECTION"})
            with self.assertRaises(source.SourceError): client.resolve(IDS[1])
            self.assertTrue(client._proven_recovery_used)
            self.healthy_replies(client,replies,clock,80,count=10)
            self.assertTrue(client._proven_recovery_used)
            self.assertTrue(client._transient_recovery_blocked)
            clock.return_value=140
            replies.append("success")
            client.resolve(IDS[0])
            self.assertFalse(client._proven_recovery_used)
            self.assertFalse(client._transient_recovery_blocked)
            self.assertFalse(client._bootstrap_recovery_used)
            self.assertEqual(len(processes),2)

    def test_transient_error_cannot_downgrade_hard_restriction_before_or_after_it(self):
        hard_errors=({"code":"EMPTY_RESPONSE","status":401},
                     {"code":"EMPTY_RESPONSE","status":403},
                     {"code":"EMPTY_RESPONSE","status":429,"retry_after":60},
                     {"code":"EMPTY_RESPONSE","retry_after_present":True},
                     {"code":"SECURITY_BLOCKED"}, {"code":"SOURCE_INTEGRITY"},
                     {"code":"CERT_HAS_EXPIRED"}, {"code":"INVALID_RESPONSE"},
                     {"code":"DEVICE_REGISTRATION_FAILED","registration_failure":"HTTP_403"})
        for hard in hard_errors:
            for transient_first in (False,True):
                with self.subTest(hard=hard,transient_first=transient_first), \
                        patch.object(source.time,"monotonic",return_value=0) as clock:
                    client, processes, replies = self.bootstrap_client()
                    errors=[{"code":"ERR_NETWORK"},hard]
                    for error in errors if transient_first else reversed(errors):
                        replies.append(error)
                        with self.assertRaises(source.SourceError): client.resolve(IDS[0])
                    self.healthy_replies(client,replies,clock,10,count=10)
                    clock.return_value=70
                    replies.append("success")
                    client.resolve(IDS[1])
                    self.assertTrue(client._proven_recovery_blocked)
                    self.assertEqual(client._proven_healthy_ids,set())
                    for when,vid in ((80,IDS[0]),(90,IDS[1]),(150,IDS[0])):
                        clock.return_value=when
                        self.empty_reply(client,replies,vid)
                    self.assertEqual(len(processes),1)

    def test_bootstrap_allowance_is_once_per_client_and_close_cannot_replenish_it(self):
        client, processes, replies = self.bootstrap_client()
        with patch.object(source.time,"monotonic",return_value=0) as clock:
            self.empty_reply(client,replies,IDS[0])
            self.empty_reply(client,replies,IDS[1])
            clock.return_value=60
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),2)
            self.assertTrue(client._bootstrap_recovery_used)
            clock.return_value=120
            self.empty_reply(client,replies,IDS[1])
            clock.return_value=180
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),2)
            client.close()
            self.assertTrue(client._bootstrap_recovery_used)
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),3,"normal user close may start a worker")
            self.assertEqual(client._bootstrap_empty_ids,{IDS[0]})
            clock.return_value=300
            self.empty_reply(client,replies,IDS[1])
            self.empty_reply(client,replies,IDS[0])
            self.assertEqual(len(processes),3,"cancel/reopen cannot grant another repair")

    def test_other_errors_prevent_bootstrap_even_after_later_empty_responses(self):
        for error in ({"code":"EMPTY_RESPONSE","status":401},
                      {"code":"EMPTY_RESPONSE","status":403},
                      {"code":"EMPTY_RESPONSE","status":429,"retry_after":60},
                      {"code":"EMPTY_RESPONSE","retry_after":60},
                      {"code":"BUSINESS_REJECTED"}, {"code":"ERR_NETWORK"},
                      {"code":"QUALITY_UNAVAILABLE"}):
            with self.subTest(error=error):
                client, processes, replies = self.bootstrap_client()
                with patch.object(source.time,"monotonic",return_value=0) as clock:
                    self.empty_reply(client,replies,IDS[0])
                    replies.append(error)
                    with self.assertRaises(source.SourceError): client.resolve(IDS[1])
                    clock.return_value=90
                    self.empty_reply(client,replies,IDS[1])
                    self.empty_reply(client,replies,IDS[0])
                self.assertEqual(len(processes),1)
                self.assertFalse(client._bootstrap_recovery_used)

    def test_cancelled_old_worker_response_cannot_arm_new_worker_recovery(self):
        client, processes, replies = self.bootstrap_client()
        with patch.object(source.time,"monotonic",return_value=0):
            self.empty_reply(client,replies,IDS[0])
        old_process=processes[0]
        client.close()
        with patch.object(source.time,"monotonic",return_value=90):
            self.empty_reply(client,replies,IDS[1])
            client._record_worker_error(old_process,IDS[0],source._playback_error({"code":"EMPTY_RESPONSE"}))
            self.assertEqual(client._bootstrap_empty_ids,{IDS[1]})
            self.assertEqual(client._bootstrap_empty_since,90)
            self.assertFalse(client._bootstrap_recovery_due())
        self.assertFalse(client._bootstrap_recovery_used)

    def client(self, response=None):
        client = source.PlaybackClient()
        process = Mock()
        process.poll.return_value = None
        process.stdin = io.StringIO()
        process.stdout = io.StringIO()
        client._process = process
        if response is not None:
            client._responses.put(json.dumps(response))
        self.addCleanup(client.close)
        return client, process

    def test_close_during_write_is_a_source_error_not_attribute_error(self):
        client, process = self.client()
        class CloseOnWrite(io.StringIO):
            def write(self, value):
                count = super().write(value)
                client.close()
                return count
        process.stdin = CloseOnWrite()
        with self.assertRaises(source.SourceError):
            client.resolve(IDS[0])
        self.assertIsNone(client._process)
        process.terminate.assert_called_once()

    def test_malformed_worker_response_is_sanitized(self):
        for response in [[], {"id": True, "ok": True}, {"id": 2, "ok": True}]:
            with self.subTest(response=response):
                client, _ = self.client(response)
                with self.assertRaises(source.SourceError):
                    client.resolve(IDS[0])

    def test_registration_failure_retains_safe_diagnostics_without_payload(self):
        client, _ = self.client({"id": 1, "ok": False, "error": {
            "code": "DEVICE_REGISTRATION_FAILED", "registration_failure": "INVALID_RESPONSE",
            "message": "private https://private.invalid/?key=secret", "contentKey": "secret"}})
        with self.assertRaises(source.SourceError) as caught:
            client.resolve(IDS[0])
        error = caught.exception
        self.assertEqual(error.code, "DEVICE_REGISTRATION_FAILED")
        self.assertEqual(error.registration_failure, "INVALID_RESPONSE")
        self.assertTrue(error.retryable)
        self.assertTrue(error.source_wide)
        self.assertIn("INVALID_RESPONSE", str(error))
        self.assertNotIn("private", str(error))
        self.assertNotIn("secret", str(error))

    def test_source_rate_limit_and_retry_after_survive_safe_boundary(self):
        error = source._playback_error({"code": "DEVICE_REGISTRATION_FAILED", "registration_failure": "HTTP_429",
                                        "status": 429, "retry_after": 123.5})
        self.assertTrue(error.retryable and error.source_wide)
        self.assertEqual((error.status, error.retry_after), (429, 123.5))
        fallback = source._playback_error({"code": "RUNTIME_ERROR", "status": 503, "retry_after_seconds": 60})
        self.assertTrue(fallback.retryable and fallback.source_wide)
        self.assertEqual(fallback.retry_after, 60)

    def test_permanent_episode_error_is_not_source_outage(self):
        error = source._playback_error({"code": "NO_COMPATIBLE_SOURCE"})
        self.assertFalse(error.retryable or error.source_wide)

    def test_playback_session_denial_stops_the_source_stream(self):
        for status in (401, 403):
            for code in ("RUNTIME_ERROR", "EMPTY_RESPONSE"):
                with self.subTest(status=status, code=code):
                    error = source._playback_error({"code": code, "status": status})
                    self.assertFalse(error.retryable)
                    self.assertTrue(error.source_wide)

    def test_explicit_registration_rejection_is_not_retried_forever(self):
        for reason in ("SECURITY_BLOCKED", "BUSINESS_REJECTED", "HTTP_401", "HTTP_403"):
            with self.subTest(reason=reason):
                error = source._playback_error({"code": "DEVICE_REGISTRATION_FAILED", "registration_failure": reason})
                self.assertFalse(error.retryable)
        invalid = source._playback_error({"code": "DEVICE_REGISTRATION_FAILED", "registration_failure": "INVALID_RESPONSE"})
        self.assertTrue(invalid.retryable)

    def test_arbitrary_error_codes_messages_and_retry_values_are_not_trusted(self):
        for value in ({"code": {"secret": 1}, "message": "secret"},
                      {"code": "https://private.invalid/key", "registration_failure": "secret", "retry_after": float("inf")},
                      {"code": "RUNTIME_ERROR", "retry_after": True, "status": True}):
            with self.subTest(value=value):
                error = source._playback_error(value)
                self.assertEqual(error.code, "RUNTIME_ERROR")
                self.assertEqual(error.retry_after, 0)
                self.assertNotIn("secret", str(error))
                self.assertNotIn("https", str(error))

    def test_provider_domains_and_key_validation_match_runtime(self):
        for url, key, succeeds in [
            ("https://v1.fqnovelvod.com/a", "a" * 32, True),
            ("https://v1.douyinvod.com/a", None, True),
            ("https://v1.qznovelvod.com/a", "broken-key", False),
            ("https://v1.qznovelvod.com:invalid/a", None, False),
            ("https://bytedance.com/a", None, False),
        ]:
            media = {"url": url, "contentKey": key, "source": "app", "vid": IDS[0],
                     "quality": "1080p", "width": 1920, "height": 1080}
            client, _ = self.client({"id": 1, "ok": True, "media": media})
            with self.subTest(url=url, key=key):
                if succeeds:
                    self.assertEqual(client.resolve(IDS[0]), {**media, "required_quality": "1080p"})
                else:
                    with self.assertRaises(source.SourceError):
                        client.resolve(IDS[0])

    def test_bundled_runtime_is_relative_to_pyinstaller_bundle(self):
        with patch.object(source.sys, "_MEIPASS", str(Path("bundle-root").resolve()), create=True):
            self.assertEqual(source.PlaybackClient.runtime_dir(), Path("bundle-root").resolve() / "hongguo_runtime")

    def test_explicit_strict_playback_request_still_requires_exact_1080_dimensions(self):
        media = {"url": "https://v1.fqnovelvod.com/a", "contentKey": None, "source": "app", "vid": IDS[0],
                 "quality": "1080p", "width": 1920, "height": 1080}
        client, process = self.client({"id": 1, "ok": True, "media": media})
        self.assertEqual(client.resolve(IDS[0],quality="1080p")["required_quality"], "1080p")
        self.assertEqual(json.loads(process.stdin.getvalue())["quality"], "1080p")
        for changes in ({"quality": "720p", "width": 1280, "height": 720},
                        {"width": 1280, "height": 720}, {"width": 3840, "height": 2160},
                        {"width": None}, {"height": True}):
            with self.subTest(changes=changes):
                client, _ = self.client({"id": 1, "ok": True, "media": {**media, **changes}})
                with self.assertRaises(source.SourceError) as caught:
                    client.resolve(IDS[0],quality="1080p")
                self.assertEqual(caught.exception.code, "QUALITY_UNAVAILABLE")

    def test_default_prefer1080_preserves_confirmed_native_resolution(self):
        for width,height in ((854,480),(1920,1080),(3840,2160)):
            media={"url":"https://fixture.fqnovelvod.com/a","source":"app","vid":IDS[0],
                   "codec":"hevc","contentKey":None,"quality":f"{min(width,height)}p","width":width,"height":height}
            client,process=self.client({"id":1,"ok":True,"media":media})
            result=client.resolve(IDS[0])
            self.assertEqual(json.loads(process.stdin.getvalue())["quality"],"prefer1080")
            self.assertEqual(result["quality"],media["quality"])
            self.assertEqual((result["width"],result["height"]),(width,height))
            self.assertEqual(result["required_quality"],"1080p" if height==1080 else "native")

    def test_prefer1080_rejects_unknown_or_mislabeled_dimensions_and_bad_request(self):
        base={"url":"https://fixture.fqnovelvod.com/a","source":"app","vid":IDS[0],"quality":"480p","width":854,"height":480}
        for changes in ({"quality":"1080p"},{"width":None},{"height":True},{"height":480.5},{"width":20000}):
            client,_=self.client({"id":1,"ok":True,"media":{**base,**changes}})
            with self.assertRaises(source.SourceError) as caught: client.resolve(IDS[0])
            self.assertEqual(caught.exception.code,"QUALITY_UNAVAILABLE")
        client,process=self.client()
        with self.assertRaises(source.SourceError): client.resolve(IDS[0],quality="invalid")
        self.assertEqual(process.stdin.getvalue(),"")
