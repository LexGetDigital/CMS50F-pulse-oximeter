"""The Copilot client against a scripted OpenAI-compatible server on this
computer, with the real tools on a synthetic library."""

import json
import os
import socket
import stat
import threading
import time
import unittest
from dataclasses import replace
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from cms50mgr import agent_tools, analysis, copilot
from cms50mgr.copilot import (Cancelled, CopilotError, NothingToAsk, Settings, Token, View, ask, find_times,
                              list_models, load_settings, make_settings, save_settings)
from cms50mgr.store import Library, Session
from test_agent_tools import Data

REAL_CONNECT = socket.socket.connect
NO_KEYS = {name: "" for name in copilot.KEY_VARIABLES}


def calls(*items, **extra):
    """A reply that asks for tools: (name, arguments) pairs."""
    return {"choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None, **extra, "tool_calls": [
            {"id": f"id{i}", "type": "function", "function": {
                "name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
            for i, (name, args) in enumerate(items)]}}]}


def says(text, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": text}}]}


class FakeServer:
    """Answers each request with the next item of `script`: a dict, a (status,
    body or headers) pair, or a function of the request that returns either.
    The last item repeats."""

    def __init__(self, test, *script, models=("only-model",)):
        self.script = list(script)
        self.requests = []               # (path, headers, JSON body or None)
        self.models = {"object": "list", "data": [{"id": m} for m in models]}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append((self.path, self.headers, None))
                self.answer(fake.models)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, self.headers, body))
                item = fake.script.pop(0) if len(fake.script) > 1 else fake.script[0]
                self.answer(item(body) if callable(item) else item)

            def answer(self, item):
                status, body = item if isinstance(item, tuple) else (200, item)
                headers = body if 300 <= status < 400 else {}
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                try:
                    self.send_response(status)
                    for name, value in {**headers, "Content-Length": str(len(data))}.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass                 # the client cancelled

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        test.addCleanup(self.http.server_close)
        test.addCleanup(self.http.shutdown)

    @property
    def chats(self):
        return [body for path, _, body in self.requests if path == "/v1/chat/completions"]


class Client(Data):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, NO_KEYS)
        env.start()
        self.addCleanup(env.stop)

    def serve(self, *script, **kw):
        self.server = FakeServer(self, *script, **kw)
        return self.server

    def ask(self, question="How was it?", key="", model="m", **kw):
        return ask(make_settings(self.server.url, model, key), kw.pop("history", []), question, self.path, **kw)

    def fails(self, words, call, *args, **kw):
        with self.assertRaisesRegex(CopilotError, words) as caught:
            call(*args, **kw)
        return str(caught.exception)

    # ----- the loop -----
    def test_tools_run_on_the_library_and_their_results_go_back(self):
        self.serve(calls(("list_sessions", {})),
                   calls(("get_session_summary", {"session_id": 1}), ("get_desat_events", '{"session_id": 1}'),
                         reasoning_content="hm"),
                   says("**Lowest 86%.**"))
        steps = []
        reply = self.ask(on_step=steps.append)
        self.assertEqual((reply.text, reply.model, reply.notes), ("**Lowest 86%.**", "m", []))
        self.assertEqual(reply.tools, ["list_sessions", "get_session_summary", "get_desat_events"])
        self.assertEqual(steps, ["", "list_sessions", "", "get_session_summary", "get_desat_events", ""])
        first, _, last = self.server.chats
        self.assertEqual(first["tools"], agent_tools.openai_tool_specs())
        self.assertEqual([m["role"] for m in first["messages"]], ["system", "user"])
        self.assertEqual([m["role"] for m in last["messages"]],
                         ["system", "user", "assistant", "tool", "assistant", "tool", "tool"])
        self.assertEqual(last["messages"][4]["reasoning_content"], "hm")
        self.assertEqual([m["tool_call_id"] for m in last["messages"][5:]], ["id0", "id1"])
        self.assertEqual([json.loads(m["content"]) for m in last["messages"] if m["role"] == "tool"],
                         [agent_tools.call_tool("list_sessions", {}, self.path),
                          agent_tools.call_tool("get_session_summary", {"session_id": 1}, self.path),
                          agent_tools.call_tool("get_desat_events", {"session_id": 1}, self.path)])

    def test_asking_never_changes_the_library(self):
        before = self.path.read_bytes()
        self.serve(calls(*[(name, {"session_id": 1}) for name in agent_tools.TOOLS]), says("Done."))
        self.ask()
        self.assertEqual(self.path.read_bytes(), before)

    def test_tool_errors_go_to_the_model(self):
        self.serve(calls(("get_session_summary", {"session_id": 99}), ("erase_device", {}),
                         ("list_sessions", "{oops")), says("No such session."))
        reply = self.ask()
        self.assertEqual(reply.tools, [])
        self.assertIn("No recording was looked up", reply.notes[0])
        errors = [json.loads(m["content"])["error"] for m in self.server.chats[1]["messages"][3:]]
        for error, words in zip(errors, ("No session with id 99", "Unknown tool", "not valid JSON")):
            self.assertIn(words, error)

    def test_tool_turns_are_capped(self):
        again = calls(("list_sessions", {}))
        self.serve(*[again] * copilot.MAX_TOOL_TURNS, says("What I have."))
        reply = self.ask()
        self.assertEqual(len(reply.tools), copilot.MAX_TOOL_TURNS)
        self.assertIn(f"Stopped after {copilot.MAX_TOOL_TURNS} rounds", reply.notes[0])
        self.assertEqual([c.get("tool_choice") for c in self.server.chats],
                         [None] * copilot.MAX_TOOL_TURNS + ["none"])
        self.serve(again)                                       # ignores tool_choice
        self.fails("kept asking for data", self.ask)
        self.assertEqual(len(self.server.chats), copilot.MAX_TOOL_TURNS + 1)

    def test_calls_in_one_turn_are_capped(self):
        self.serve(calls(*[("list_sessions", {})] * (copilot.MAX_CALLS_PER_TURN + 2)), says("ok"))
        self.assertEqual(len(self.ask().tools), copilot.MAX_CALLS_PER_TURN)
        results = [m for m in self.server.chats[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(results), copilot.MAX_CALLS_PER_TURN + 2)      # every call needs an answer
        self.assertIn("Not run", results[-1]["content"])

    def test_calls_with_missing_parts(self):
        self.serve({"choices": [{"message": {"tool_calls": [
            {"function": {"name": "get_session_summary", "arguments": {"session_id": 1}}},
            {"function": {"name": "list_sessions"}}]}}]}, says("ok"))
        self.assertEqual(self.ask().tools, ["get_session_summary", "list_sessions"])
        sent = self.server.chats[1]["messages"]
        self.assertEqual([c["id"] for c in sent[2]["tool_calls"]], [m["tool_call_id"] for m in sent[3:]])
        self.assertEqual(sent[2]["tool_calls"][0]["function"]["arguments"], '{"session_id": 1}')

    def test_history_is_sent_and_limited(self):
        self.serve(says("ok"))
        old = [{"role": r, "content": f"{r} {i}"} for i in range(10) for r in ("user", "assistant")]
        self.ask("new", history=old)
        sent = self.server.chats[0]["messages"]
        self.assertEqual(sent[1:-1], old[-2 * copilot.KEEP_EXCHANGES:])
        self.assertEqual(sent[-1], {"role": "user", "content": "new"})

    def test_system_prompt_sets_the_limits(self):
        self.serve(says("ok"))
        self.ask()
        prompt = self.server.chats[0]["messages"][0]["content"]
        for words in ("personal sleep-data exploration", "not a medical diagnostician", "CPAP pressures",
                      "Never invent", "HH:MM:SS", "YYYY-MM-DD HH:MM:SS"):
            self.assertIn(words, prompt)

    def test_reasoning_is_left_out_and_a_cut_answer_is_marked(self):
        for text in ("<think>secret</think>Answer", "secret</think>Answer", [{"type": "text", "text": "Answer"}],
                     "Answer<think>secret"):
            self.serve(says(text, finish="length"))
            reply = self.ask()
            self.assertEqual(reply.text, "Answer")
            self.assertIn("cut off", reply.notes[-1])
        self.serve(says("<think>only this"))
        self.fails("empty answer", self.ask)

    # ----- key and model -----
    def test_key_header(self):
        def sent(key="", use_env_key=True):
            self.serve(says("ok"))
            ask(make_settings(self.server.url, "m", key, use_env_key), [], "Hi", self.path)
            return self.server.requests[0][1]["Authorization"]
        self.assertIsNone(sent())
        with mock.patch.dict(os.environ, {"OMLX_API_KEY": "second"}):
            self.assertIsNone(sent(use_env_key=False))
            self.assertEqual(sent(), "Bearer second")
            with mock.patch.dict(os.environ, {"CMS50_COPILOT_API_KEY": "first"}):
                self.assertEqual(sent(), "Bearer first")
                self.assertEqual(sent("saved"), "Bearer saved")
        with mock.patch.dict(os.environ, {"OMLX_API_KEY": "two\nlines"}):
            self.assertNotIn("lines", self.fails("API key contains", list_models,
                                                 make_settings(self.server.url, use_env_key=True)))

    def test_a_key_never_reaches_another_server(self):
        a, b = FakeServer(self, says("a")), FakeServer(self, says("b"))
        path = copilot.config_path(self.path)
        with mock.patch.dict(os.environ, {"OMLX_API_KEY": "env-a"}):
            for saved, header in ((make_settings(a.url, "m", "key-a"), "Bearer key-a"),
                                  (make_settings(a.url, "m", use_env_key=True), "Bearer env-a")):
                save_settings(path, saved)
                data = json.loads(path.read_text())
                path.write_text(json.dumps({**data, "base_url": b.url}))        # edited by hand
                for settings in (saved, load_settings(path), replace(saved, base_url=b.url)):
                    list_models(settings)
                    ask(settings, [], "Hi", self.path)
                self.assertEqual([h["Authorization"] for _, h, _ in a.requests], [header] * 2)
                self.assertEqual([h["Authorization"] for _, h, _ in b.requests], [None] * 4)
                a.requests.clear()
                b.requests.clear()

    def test_an_unused_environment_key_is_mentioned(self):
        self.serve((401, {"error": {"message": "no"}}))
        with mock.patch.dict(os.environ, {"OMLX_API_KEY": "from-env"}):
            self.assertNotIn("from-env", self.fails("OMLX_API_KEY is set, but its use isn't allowed", self.ask))

    def test_plain_http_to_the_internet_is_never_sent(self):
        with mock.patch.object(copilot.urllib.request, "build_opener") as opener:
            self.fails("https://", ask, Settings("http://example.com/v1", "m", "k"), [], "Hi", self.path)
        opener.assert_not_called()

    def resolve(self, *addresses, refuse=()):
        """Every name leads to these addresses. Connections to them are recorded
        and end up at the fake server, or fail for those in `refuse`."""
        def getaddrinfo(host, port, *args, **kw):
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (a, port, 0, 0)) if ":" in a else
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]

        def connect(sock, address):
            self.connected.append(address[0])
            if address[0] in refuse:
                raise ConnectionRefusedError("refused")
            REAL_CONNECT(sock, self.server.http.server_address)
        self.connected = []
        for target, name, new in ((socket, "getaddrinfo", getaddrinfo), (socket.socket, "connect", connect)):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def test_plain_http_is_refused_if_the_name_leads_to_the_internet(self):
        self.serve(says("ok"))
        for address in ("64.70.19.33", "::ffff:64.70.19.33", "2606:4700::1111", "64:ff9b::4046:1321",
                        "100.64.0.1", "224.0.0.1", "0.0.0.0"):
            self.resolve(address)
            for url in ("http://ws/v1", "http://sourdough.local:8000/v1", "http://localhost/v1"):
                with self.subTest(address=address, url=url), mock.patch.object(socket, "socket") as opened:
                    for settings in (make_settings(url, "m", "k"), Settings(url, "m", "k")):
                        self.fails("https://", list_models, settings)
                        self.fails("https://", ask, settings, [], "Hi", self.path)
                    opened.assert_not_called()
        self.assertEqual(self.server.requests, [])

    def test_plain_http_works_if_the_name_leads_to_the_local_network(self):
        self.serve(says("ok"))
        for address in ("192.168.1.50", "10.0.0.5", "172.31.0.5", "169.254.1.1", "127.0.0.1"):
            self.resolve(address)
            for host in ("ws", "sourdough.local"):
                reply = ask(make_settings(f"http://{host}:8000/v1", "m"), [], "Hi", self.path)
                self.assertEqual(reply.text, "ok")
                self.assertEqual(self.server.requests[-1][1]["Host"], f"{host}:8000")
            self.assertEqual(self.connected, [address] * 2)
        for address in ("::1", "fe80::1", "fd00::5", "::ffff:192.168.1.50"):
            self.resolve(address, refuse=[address])
            self.fails("Can't reach", list_models, make_settings("http://ws/v1"))
            self.assertEqual(self.connected, [address])

    def test_plain_http_uses_only_the_local_addresses_of_a_name(self):
        self.serve(says("ok"))
        self.resolve("64.70.19.33", "2606:4700::1111", "10.0.0.5", "192.168.1.50", refuse=["10.0.0.5"])
        self.assertEqual(list_models(make_settings("http://ws/v1")), ["only-model"])
        self.assertEqual(self.connected, ["10.0.0.5", "192.168.1.50"])
        self.resolve()
        self.fails("no address", list_models, make_settings("http://ws/v1"))

    def test_settings_built_directly_are_checked_too(self):
        with mock.patch.object(socket, "getaddrinfo") as resolver:
            for url in ("http://example%2Ecom/v1", "https://example%2Ecom/v1", "http://example\uff0ecom/v1",
                        "http://user@localhost/v1", "http://localhost/v1?a=b", "ftp://localhost/v1"):
                with self.subTest(url=url):
                    settings = Settings(url, "m", "k")
                    self.fails("The base URL", list_models, settings)
                    self.fails("The base URL", ask, settings, [], "Hi", self.path)
        resolver.assert_not_called()

    def test_models_probe(self):
        self.serve(says("ok"), models=("b", "a"))
        self.assertEqual(list_models(make_settings(self.server.url, "", "k")), ["a", "b"])
        path, headers, _ = self.server.requests[0]
        self.assertEqual((path, headers["Authorization"]), ("/v1/models", "Bearer k"))
        self.fails("2 models. Choose one", self.ask, model="")
        self.server.models = {"object": "list"}
        self.fails("didn't return a list", list_models, make_settings(self.server.url))

    def test_the_only_model_is_used_if_none_is_chosen(self):
        self.serve(says("ok"))
        self.assertEqual(self.ask(model="").model, "only-model")
        self.assertEqual(self.server.chats[0]["model"], "only-model")

    # ----- errors -----
    def test_server_errors(self):
        def error(status, message, words, **kw):
            self.serve((status, {"error": {"message": message}}))
            return self.fails(words, self.ask, **kw)
        error(401, "API key required", "needs an API key.*Settings.*API key required")
        shown = error(401, "Incorrect key: sk-abc123", "refused the API key", key="sk-abc123")
        self.assertNotIn("sk-abc123", shown)
        for message in ("registry/x does not support tools", "No endpoints found that support tool use",
                        '"auto" tool choice requires --enable-auto-tool-choice'):
            error(400, message, "doesn't support tool calling")
        error(400, "context length exceeded", "error 400.*context length")
        error(404, "model 'm' not found", "doesn't have this model.*not found")
        error(429, "slow down", "limiting requests")
        error(500, "x" * 1000, "error 500")
        self.serve((502, b"<html><h1>Bad gateway</h1></html>"))
        self.assertNotIn("<", self.fails("Bad gateway", self.ask))
        self.serve((200, {"error": {"message": "overloaded"}}))
        self.fails("reported an error: overloaded", self.ask)

    def test_replies_that_make_no_sense(self):
        for body in (b"<html>hello</html>", b"[]"):
            self.serve((200, body))
            self.fails("didn't answer like an OpenAI-compatible server", self.ask)
        for body in ({}, {"choices": []}, {"choices": [{}]}, {"choices": [{"message": None}]}):
            self.serve(body)
            self.fails("without a message", self.ask)
        self.serve({"choices": [{"message": {"tool_calls": [{"function": None}]}}]})
        self.fails("can't be read", self.ask)

    def test_a_call_written_as_text_is_an_error(self):
        for text in ('<tool_call>{"name": "list_sessions"}</tool_call>',
                     '```json\n{"name": "list_sessions", "arguments": {}}\n```'):
            self.serve(says(text))
            self.fails("wrote its tool call as plain text", self.ask)

    def test_unreachable(self):
        self.serve(says("ok"))
        self.server.http.shutdown()
        self.server.http.server_close()
        self.fails("Can't reach http://127.0.0.1.*Is the server running", self.ask)

    def test_a_slow_server_times_out(self):
        self.serve(lambda body: time.sleep(1) or says("late"))
        with mock.patch.object(copilot, "READ_TIMEOUT_S", 0.2):
            self.fails("didn't answer in time", self.ask)

    def test_redirects_are_refused(self):
        other = FakeServer(self, says("stolen"))
        self.serve((307, {"Location": other.url + "/chat/completions"}))
        self.fails("redirects to another address", self.ask, key="k")
        self.assertEqual(other.requests, [])

    def test_a_proxy_never_sees_requests_to_this_computer(self):
        proxy = FakeServer(self, says("stolen"))
        self.serve(says("direct"))
        with mock.patch.dict(os.environ, {"http_proxy": proxy.url, "no_proxy": ""}):
            self.assertEqual(self.ask().text, "direct")
        self.assertEqual(proxy.requests, [])

    def test_cancel_interrupts_a_waiting_request(self):
        arrived, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.serve(lambda body: (arrived.set(), release.wait(20)) and says("late"))
        token, out = Token(), []

        def work():
            try:
                out.append(self.ask(token=token))
            except Exception as e:  # noqa: BLE001 - checked below
                out.append(e)
        thread = threading.Thread(target=work)
        thread.start()
        self.assertTrue(arrived.wait(5))
        token.cancel()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(out[0], Cancelled)
        with self.assertRaises(Cancelled):
            self.ask(token=token)
        self.assertEqual(len(self.server.chats), 1)


class SettingsFile(Data):
    def test_round_trip_private_and_next_to_the_library(self):
        path = copilot.config_path(self.path)
        self.assertEqual(path, self.dir / "copilot.json")
        self.assertEqual(load_settings(path), Settings("http://localhost:1234/v1", "", ""))
        path.write_text("{}")
        path.chmod(0o644)
        saved = make_settings(" https://example.com/v1/chat/completions/ ", " m ", " secret ")
        self.assertEqual(saved, Settings("https://example.com/v1", "m", "secret"))
        save_settings(path, saved)
        self.assertEqual(load_settings(path), saved)
        self.assertEqual([p.name for p in self.dir.glob("*copilot*")], ["copilot.json"])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn("secret", repr(saved))

    def test_a_key_from_the_environment_is_not_saved(self):
        path = copilot.config_path(self.path)
        with mock.patch.dict(os.environ, {**NO_KEYS, "OMLX_API_KEY": "from-env"}):
            settings = make_settings("", "m", use_env_key=True)
            self.assertEqual((settings.base_url, settings.key()), (copilot.DEFAULT_URL, "from-env"))
            save_settings(path, settings)
            self.assertEqual(load_settings(path).key(), "from-env")
        self.assertNotIn("from-env", path.read_text())

    def test_unusable_files_and_addresses(self):
        path = copilot.config_path(self.path)
        for text in ("{oops", "[]", '{"model": 5}', '{"use_env_key": "yes"}', '{"base_url": "file:///etc/passwd"}'):
            path.write_text(text)
            with self.assertRaises(CopilotError):
                load_settings(path)
        for url in ("localhost:1234/v1", "file:///x", "http://", "http://a b/v1", "http://u:p@host/v1",
                    "http://host:port/v1", "http://host/v1?key=1", "http://example%2Ecom/v1",
                    "http://example\uff0ecom/v1", "http://[::1]example.com/v1", "http://[local]/v1"):
            with self.assertRaises(CopilotError, msg=url):
                make_settings(url)

    def test_place(self):
        for url, place in (("http://localhost:1/v1", "computer"), ("http://127.0.0.1/v1", "computer"),
                           ("http://[::1]:1/v1", "computer"), ("http://server.local:8000/v1", "network"),
                           ("http://192.168.1.5/v1", "network"), ("http://nas:1/v1", "network"),
                           ("https://openrouter.ai/api/v1", "internet"), ("https://8.8.8.8/v1", "internet")):
            self.assertEqual(make_settings(url).place, place, url)

    def test_plain_http_only_on_this_computer_and_the_local_network(self):
        for host in ("localhost", "127.0.0.1", "[::1]", "[::ffff:127.0.0.1]", "sourdough.local", "nas", "10.1.2.3",
                     "172.16.0.1", "172.31.255.1", "192.168.1.5", "169.254.1.1", "[fd00::1]", "[fe80::1]"):
            self.assertNotEqual(make_settings(f"http://{host}:8000/v1").place, "internet", host)
        for host in ("example.com", "8.8.8.8", "172.32.0.1", "192.0.2.1", "[2001:4860:4860::8888]",
                     "[::ffff:8.8.8.8]", "sourdough.local.example.com", "10.0.0.1.example.com",
                     "134744072", "0x08080808", "127.1"):
            with self.assertRaisesRegex(CopilotError, "Use an https://", msg=host):
                make_settings(f"http://{host}:8000/v1")
            self.assertEqual(make_settings(f"https://{host}:8000/v1").place, "internet", host)

    def test_origin(self):
        for url, origin in (("HTTPS://Example.com/v1", "https://example.com:443"),
                            ("https://example.com:443/other", "https://example.com:443"),
                            ("https://example.com:8443/v1", "https://example.com:8443"),
                            ("http://nas/v1", "http://nas:80"), ("http://[0:0::1]:5/v1", "http://[::1]:5")):
            self.assertEqual(make_settings(url).origin, origin, url)
        kept = replace(make_settings("https://example.com/v1", "m", "k"), base_url="https://EXAMPLE.com:443/v2")
        self.assertEqual(kept.key(), "k")


class Prompts(Data):
    def view(self, v0=0, v1=None, **kw):
        lib = Library(self.path)
        self.addCleanup(lib.close)
        s = lib.get(1)
        return View(s, v0, v1 or len(s.samples), analysis.analyze(s).dips, kw.pop("has_positions", True), **kw)

    def test_context_names_the_session_and_window(self):
        whole = self.view()
        self.assertIn("session_id 1, 2025-01-01 23:00:00", whole.context())
        self.assertIn("the whole session", whole.context())
        zoomed = self.view(600, 1300, selected_dip=whole.dips[0], session_ids=(1, 2))
        for words in ("23:10:00 to 23:21:40, start_s 600, end_s 1300", "Selected dip", "library: 1, 2"):
            self.assertIn(words, zoomed.context())
        self.assertIn("zoomed to 23:10:00–23:21:40", zoomed.caption())

    def test_worst_dip_follows_the_window(self):
        action = copilot.QUICK_ACTIONS["Analyze worst dip"]
        dips = self.view().dips
        deepest = max(d.depth for d in dips)
        first = next(d for d in dips if d.depth == deepest)
        shallow = min(dips, key=lambda d: d.depth)
        self.assertLess(shallow.depth, deepest)
        self.assertIn(f"offset_s {first.start})", action(self.view()))
        near = self.view(shallow.start - 60, shallow.end + 60)
        self.assertIn(f"offset_s {shallow.start})", action(near))
        self.assertIn("the visible window", action(near))
        with self.assertRaisesRegex(NothingToAsk, "visible window"):
            action(self.view(0, 600))

    def test_other_actions(self):
        side, window, brief = [copilot.QUICK_ACTIONS[n] for n in (
            "Back vs Side comparison", "Summarize visible window", "Draft doctor brief")]
        self.assertNotIn("visible window", side(self.view()))
        self.assertIn("23:10:00 to 23:20:00", side(self.view(600, 1200)))
        with self.assertRaisesRegex(NothingToAsk, "No sleep-position"):
            side(self.view(has_positions=False))
        self.assertIn("start_s 600, end_s 1200, step_s 2,", window(self.view(600, 1200)))
        whole = self.view()
        step = -(-len(whole.session.samples) // 300)
        self.assertIn(f"step_s {step},", window(whole))
        self.assertLessEqual(len(whole.session.samples) / step, agent_tools.MAX_POINTS)
        self.assertIn("session_ids [1]", brief(whole))
        self.assertIn("session_ids [1, 2]", brief(self.view(session_ids=(1, 2))))
        self.assertIn("23:10:00 to 23:20:00", brief(self.view(600, 1200)))
        with self.assertRaisesRegex(NothingToAsk, "at most 30"):
            brief(self.view(session_ids=tuple(range(31))))


class Times(unittest.TestCase):
    S = Session(1, "d", "CMS50F", datetime(2025, 1, 1, 23, 10, 18), [(96, 60)] * 7200)     # to 01:10:18

    def found(self, text):
        return [(text[r.start:r.end], r.locate(self.S)) for r in find_times(text)]

    def test_formats(self):
        for text, second in (
                ("23:10:18", 0), ("23:15:18", 300), ("00:10:18", 3600), ("23:15", 282),
                ("2025-01-01T23:15:18", 300), ("2025-01-02 00:10:18", 3600), ("2025-01-02 at 00:10:18", 3600),
                ("2025-01-02, 00:10", 3582), ("11:15:18 PM", 300), ("12:10:18 am", 3600), ("1:05 a.m", 6882),
                ("2025-01-01T23:15:18.500", 300)):
            self.assertEqual(self.found(text), [(text, second)], text)

    def test_edges_of_the_session(self):
        for text, second in (("23:10", 0), ("2025-01-01 23:10", 0), ("23:09", None), ("23:10:17", None),
                             ("01:10:18", 7199), ("01:10:19", None), ("01:10", 7182), ("01:11", None),
                             ("2025-01-02T23:15:18", None), ("2024-12-31 23:15:18", None)):
            self.assertEqual(self.found(text), [(text, second)], text)

    def test_ranges_and_punctuation(self):
        self.assertEqual([t for t, _ in self.found("(23:15:18–23:16:00), 23:17:00-23:18:00. At 23:19:00.")],
                         ["23:15:18", "23:16:00", "23:17:00", "23:18:00", "23:19:00"])

    def test_the_end_of_a_range_inherits_the_date(self):
        def days(text):
            return [r.day and r.day.day for r in find_times(text)]
        for link in ("–", "-", " — ", " to ", " until ", " and "):
            self.assertEqual(days(f"2025-01-01 23:10:00{link}23:11:00"), [1, 1], link)
        self.assertEqual(days("2025-01-01 11:10 p.m. to 11:20 p.m."), [1, 1])
        self.assertEqual(days("2025-01-01 23:50:00–00:10:00"), [1, 2])                  # past midnight
        self.assertEqual(days("2025-01-01 23:10:18–23:10"), [1, 1])                     # the same minute
        self.assertEqual(days("2025-01-01 23:10:00–2025-01-02 23:11:00"), [1, 2])
        for text in ("2025-01-01 23:10:00. Tonight, 23:11:00", "2025-01-01 23:10:00, 23:11:00"):
            self.assertEqual(days(text), [1, None], text)
        self.assertEqual(find_times("9999-12-31 23:10:00–00:10:00")[0].day, date.max)
        self.assertEqual(self.found("23:15:18–23:16:18"), [("23:15:18", 300), ("23:16:18", 360)])

    def test_what_is_not_a_time(self):
        for text in ("0:00:45", "7:12", "25:00:00", "23:61", "123:15:18", "23:15:180", "2025-13-01 23:15", "96%",
                     "13:00 PM", "a 3:1 ratio"):
            self.assertEqual(self.found(text), [], text)


if __name__ == "__main__":
    unittest.main()
