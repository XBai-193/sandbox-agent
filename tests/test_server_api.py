"""HTTP 层回归测试。

两层：
- 不依赖 Docker 的接口契约（健康检查、404、参数校验），跑得飞快；
- 注入脚本模型的完整 SSE 链路（需要 Docker），验证事件序列与产物 URL。

跑法：``uv run pytest -m sandbox tests/test_server_api.py``
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from sandbox_agent import paths
from sandbox_agent.agent import build_agent
from sandbox_agent.config import Settings
from sandbox_agent.server import store
from sandbox_agent.server.app import create_app
from tests.scripted_model import ScriptedChatModel, StreamingScriptedModel


@pytest.fixture
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def test_health_is_minimal(client: TestClient) -> None:
    """探针端点只回存活状态：模型名/端点/会话数都挪到 /api/health/detail（ADR-029）。"""
    assert client.get("/api/health").json() == {"status": "ok"}


def test_health_detail_reports_runtime(client: TestClient) -> None:
    payload = client.get("/api/health/detail").json()
    assert payload["status"] == "ok"
    assert payload["sessions"] == 0
    assert payload["max_sessions"] >= 1
    assert payload["max_sessions_per_user"] >= 1
    assert payload["running_turns"] == 0
    assert "pool" in payload
    # 幽灵容器对账的累计结果（ADR-031）
    assert payload["reconcile"]["rounds_total"] == 0
    assert payload["reconcile"]["ghosts_reclaimed_dead"] == 0


def test_unknown_session_returns_404(client: TestClient) -> None:
    assert client.get("/api/sessions/nope/files").status_code == 404
    assert client.post("/api/sessions/nope/messages", json={"content": "hi"}).status_code == 404


def test_message_requires_content(client: TestClient) -> None:
    assert client.post("/api/sessions/nope/messages", json={"content": ""}).status_code == 422


def _parse_sse(lines) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    name: str | None = None
    for line in lines:
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and name:
            events.append((name, json.loads(line.split(":", 1)[1].strip())))
    return events


@pytest.fixture(scope="module")
def docker_ready() -> None:
    docker = pytest.importorskip("docker")
    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Docker 不可用：{exc}")


@pytest.mark.sandbox
def test_turn_streams_tool_events_and_message(settings: Settings, docker_ready: None) -> None:
    sample = Path(settings.data_dir) / "regions.csv"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("区域,销售额\n华东,300\n华南,200\n", encoding="utf-8")

    code = (
        "import pandas as pd\n"
        "df = pd.read_csv('/sandbox/data/regions.csv')\n"
        "print(df.groupby('区域')['销售额'].sum().to_string())\n"
    )
    responses = [
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": code}, "id": "t1"}]),
        AIMessage(content="华东最高。"),
    ]

    def factory(session):
        return build_agent(session, model=ScriptedChatModel(responses=responses))

    app = create_app(settings, agent_factory=factory)
    with TestClient(app) as client:
        created = client.post("/api/sessions")
        assert created.status_code == 200, created.text
        sid = created.json()["id"]

        with sample.open("rb") as handle:
            uploaded = client.post(
                f"/api/sessions/{sid}/files",
                files={"file": ("regions.csv", handle, "text/csv")},
            )
        assert uploaded.status_code == 200, uploaded.text
        assert uploaded.json()["name"] == "regions.csv"

        with client.stream(
            "POST", f"/api/sessions/{sid}/messages", json={"content": "哪个区域最高？"}
        ) as response:
            events = _parse_sse(response.iter_lines())

        names = [name for name, _ in events]
        assert "tool_start" in names
        assert "tool_end" in names
        assert "message" in names
        assert names[-1] == "done"

        # 前端要"实时看到执行的代码"，所以 tool_start 必须带代码原文
        start = next(data for name, data in events if name == "tool_start" and data["name"] == "run_python")
        assert start["id"]
        assert "pd.read_csv" in start["code"]
        end = next(data for name, data in events if name == "tool_end")
        assert end["id"] == start["id"]

        final = next(data for name, data in events if name == "message")
        assert "华东最高" in final["content"]
        done = events[-1][1]
        assert done["executions"] == 1


@pytest.mark.sandbox
def test_streaming_emits_tokens_and_code(settings: Settings, docker_ready: None) -> None:
    """streaming=True 时，答案逐段、工具参数增量都要能推给前端。"""
    code = "import pandas as pd\nprint('hi')\n"
    responses = [
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": code}, "id": "s1"}]),
        AIMessage(content="已完成计算。"),
    ]
    model = StreamingScriptedModel(responses=responses, chunk_size=8)
    app = create_app(settings, agent_factory=lambda s: build_agent(s, model=model))

    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "算一下"}) as response:
            events = _parse_sse(response.iter_lines())

    tokens = "".join(data["text"] for name, data in events if name == "token")
    assert "已完成计算" in tokens

    # 工具返回的完整输出必须送到前端，否则用户只能看到一行 summary，
    # 表格/报错都看不见，也回溯不了上一次调用的结果。
    ends = [data for name, data in events if name == "tool_end"]
    assert ends and ends[0].get("output"), "tool_end 缺少 output 字段"
    assert "── stdout ──" in ends[0]["output"]

    codes = [data["code"] for name, data in events if name == "code"]
    assert codes, "没有收到代码增量事件"
    assert codes[-1].startswith("import pandas as pd")
    # 每次都是"当前完整前缀"，前端可以幂等覆盖，不会拼错
    assert all(codes[i].startswith(codes[i - 1]) for i in range(1, len(codes)))

    # 流式结束后仍要有权威的最终消息
    final = next(data for name, data in events if name == "message")
    assert "已完成计算" in final["content"]


CHART_CODE = """
import json

spec = {
    "schema": 1,
    "title": "各区域销售额",
    "subtitle": "2024 · 单位：万元",
    "xAxis": {"type": "category", "name": "区域", "data": ["华东", "华南"]},
    "yAxis": {"name": "销售额"},
    "series": [{"type": "line", "name": "销售额", "data": [99.2, 75.1], "smooth": True}],
    "source": "regions.csv · n=2",
}
with open("/sandbox/out/trend.chart.json", "w", encoding="utf-8") as handle:
    json.dump(spec, handle, ensure_ascii=False)
print("chart written")
"""

BAD_CHART_CODE = """
import json

with open("/sandbox/out/bad.chart.json", "w", encoding="utf-8") as handle:
    json.dump(
        {
            "schema": 1,
            "title": "坏图",
            "xAxis": {"type": "category", "data": ["a"]},
            "series": [{"type": "line", "name": "a", "data": [1]}],
            "source": "x.csv",
            "tooltip": {"formatter": "<img src=x onerror=alert(1)>"},
        },
        handle,
        ensure_ascii=False,
    )
print("bad chart written")
"""


@pytest.mark.sandbox
def test_chart_artifact_has_kind_and_is_renderable(settings: Settings, docker_ready: None) -> None:
    responses = [
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": CHART_CODE}, "id": "c1"}]),
        AIMessage(content="图已生成。"),
    ]
    app = create_app(settings, agent_factory=lambda s: build_agent(s, model=ScriptedChatModel(responses=responses)))

    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "画个图"}) as response:
            events = _parse_sse(response.iter_lines())

        artifact = next(data for name, data in events if name == "artifact")
        assert artifact["kind"] == "chart"
        assert artifact["name"].endswith(".chart.json")

        # 图要在结论之前出现（工具执行时就推，不等整轮结束）
        names = [name for name, _ in events]
        assert names.index("artifact") < names.index("message")

        option = client.get(artifact["url"]).json()
        assert option["series"][0]["type"] == "line"
        assert option["xAxis"]["data"] == ["华东", "华南"]
        assert option["backgroundColor"] == "transparent"

        listed = client.get(f"/api/sessions/{sid}/files").json()["artifacts"]
        assert listed and listed[0]["kind"] == "chart"


@pytest.mark.sandbox
def test_invalid_chart_is_dropped(settings: Settings, docker_ready: None) -> None:
    responses = [
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": BAD_CHART_CODE}, "id": "c2"}]),
        AIMessage(content="我换个写法。"),
    ]
    app = create_app(settings, agent_factory=lambda s: build_agent(s, model=ScriptedChatModel(responses=responses)))

    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "画个图"}) as response:
            events = _parse_sse(response.iter_lines())

        # 含未知字段 tooltip 的 spec 必须被拒，且不留下坏文件
        assert not any(name == "artifact" for name, _ in events)
        artifacts = client.get(f"/api/sessions/{sid}/files").json()["artifacts"]
        assert artifacts == []


@pytest.mark.sandbox
def test_artifact_is_served(settings: Settings, docker_ready: None) -> None:
    code = (
        "from pathlib import Path\n"
        "Path('/sandbox/out/note.txt').write_text('hello', encoding='utf-8')\n"
        "print('written')\n"
    )
    responses = [
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": code}, "id": "a1"}]),
        AIMessage(content="已生成。"),
    ]
    app = create_app(settings, agent_factory=lambda s: build_agent(s, model=ScriptedChatModel(responses=responses)))
    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "写个文件"}) as response:
            events = _parse_sse(response.iter_lines())

        artifact = next(data for name, data in events if name == "artifact")
        assert artifact["name"] == "note.txt"
        fetched = client.get(artifact["url"])
        assert fetched.status_code == 200
        assert fetched.text == "hello"


def test_html_artifact_is_forced_to_download(client: TestClient, settings: Settings) -> None:
    """产物里的 HTML 是模型/脚本写的，同源按 text/html 下发等于给了它一段可执行脚本。"""
    session_id = client.post("/api/sessions").json()["id"]
    artifacts = paths.workspace_root(settings, None) / session_id / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "report.html").write_text("<script>alert(1)</script>", encoding="utf-8")

    response = client.get(f"/api/sessions/{session_id}/artifacts/report.html")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/octet-stream")
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_non_html_artifact_keeps_inline_type(client: TestClient, settings: Settings) -> None:
    session_id = client.post("/api/sessions").json()["id"]
    artifacts = paths.workspace_root(settings, None) / session_id / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "table.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    response = client.get(f"/api/sessions/{session_id}/artifacts/table.csv")
    assert response.status_code == 200
    assert "attachment" not in response.headers.get("content-disposition", "")


def test_delete_upload_unregisters_file(client: TestClient, settings: Settings) -> None:

    """移除文件只解除登记：清单不再列出，但宿主 data/ 的副本要留着（跨会话去重）。"""
    session_id = client.post("/api/sessions").json()["id"]
    body = Path(settings.data_dir) / "regions.csv"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text("区域,销售额\n华东,300\n", encoding="utf-8")

    with body.open("rb") as handle:
        uploaded = client.post(
            f"/api/sessions/{session_id}/files",
            files={"file": ("regions.csv", handle, "text/csv")},
        )
    assert uploaded.status_code == 200, uploaded.text

    assert client.delete(f"/api/sessions/{session_id}/files/regions.csv").status_code == 200
    listed = client.get(f"/api/sessions/{session_id}/files").json()["files"]
    assert listed == []
    assert body.exists(), "宿主副本被删了：别的会话还在用同一份去重文件"

    # 再删一次是 404，而不是静默成功
    again = client.delete(f"/api/sessions/{session_id}/files/regions.csv")
    assert again.status_code == 404


def test_session_list_and_transcript(client: TestClient, settings: Settings) -> None:
    """左侧栏列表：空会话不占位，落盘过的会话要带标题与问答。"""
    session_id = client.post("/api/sessions").json()["id"]
    assert client.get("/api/sessions").json()["sessions"] == []

    directory = settings.workspace_dir / session_id
    store.write_state(
        directory,
        title="各区域销售额？",
        turns=1,
        files=[],
        messages=store.dump_history(
            [
                HumanMessage(content="各区域销售额？"),
                AIMessage(content="华东 300，华南 200。"),
            ]
        ),
    )

    listed = client.get("/api/sessions").json()["sessions"]
    assert [item["id"] for item in listed] == [session_id]
    assert listed[0]["title"] == "各区域销售额？"
    assert listed[0]["turns"] == 1
    assert listed[0]["live"] is True

    transcript = client.get(f"/api/sessions/{session_id}/transcript").json()
    assert [item["role"] for item in transcript["messages"]] == ["user", "assistant"]
    assert transcript["messages"][1]["content"].startswith("华东 300")


def test_transcript_shows_backfilled_answer_after_refresh(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刷新回看不能退回占位符：实时发给前端的是回填过的正文，落盘也得记这份。

    真实事故（m00003）：回答里写「总额 [[total]] 元。」，只在 SSE 前被回填成数字，
    存进历史的仍是原文，于是刷新一下就满屏 ``[[total]]``。这里把 ``execute_turn``
    换成脚本化的结果，只验"宿主把展示版正文交给了存储"这一段，不用起容器。
    """
    from sandbox_agent.runner import TurnOutcome
    from sandbox_agent.server import app as app_module

    raw = [HumanMessage(content="总额多少？"), AIMessage(content="总额 [[total]] 元。")]
    monkeypatch.setattr(
        app_module,
        "execute_turn",
        lambda *args, **kwargs: TurnOutcome(
            answer="总额 2,815,766 元。", executions=1, elapsed_s=0.1, messages=raw
        ),
    )

    session_id = client.post("/api/sessions").json()["id"]
    with client.stream(
        "POST", f"/api/sessions/{session_id}/messages", json={"content": "总额多少？"}
    ) as response:
        events = _parse_sse(response.iter_lines())
    live = next(data for name, data in events if name == "message")
    assert live["content"] == "总额 2,815,766 元。"

    transcript = client.get(f"/api/sessions/{session_id}/transcript").json()["messages"]
    answer = [item for item in transcript if item["role"] == "assistant"][-1]["content"]
    assert "[[total]]" not in answer
    assert "2,815,766" in answer


def test_open_restores_files_and_history(client: TestClient, settings: Settings) -> None:
    """重启后打开旧会话：上传清单与历史都要回来，而不是开一个空壳。"""
    session_id = "20260101-120000-ab12"
    directory = settings.workspace_dir / session_id
    store.write_state(
        directory,
        title="复利",
        turns=2,
        files=[{"name": "a.csv", "size": 6, "sha256": "0" * 8}],
        messages=store.dump_history([HumanMessage(content="复利怎么算"), AIMessage(content="用指数")]),
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "a.csv").write_text("x\n1\n", encoding="utf-8")

    opened = client.post(f"/api/sessions/{session_id}/open")
    assert opened.status_code == 200, opened.text
    assert opened.json()["id"] == session_id

    files = client.get(f"/api/sessions/{session_id}/files").json()["files"]
    assert [item["name"] for item in files] == ["a.csv"]
    assert files[0]["available"] is True


def test_files_endpoint_reports_missing_host_copy(client: TestClient, settings: Settings) -> None:
    """宿主副本被清理后，chip 要能知道自己已经失效，而不是一直假装可用。"""
    session_id = client.post("/api/sessions").json()["id"]
    body = Path(settings.data_dir) / "a.csv"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text("x\n1\n", encoding="utf-8")

    with body.open("rb") as handle:
        uploaded = client.post(
            f"/api/sessions/{session_id}/files",
            files={"file": ("a.csv", handle, "text/csv")},
        )
    assert uploaded.status_code == 200, uploaded.text

    # 宿主副本现在落在 data/<owner_key>/ 里（ADR-032），删桶内的那个才叫"宿主副本丢了"
    for staged_copy in paths.data_root(settings, None).glob("a*.csv"):
        staged_copy.unlink()
    files = client.get(f"/api/sessions/{session_id}/files").json()["files"]
    assert [item["name"] for item in files] == ["a.csv"]
    assert files[0]["available"] is False


def test_delete_session_removes_directory(client: TestClient, settings: Settings) -> None:
    session_id = client.post("/api/sessions").json()["id"]
    directory = settings.workspace_dir / session_id
    store.write_state(directory, title="要删的", turns=1, files=[], messages=[])
    assert directory.exists()

    assert client.delete(f"/api/sessions/{session_id}").status_code == 200
    assert not directory.exists()
    assert client.post(f"/api/sessions/{session_id}/open").status_code == 404


@pytest.mark.sandbox
def test_recursion_limit_emits_partial_not_error(settings: Settings, docker_ready: None) -> None:
    """撞步数上限发 ``partial`` 而不是 ``error``：产物要留给用户，别整块红框。"""
    from langgraph.errors import GraphRecursionError

    class _Recursed:
        """一开口就撞上限的假智能体。"""

        def invoke(self, payload: dict, config: dict | None = None, durability: object = None) -> dict:
            raise GraphRecursionError(
                "Recursion limit of 100 reached without hitting a stop condition."
            )

    app = create_app(settings, agent_factory=lambda _session: _Recursed())

    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "重活"}) as response:
            events = _parse_sse(response.iter_lines())

    names = [name for name, _ in events]
    assert "partial" in names
    assert "error" not in names  # 不是失败
    assert names[-1] == "done"

    payload = next(data for name, data in events if name == "partial")
    assert payload["reason"] == "recursion_limit"
    assert "【本轮未完成】" in payload["content"]
    assert "SANDBOX_AGENT_MAX_STEPS" in payload["hint"]
