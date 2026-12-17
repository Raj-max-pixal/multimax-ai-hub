"""
Features Module — Agents, Memory, Automation, Plugins, Team Workspace,
Marketplace, Mobile Apps, and Enterprise config.

These sidebar pages previously called API endpoints that did not exist
anywhere in the running (modular) backend. This module gives each of them a
real, working backend: AI-backed generation (via the same AIManager used by
chat/coding) plus simple JSON-file persistence under UPLOAD_DIR, so saved
data survives server restarts without needing new database migrations.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any, Dict, List

from fastapi import FastAPI, HTTPException, Request

from app.core.config import get_settings
from app.core.logger import get_logger
from app.media import _ai_complete

logger = get_logger("app.features")


def _data_dir() -> Path:
    path = Path(get_settings().UPLOAD_DIR or "./uploads") / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


class JsonStore:
    """Tiny JSON-file-backed list store with an asyncio lock per store."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._lock = asyncio.Lock()

    def _path(self) -> Path:
        return _data_dir() / f"{self._name}.json"

    def _read(self) -> List[Dict[str, Any]]:
        path = self._path()
        if not path.exists():
            return []
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []

    def _write(self, items: List[Dict[str, Any]]) -> None:
        self._path().write_text(json.dumps(items, indent=2), encoding="utf-8")

    async def list(self) -> List[Dict[str, Any]]:
        async with self._lock:
            return self._read()

    async def add(self, item: Dict[str, Any]) -> Dict[str, Any]:
        async with self._lock:
            items = self._read()
            items.insert(0, item)
            self._write(items)
            return item

    async def delete(self, item_id: str) -> bool:
        async with self._lock:
            items = self._read()
            remaining = [i for i in items if i.get("id") != item_id]
            if len(remaining) == len(items):
                return False
            self._write(remaining)
            return True

    async def upsert_by(self, key: str, value: Any, item: Dict[str, Any]) -> Dict[str, Any]:
        async with self._lock:
            items = self._read()
            items = [i for i in items if i.get(key) != value]
            items.insert(0, item)
            self._write(items)
            return item


agent_runs_store = JsonStore("agent_runs")
memories_store = JsonStore("memories")
workflows_store = JsonStore("workflows")
plugins_store = JsonStore("plugins")
team_workspaces_store = JsonStore("team_workspaces")
marketplace_store = JsonStore("marketplace_items")
mobile_builds_store = JsonStore("mobile_builds")
enterprise_store = JsonStore("enterprise_config")

PLUGIN_CATALOG = [
    {"name": "GitHub", "category": "integration", "description": "Browse repos, issues, and pull requests."},
    {"name": "Slack", "category": "integration", "description": "Send messages and summarize channels."},
    {"name": "Google Drive", "category": "integration", "description": "Search and read documents and sheets."},
    {"name": "Web Search", "category": "tool", "description": "Search the web for up-to-date information."},
    {"name": "Code Interpreter", "category": "tool", "description": "Run code in a sandboxed environment."},
    {"name": "Filesystem MCP", "category": "mcp", "description": "Read and write local project files via MCP."},
    {"name": "Postgres MCP", "category": "mcp", "description": "Query a Postgres database via MCP."},
    {"name": "Zapier", "category": "workflow", "description": "Trigger external automations and apps."},
]

MOBILE_OUTPUTS = {
    "pwa": ["manifest.json", "service-worker.js", "installable web app"],
    "android": ["app-release.apk (requires Android SDK build)"],
    "ios": ["App.ipa (requires Xcode build on macOS)"],
    "tablet": ["responsive tablet layout bundle"],
}

AGENT_SYSTEM_PROMPTS = {
    "general": "You are a general-purpose planning agent. Break the goal into clear, numbered steps.",
    "research": "You are a research agent. Plan how to find, compare, and summarize information on the goal.",
    "browser": "You are a browser-automation planning agent. Plan a step-by-step browser workflow, flagging any step that needs human approval.",
    "shopping": "You are a shopping agent. Plan how to compare products, prices, and reviews against the goal's constraints.",
    "travel": "You are a travel-planning agent. Plan an itinerary, bookings, and options for the goal.",
    "data": "You are a data agent. Plan how to collect, clean, compare, and summarize data for the goal.",
    "report": "You are a report-writing agent. Plan how to turn multi-step work into a polished final report.",
}


def _new_id() -> str:
    return uuid.uuid4().hex


def setup_features_endpoints(app: FastAPI) -> None:
    """Register Agents / Memory / Automation / Plugins / Team / Marketplace /
    Mobile / Enterprise endpoints."""

    # ------------------------------------------------------------------ #
    # Agents
    # ------------------------------------------------------------------ #

    @app.post("/api/agents/run", tags=["agents"])
    async def run_agent(request: Request):
        body = await request.json()
        goal = str(body.get("goal") or "").strip()
        agent_type = str(body.get("agent_type") or "general").strip()
        model = str(body.get("model") or "phi3:latest").strip()
        max_steps = int(body.get("max_steps") or 5)
        if not goal:
            raise HTTPException(status_code=422, detail="goal is required")

        system_prompt = AGENT_SYSTEM_PROMPTS.get(agent_type, AGENT_SYSTEM_PROMPTS["general"])
        prompt = (
            f"Goal: {goal}\n\n"
            f"Produce a plan of at most {max_steps} numbered steps to achieve this goal. "
            "For each step give a short title and 1-2 sentences of detail. "
            "Reply in markdown."
        )
        steps = await _ai_complete(app, model, prompt, system_prompt)

        run = {
            "id": _new_id(),
            "goal": goal,
            "agent_type": agent_type,
            "model": model,
            "steps": steps,
            "status": "completed",
        }
        await agent_runs_store.add(run)
        return {"steps": steps, "run": run}

    @app.get("/api/agents/runs", tags=["agents"])
    async def list_agent_runs():
        runs = await agent_runs_store.list()
        return {"runs": runs[:30]}

    # ------------------------------------------------------------------ #
    # Memory
    # ------------------------------------------------------------------ #

    @app.post("/api/memory", tags=["memory"])
    async def create_memory(request: Request):
        body = await request.json()
        content = str(body.get("content") or "").strip()
        category = str(body.get("category") or "knowledge").strip()
        tags = [str(t).strip() for t in (body.get("tags") or []) if str(t).strip()]
        if not content:
            raise HTTPException(status_code=422, detail="content is required")
        memory = {"id": _new_id(), "content": content, "category": category, "tags": tags}
        await memories_store.add(memory)
        return {"id": memory["id"]}

    @app.get("/api/memory", tags=["memory"])
    async def list_memories(q: str = "", category: str = ""):
        items = await memories_store.list()
        query = q.casefold().strip()
        if query:
            items = [m for m in items if query in m.get("content", "").casefold()]
        if category:
            items = [m for m in items if m.get("category") == category]
        return {"memories": items}

    @app.delete("/api/memory/{memory_id}", tags=["memory"])
    async def delete_memory(memory_id: str):
        deleted = await memories_store.delete(memory_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"message": "Memory deleted"}

    # ------------------------------------------------------------------ #
    # Automation
    # ------------------------------------------------------------------ #

    @app.post("/api/automation/workflows", tags=["automation"])
    async def create_workflow(request: Request):
        body = await request.json()
        name = str(body.get("name") or "").strip()
        trigger = str(body.get("trigger") or "").strip()
        actions = [str(a).strip() for a in (body.get("actions") or []) if str(a).strip()]
        enabled = bool(body.get("enabled", True))
        if not name:
            raise HTTPException(status_code=422, detail="name is required")
        workflow = {"id": _new_id(), "name": name, "trigger": trigger, "actions": actions, "enabled": enabled}
        await workflows_store.add(workflow)
        return {"id": workflow["id"]}

    @app.get("/api/automation/workflows", tags=["automation"])
    async def list_workflows():
        return {"workflows": await workflows_store.list()}

    @app.post("/api/automation/generate", tags=["automation"])
    async def generate_workflow(request: Request):
        body = await request.json()
        query = str(body.get("query") or "").strip()
        model = str(body.get("model") or "phi3:latest").strip()
        if not query:
            raise HTTPException(status_code=422, detail="query is required")
        prompt = (
            f"Automation idea: {query}\n\n"
            "Design a workflow for this idea: name, trigger, and an ordered list of actions. "
            "Reply in markdown with clear sections."
        )
        summary = await _ai_complete(
            app, model, prompt,
            "You are Multimax Automation. Design practical, concrete workflows.",
        )
        return {"summary": summary}

    # ------------------------------------------------------------------ #
    # Plugins
    # ------------------------------------------------------------------ #

    @app.get("/api/plugins/catalog", tags=["plugins"])
    async def plugin_catalog():
        installed = await plugins_store.list()
        return {"catalog": PLUGIN_CATALOG, "installed": installed}

    @app.post("/api/plugins/install", tags=["plugins"])
    async def install_plugin(request: Request):
        body = await request.json()
        name = str(body.get("name") or "").strip()
        category = str(body.get("category") or "").strip()
        description = str(body.get("description") or "").strip()
        enabled = bool(body.get("enabled", True))
        if not name:
            raise HTTPException(status_code=422, detail="name is required")
        plugin = {"id": _new_id(), "name": name, "category": category, "description": description, "enabled": enabled}
        await plugins_store.upsert_by("name", name, plugin)
        return {"id": plugin["id"]}

    # ------------------------------------------------------------------ #
    # Team Workspace
    # ------------------------------------------------------------------ #

    @app.get("/api/team/workspaces", tags=["team"])
    async def list_team_workspaces():
        return {"workspaces": await team_workspaces_store.list()}

    @app.post("/api/team/workspaces", tags=["team"])
    async def create_team_workspace(request: Request):
        body = await request.json()
        name = str(body.get("name") or "").strip()
        members = [str(m).strip() for m in (body.get("members") or []) if str(m).strip()]
        permissions = [str(p).strip() for p in (body.get("permissions") or []) if str(p).strip()]
        if not name:
            raise HTTPException(status_code=422, detail="name is required")
        workspace = {"id": _new_id(), "name": name, "members": members, "permissions": permissions}
        await team_workspaces_store.add(workspace)
        return {"id": workspace["id"]}

    # ------------------------------------------------------------------ #
    # Community Marketplace
    # ------------------------------------------------------------------ #

    @app.get("/api/marketplace/items", tags=["marketplace"])
    async def list_marketplace_items():
        return {"items": await marketplace_store.list()}

    @app.post("/api/marketplace/items", tags=["marketplace"])
    async def publish_marketplace_item(request: Request):
        body = await request.json()
        title = str(body.get("title") or "").strip()
        item_type = str(body.get("item_type") or "prompt").strip()
        description = str(body.get("description") or "").strip()
        content = str(body.get("content") or "").strip()
        if not title:
            raise HTTPException(status_code=422, detail="title is required")
        item = {
            "id": _new_id(), "title": title, "item_type": item_type,
            "description": description, "content": content,
            "rating": 0, "downloads": 0,
        }
        await marketplace_store.add(item)
        return {"id": item["id"]}

    # ------------------------------------------------------------------ #
    # Mobile Apps
    # ------------------------------------------------------------------ #

    @app.get("/api/mobile/builds", tags=["mobile"])
    async def list_mobile_builds():
        return {"builds": await mobile_builds_store.list()}

    @app.post("/api/mobile/builds", tags=["mobile"])
    async def create_mobile_build(request: Request):
        body = await request.json()
        platform = str(body.get("platform") or "pwa").strip()
        app_name = str(body.get("app_name") or "Multimax AI Hub").strip()
        features = [str(f).strip() for f in (body.get("features") or []) if str(f).strip()]
        build = {
            "id": _new_id(), "platform": platform, "app_name": app_name, "features": features,
            "outputs": MOBILE_OUTPUTS.get(platform, []), "status": "planned",
        }
        await mobile_builds_store.add(build)
        return {"id": build["id"]}

    # ------------------------------------------------------------------ #
    # Enterprise
    # ------------------------------------------------------------------ #

    @app.get("/api/enterprise/config", tags=["enterprise"])
    async def enterprise_config():
        return {"configs": await enterprise_store.list()}

    @app.post("/api/enterprise/config", tags=["enterprise"])
    async def save_enterprise_config(request: Request):
        body = await request.json()
        feature = str(body.get("feature") or "").strip()
        enabled = bool(body.get("enabled", True))
        notes = str(body.get("notes") or "").strip()
        if not feature:
            raise HTTPException(status_code=422, detail="feature is required")
        config = {"id": _new_id(), "feature": feature, "enabled": enabled, "notes": notes}
        await enterprise_store.upsert_by("feature", feature, config)
        return {"id": config["id"]}
