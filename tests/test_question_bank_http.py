import json
import threading
import unittest
import urllib.error
import urllib.request

from unittest.mock import patch

from src import 题库服务器 as question_bank
from src.题库服务器 import QuestionBankHandler, ThreadedHTTPServer


class QuestionBankHttpPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadedHTTPServer(("127.0.0.1", 0), QuestionBankHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/api/status"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_native_client_without_origin_is_allowed(self):
        with urllib.request.urlopen(self.url, timeout=3) as response:
            self.assertEqual(response.status, 200)

    def test_untrusted_browser_origin_is_rejected(self):
        request = urllib.request.Request(self.url, headers={"Origin": "https://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(raised.exception.code, 403)

    def test_local_browser_origin_receives_exact_cors_header(self):
        origin = "http://localhost:9999"
        request = urllib.request.Request(self.url, headers={"Origin": origin})
        with urllib.request.urlopen(request, timeout=3) as response:
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], origin)


    def query(self, payload=None, *, query_string=""):
        request = urllib.request.Request(
            self.url.replace("/api/status", "/query") + query_string,
            data=None if payload is None else json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return json.load(response)

    def test_yatori_content_and_option_list_reach_provider_and_return_answers(self):
        problem = "【单选题】毛泽东最先提出……"
        options = ["A:《论新阶段》", "B:《改造我们的学习》", "C:《反对本本主义》", "D:《实践论》"]
        with (
            patch.object(question_bank, "_query_zerror_db", return_value=[]),
            patch.object(question_bank, "query_local", return_value=[]),
            patch.object(question_bank, "_auto_save", False),
            patch.object(question_bank, "_call_third_party", return_value=(
                "zerror_official", {"answer": "《论新阶段》", "is_ai": False},
            )) as provider,
        ):
            result = self.query({
                "md5": "x", "type": "单选题", "content": problem,
                "options": options, "answers": [],
            })
        provider.assert_called_once_with(problem, "\n".join(options), "单选题")
        self.assertTrue(result["success"])
        self.assertEqual(result["answers"], ["《论新阶段》"])
        self.assertEqual(result["data"][0]["answer"], "《论新阶段》")
        self.assertEqual(result["data"][0]["source"], "zerror_official")
        self.assertNotIn("code", result)

    def test_legacy_get_and_post_keep_data_and_split_multiple_answers(self):
        with patch.object(question_bank, "_query_zerror_db", return_value=[
            (1, "question", " A ### B ", False, False),
        ]):
            get_response = self.query(query_string="?title=question&type=multiple")
            post_response = self.query({"title": "question", "type": "multiple", "options": "A\nB"})
        self.assertEqual(get_response, post_response)
        self.assertEqual(get_response["data"][0]["answer"], " A ### B ")
        self.assertEqual(get_response["answers"], ["A", "B"])

    def test_judgement_aliases_and_no_match_have_yatori_answer_arrays(self):
        with (
            patch.object(question_bank, "_query_zerror_db", return_value=[]),
            patch.object(question_bank, "query_local") as cache,
            patch.object(question_bank, "_call_third_party", return_value=None),
            patch.object(question_bank, "_call_remote_zerror", return_value=(None, False)),
            patch.object(question_bank, "_call_ai", return_value=None),
        ):
            for answer, expected in (("对", ["对", "正确"]), ("错误", ["错误", "错"])):
                cache.return_value = [(1, "question", answer, False, False)]
                result = self.query({"content": "question", "type": "判断题"})
                self.assertEqual(result["answers"], expected)
                self.assertEqual(result["data"][0]["answer"], answer)
            cache.return_value = []
            result = self.query({"question": "unknown"})
        self.assertEqual(result, {"success": True, "data": [], "answers": [], "message": "未找到匹配结果"})


if __name__ == "__main__":
    unittest.main()
